import { prepareNvrRange } from './nvrPreparation';
import {
  resolveNvrMediaUrl, wallTimeToPlaybackSeconds,
  type NvrPlaybackEntry, type NvrTimelineSegment,
} from './nvrState';
import { workbenchApiGet, workbenchApiPost, type WorkbenchRuntimeContext } from '../../../../frontend/src/lib/workbenchClient';

export interface NvrPlaybackClip {
  jobId: string;
  url: string;
  entries: NvrPlaybackEntry[];
  initialSeekSec: number;
  startMs: number;
  nextMs: number;
  preparationSeconds: number;
}

// Keep the first query after a sealed interval out of that interval, even when
// the index has microseconds and the browser clock only has milliseconds.
export function exclusiveEndMs(iso: string): number {
  const extra = /\.\d{3}(\d+)/.exec(iso)?.[1];
  return Date.parse(iso) + (extra && /[1-9]/.test(extra) ? 1 : 0);
}

export function playbackLeadSeconds(rate: number, preparationSeconds = 0): number {
  return Math.max(20, Math.min(90, preparationSeconds * 2)) * rate;
}

export function computePlaybackWindowSeconds(
  segment: Pick<NvrTimelineSegment, 'endTime' | 'durationSec' | 'fileSize'>,
  startMs: number,
  rate: number,
  ahead: boolean,
): number {
  const segEndMs = Date.parse(segment.endTime);
  const remainingInSegSec = Number.isFinite(segEndMs) ? Math.max(0, (segEndMs - startMs) / 1000) : 0;
  const segDur = Number.isFinite(segment.durationSec) && segment.durationSec > 0 ? segment.durationSec : 0;

  let desired: number;
  if (!ahead) {
    if (remainingInSegSec >= 15 && remainingInSegSec <= 45) {
      desired = Math.ceil(remainingInSegSec);
    } else if (remainingInSegSec > 0 && remainingInSegSec < 15) {
      desired = Math.ceil(remainingInSegSec) + (segDur >= 15 && segDur <= 45 ? Math.round(segDur) : 30);
    } else {
      desired = 30;
    }
  } else {
    const speed = Math.max(1, Number.isFinite(rate) ? rate : 1);
    desired = Math.min(240, Math.max(120, Math.round(150 * speed)));
  }

  const bytesPerSec = segment.fileSize > 0 && segDur > 0 ? segment.fileSize / segDur : 0;
  // The backend reserves roughly twice the selected original bytes and may
  // expand to keyframes. Leave room below its 128 MiB preparation ceiling.
  const budgeted = bytesPerSec > 0
    ? Math.min(desired, Math.max(1, Math.floor((48 * 1024 * 1024) / bytesPerSec)))
    : desired;

  let aligned = budgeted;
  if (ahead && segDur >= 15 && segDur <= 90 && budgeted >= segDur) {
    const head = remainingInSegSec > 0 && remainingInSegSec < segDur ? Math.ceil(remainingInSegSec) : 0;
    if (head > 0 && budgeted > head) {
      const wholeCount = Math.floor((budgeted - head) / segDur);
      aligned = wholeCount > 0 ? head + wholeCount * segDur : Math.min(budgeted, head);
    } else {
      const wholeCount = Math.floor(budgeted / segDur);
      if (wholeCount > 0) aligned = wholeCount * segDur;
    }
  }
  return Math.max(1, Math.min(600, Math.round(aligned)));
}

export async function recentPlaybackBounds(firstStart: string | null, lastEnd: string | null, cutoffMs: number,
  findAt: (ms: number) => Promise<Pick<NvrTimelineSegment, 'startTime'> | null>) {
  if (!firstStart || !lastEnd || exclusiveEndMs(lastEnd) <= cutoffMs) return { firstStart: null, lastEnd: null };
  if (Date.parse(firstStart) >= cutoffMs) return { firstStart, lastEnd };
  const first = await findAt(cutoffMs);
  if (!first) return { firstStart: null, lastEnd: null };
  return { firstStart: Date.parse(first.startTime) < cutoffMs ? new Date(cutoffMs).toISOString() : first.startTime, lastEnd };
}

export function seekInPlaybackClip(clip: NvrPlaybackClip, ms: number, ceilingMs?: number) {
  if (ms < Date.parse(clip.entries[0].startTime) || ms >= clip.nextMs) return null;
  const entry = clip.entries.find(item => Date.parse(item.endTime) > ms);
  if (!entry) return null;
  const targetMs = Math.max(ms, Date.parse(entry.startTime));
  if (ceilingMs !== undefined && targetMs >= ceilingMs) return null;
  const offset = wallTimeToPlaybackSeconds([entry], targetMs);
  return offset === null ? null : { targetMs, offset };
}

export function releasePlaybackClip(ctx: WorkbenchRuntimeContext, jobId: string) {
  void workbenchApiPost(ctx, '/api/recordings/cancel-preparation', { jobId }, { timeoutMs: 5000 });
}

export async function locatePlayback(ctx: WorkbenchRuntimeContext, cameraId: string, ms: number, signal: AbortSignal) {
  const query = new URLSearchParams({ cameraId, from: new Date(ms).toISOString() });
  const result = await workbenchApiGet<{ segment: NvrTimelineSegment | null }>(
    ctx, `/api/recordings/locate?${query}`, { signal, timeoutMs: 12000 });
  if (!result.ok || !result.data) throw new Error(result.error || '无法定位录像');
  return result.data.segment;
}

export async function loadPlaybackClip(ctx: WorkbenchRuntimeContext, cameraId: string, mediaBase: string | undefined,
  ms: number, rate: number, signal: AbortSignal, ceilingMs?: number, ahead = false): Promise<NvrPlaybackClip | null> {
  const started = performance.now();
  const segment = await locatePlayback(ctx, cameraId, ms, signal);
  if (!segment) return null;
  const startMs = Math.max(ms, Date.parse(segment.startTime));
  if (ceilingMs !== undefined && startMs >= ceilingMs) return null;
  const seconds = computePlaybackWindowSeconds(segment, startMs, rate, ahead);
  const job = await prepareNvrRange(ctx, 'playback', { cameraId, continuous: true,
    from: new Date(startMs).toISOString(), to: new Date(startMs + seconds * 1000).toISOString() }, signal);
  const entries = job.entries ?? [];
  const url = resolveNvrMediaUrl(ctx, job.mediaUrl || '', mediaBase);
  const initialSeekSec = wallTimeToPlaybackSeconds(entries, startMs);
  const nextMs = job.resumeFrom ? exclusiveEndMs(job.resumeFrom) : Math.max(...entries.map(entry => exclusiveEndMs(entry.endTime)));
  if (signal.aborted || !url || initialSeekSec === null || !(nextMs > startMs)) {
    releasePlaybackClip(ctx, job.jobId);
    if (signal.aborted) throw new DOMException('Cancelled', 'AbortError');
    throw new Error('录像清单缺少有效的播放时间或媒体地址');
  }
  return { jobId: job.jobId, entries, url, initialSeekSec, startMs, nextMs, preparationSeconds: (performance.now() - started) / 1000 };
}
