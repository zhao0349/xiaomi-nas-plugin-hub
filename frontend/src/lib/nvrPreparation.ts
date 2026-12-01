import type { NvrPreparation, NvrTimelinePayload, NvrTimelineSegment } from './nvrState';
import { workbenchApiGet, workbenchApiPost, type WorkbenchRuntimeContext } from './workbenchClient';

function pause(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal.aborted) { reject(new DOMException('Cancelled', 'AbortError')); return; }
    const abort = () => { clearTimeout(timer); reject(new DOMException('Cancelled', 'AbortError')); };
    const timer = setTimeout(() => { signal.removeEventListener('abort', abort); resolve(); }, ms);
    signal.addEventListener('abort', abort, { once: true });
  });
}

/** Resolve an original selected on the full-day timeline, even when its details page isn't loaded. */
export async function findNvrOriginalAt(
  ctx: WorkbenchRuntimeContext, cameraId: string, timeMs: number, recordingId: string | undefined, signal: AbortSignal,
): Promise<NvrTimelineSegment> {
  const query = new URLSearchParams({ cameraId, from: new Date(timeMs).toISOString(), to: new Date(timeMs + 1).toISOString() });
  const result = await workbenchApiGet<NvrTimelinePayload>(ctx, `/api/recordings/timeline?${query}`, { signal, timeoutMs: 12000 });
  if (!result.ok || !result.data) throw new Error(result.error || '查询原片失败');
  const original = recordingId
    ? result.data.segments.find((segment) => segment.id === recordingId)
    : result.data.segments[0];
  if (!original) throw new Error('该位置的原片已不可用，请刷新时间轴后重试');
  return original;
}

/** A preparation is ready only when all resources of its finite range are published. */
export async function prepareNvrRange(
  ctx: WorkbenchRuntimeContext,
  kind: 'playback' | 'export',
  body: { cameraId: string; from: string; to: string },
  signal: AbortSignal,
  onProgress?: (job: NvrPreparation) => void,
): Promise<NvrPreparation> {
  let jobId: string | null = null;
  let ready = false;
  try {
    let result = await workbenchApiPost<NvrPreparation>(ctx, `/api/recordings/prepare-${kind}`, body,
      { signal, timeoutMs: 15000 });
    jobId = result.data?.jobId ?? null;
    const deadline = Date.now() + 600_000;
    while (!signal.aborted) {
      if (!result.ok || !result.data) throw new Error(result.error || '准备录像失败');
      const job = result.data;
      jobId = job.jobId;
      onProgress?.(job);
      if (job.state === 'ready') { ready = true; return job; }
      if (job.state === 'failed' || job.state === 'cancelled') throw new Error(job.error?.message || '录像准备已停止');
      if (!jobId || Date.now() >= deadline) throw new Error('准备录像超时，请缩小范围后重试');
      await pause(1000, signal);
      result = await workbenchApiGet<NvrPreparation>(ctx, `/api/recordings/preparations/${encodeURIComponent(jobId)}`,
        { signal, timeoutMs: 15000 });
    }
    throw new DOMException('Cancelled', 'AbortError');
  } finally {
    if (jobId && !ready) {
      void workbenchApiPost(ctx, '/api/recordings/cancel-preparation', { jobId }, { timeoutMs: 5000 });
    }
  }
}
