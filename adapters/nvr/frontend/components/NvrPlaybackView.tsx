import { useCallback, useEffect, useRef, useState } from 'react';
import { AdaptivePicker } from '../../../../frontend/src/components/AdaptivePicker';
import { useToast } from '../../../../frontend/src/components/NotificationCenterProvider';
import { SrOnly } from '../../../../frontend/src/components/SrOnly';
import { exclusiveEndMs, locatePlayback, recentPlaybackBounds } from '../lib/nvrContinuousPlayback';
import { dispatchNvrSnapshotDownload } from '../lib/nvrDownloadBridge';
import {
  recordingDayStartMs,
  type NvrCameraItem, type NvrCapabilities, type NvrDaysPayload, type NvrEngineStatus, type NvrTimelineGap,
} from '../lib/nvrState';
import { workbenchApiGet, type WorkbenchRuntimeContext } from '../../../../frontend/src/lib/workbenchClient';
import { NvrPlaybackVideo } from './NvrPlaybackVideo';
import { NvrFullscreenStage, useNvrFullscreen } from './NvrFullscreenStage';
import { NVR_PLAYBACK_RATES } from './NvrPlayerControls';
import { captureVideoFramePngBlob } from '../lib/nvrPlayer';
import { NvrTimelineBar } from './NvrTimelineBar';
import { deviceDate, formatDeviceClockTime, isValidClockTime } from './nvrTimelineWindow';
import { useNvrPlaybackQueue } from './useNvrPlaybackQueue';

export interface NvrPlaybackViewProps {
  cameras: NvrCameraItem[];
  capabilities: NvrCapabilities;
  runtimeCtx: WorkbenchRuntimeContext | null;
  ensureMediaSession: (force?: boolean) => Promise<boolean>;
  deviceTimeZone?: string | null;
  engineStatus: NvrEngineStatus;
  onOpenStorage: () => void;
  onOpenRecordings: () => void;
}

interface Bounds {
  firstStart: string | null; lastEnd: string | null; deviceToday: string;
  deviceTimeZone?: string | null; deviceUtcOffsetMinutes?: number;
}

const DAY = 86_400_000;
function shiftDate(date: string, days: number) {
  return new Date(Date.parse(date + 'T00:00:00Z') + days * DAY).toISOString().slice(0, 10);
}
function CameraPlayback({ cameras, cameraId, runtimeCtx, capabilities, ensureMediaSession, deviceTimeZone, onOpenRecordings }:
  NvrPlaybackViewProps & { cameraId: string }) {
  const [bounds, setBounds] = useState<Bounds | null>(null);
  const [days, setDays] = useState<string[]>([]);
  const [metaError, setMetaError] = useState('');
  const toast = useToast();
  const [snapshotBusy, setSnapshotBusy] = useState(false);
  const fs = useNvrFullscreen();
  const [revision, setRevision] = useState(0);
  const queue = useNvrPlaybackQueue(runtimeCtx, cameraId, capabilities.mediaBasePath,
    ensureMediaSession, Date.now());
  const position = useRef(queue.updateTime);
  position.current = queue.updateTime;
  const hasSelection = useRef(false);
  const zone = bounds?.deviceTimeZone || deviceTimeZone;
  const offset = bounds?.deviceUtcOffsetMinutes ?? -new Date().getTimezoneOffset();
  const today = bounds?.deviceToday ?? deviceDate(Date.now(), zone, offset);

  useEffect(() => {
    const request = new AbortController();
    let timer: number;
    let calendarKey = '';
    setMetaError('');
    const read = async () => {
      if (!runtimeCtx) return;
      const camera = encodeURIComponent(cameraId);
      const result = await workbenchApiGet<Bounds>(runtimeCtx, `/api/recordings/bounds?cameraId=${camera}`, { signal: request.signal });
      if (request.signal.aborted) return;
      if (!result.ok || !result.data) throw new Error(result.error || '无法读取录像范围');
      const info = result.data;
      const tz = info.deviceTimeZone || deviceTimeZone;
      const off = info.deviceUtcOffsetMinutes ?? 0;
      const firstOfToday = recordingDayStartMs(info.deviceToday, tz, off);
      const recent = await recentPlaybackBounds(info.firstStart, info.lastEnd, recordingDayStartMs(shiftDate(info.deviceToday, -29), tz, off),
        ms => locatePlayback(runtimeCtx, cameraId, ms, request.signal));
      if (request.signal.aborted) return;
      if (recent.firstStart && recent.lastEnd && !hasSelection.current) {
        // Open the latest populated day with its first recording selected and paused.
        const lastMs = exclusiveEndMs(recent.lastEnd) - 1;
        const first = Math.max(Date.parse(recent.firstStart), lastMs >= firstOfToday
          ? firstOfToday : recordingDayStartMs(deviceDate(lastMs, tz, off), tz, off));
        const segment = await locatePlayback(runtimeCtx, cameraId, first, request.signal);
        if (request.signal.aborted) return;
        if (segment) {
          position.current(Math.max(first, Date.parse(segment.startTime)));
          hasSelection.current = true;
        }
      } else if (!recent.firstStart) {
        hasSelection.current = false;
        position.current(firstOfToday);
      }
      setBounds({ ...info, ...recent });
      if (!recent.firstStart || !recent.lastEnd) { calendarKey = ''; setDays([]); return; }
      const key = [info.deviceToday, deviceDate(Date.parse(recent.firstStart), tz, off),
        deviceDate(exclusiveEndMs(recent.lastEnd) - 1, tz, off), tz, off].join('/');
      if (calendarKey === key) return;
      const months = new Set(Array.from({ length: 30 }, (_, i) => shiftDate(info.deviceToday, -i).slice(0, 7)));
      const responses = await Promise.all([...months].map(month => workbenchApiGet<NvrDaysPayload>(runtimeCtx,
        `/api/recordings/days?cameraId=${camera}&month=${month}`, { signal: request.signal })));
      if (request.signal.aborted) return;
      const failure = responses.find(res => !res.ok || !res.data);
      if (failure) throw new Error(failure.error || '无法读取录像日期');
      setDays(responses.flatMap(res => res.data!.days));
      calendarKey = key;
    };
    const refresh = async () => {
      try {
        if (document.visibilityState !== 'hidden') {
          await read();
          if (!request.signal.aborted) setMetaError('');
        }
      } catch (err) {
        if (!request.signal.aborted) setMetaError(err instanceof Error ? err.message : '无法读取录像');
      } finally {
        if (!request.signal.aborted) timer = window.setTimeout(() => void refresh(), 30_000);
      }
    };
    void refresh();
    return () => { request.abort(); window.clearTimeout(timer); };
  }, [cameraId, runtimeCtx, deviceTimeZone, revision]);

  const loadCoverage = useCallback(async (fromMs: number, toMs: number, signal: AbortSignal): Promise<{
    coverage: NvrTimelineGap[];
    motionEvents: NvrTimelineGap[];
  }> => {
    if (!runtimeCtx) return { coverage: [], motionEvents: [] };
    const q = new URLSearchParams({ cameraId, from: new Date(fromMs).toISOString(), to: new Date(toMs).toISOString() });
    const r = await workbenchApiGet<{ coverage: NvrTimelineGap[]; motionEvents?: NvrTimelineGap[] }>(
      runtimeCtx,
      `/api/recordings/coverage?${q}`,
      { signal },
    );
    if (!r.ok || !r.data) throw new Error(r.error || '无法载入时间轴');
    return {
      coverage: r.data.coverage ?? [],
      motionEvents: r.data.motionEvents ?? [],
    };
  }, [cameraId, runtimeCtx]);

  const latestLookup = useRef<AbortController | null>(null);
  useEffect(() => () => latestLookup.current?.abort(), []);
  const seek = (ms: number, end?: number) => {
    latestLookup.current?.abort();
    if (!bounds?.firstStart || !bounds.lastEnd) return;
    const first = Date.parse(bounds.firstStart);
    const last = exclusiveEndMs(bounds.lastEnd);
    if (end !== undefined && (end <= first || ms >= last)) return;
    ms = Math.max(first, Math.min(ms, last));
    queue.seek(ms, end);
  };
  const seekLatest = async () => {
    if (!bounds?.lastEnd || !runtimeCtx) return;
    latestLookup.current?.abort();
    const request = new AbortController();
    latestLookup.current = request;
    try {
      const latest = await locatePlayback(runtimeCtx, cameraId, exclusiveEndMs(bounds.lastEnd) - 1, request.signal);
      if (request.signal.aborted) return;
      if (latest) seek(Date.parse(latest.startTime));
      else setMetaError('未找到最近一段录像，请重新读取录像范围。');
    } catch (err) {
      if (!request.signal.aborted) queue.setNotice(err instanceof Error ? err.message : '无法定位最近录像');
    }
  };
  const toggle = () => { if (bounds?.firstStart) queue.toggle(); };
  const canPlay = Boolean(bounds?.firstStart);
  const selectedDate = deviceDate(queue.timeMs, zone, offset);
  const playbackClock = canPlay ? formatDeviceClockTime(queue.timeMs, zone, offset) : '--:--:--';
  const hasStatusText = queue.loading || !bounds || !canPlay;
  const showBufferPill =
    queue.playing &&
    !queue.loading &&
    Boolean(queue.activeClip) &&
    (queue.playerStatus === 'connecting' ||
      queue.playerStatus === 'buffering' ||
      queue.playerStatus === 'reconnecting');
  async function snapshot() {
    if (snapshotBusy) return;
    setSnapshotBusy(true);
    try {
      const video = queue.videoRef.current;
      const result = await captureVideoFramePngBlob(
        queue.activeClip && video && video.readyState >= 2 ? video : null,
        `nvr-vod-${selectedDate}`,
      );
      if (!result.ok || !result.blob) {
        toast(result.error || '抓拍失败');
        return;
      }
      const dispatched = await dispatchNvrSnapshotDownload({
        filename: result.filename,
        blob: result.blob,
        runtimeCtx,
        downloadBridge: capabilities.downloadBridge,
      });
      toast(
        dispatched.ok
          ? dispatched.dispatchedVia === 'browser_blob'
            ? `已抓拍 ${result.filename}`
            : dispatched.message
          : dispatched.message || dispatched.error || '抓拍失败',
      );
    } finally {
      setSnapshotBusy(false);
    }
  }
  return (
    <div className="hg-nvr-playback-main">
      <div className="hg-dm-panel hg-nvr-stage-card">
        <NvrFullscreenStage
          controls={fs}
          paused={!queue.playing}
          showInlinePlay={canPlay && !queue.loading && Boolean(bounds)}
          hideFullscreenCenterButton={queue.loading || showBufferPill}
          role={canPlay ? 'button' : undefined}
          aria-label={canPlay ? (queue.playing ? '暂停回看' : '播放录像') : undefined}
          aria-pressed={canPlay ? queue.playing : undefined}
          tabIndex={canPlay ? 0 : -1}
          data-testid="nvr-playback-stage"
          onClick={canPlay ? toggle : undefined}
          onKeyDown={canPlay ? e => { if (e.key === ' ' || e.key === 'Enter') { e.preventDefault(); toggle(); } } : undefined}
          bar={{
            playing: queue.playing,
            canPlay,
            onTogglePlay: toggle,
            playTestId: 'nvr-playback-play-toggle-btn',
            leftSlot: isValidClockTime(playbackClock) ? (
              <time className="nvr-player-time hg-tabular-nums" dateTime={playbackClock}>
                <SrOnly>当前回看时间 </SrOnly>
                {playbackClock}
              </time>
            ) : (
              <span className="nvr-player-time hg-tabular-nums">
                <SrOnly>当前回看时间 </SrOnly>
                {playbackClock}
              </span>
            ),
            snapshot: {
              busy: snapshotBusy,
              disabled: !queue.activeClip || snapshotBusy,
              onClick: () => void snapshot(),
              testId: 'nvr-playback-snapshot',
            },
            speed: {
              rate: queue.rate,
              rates: NVR_PLAYBACK_RATES,
              disabled: !canPlay,
              testIdPrefix: 'nvr-playback-rate',
              onSelectRate: queue.setRate,
            },
            mute: {
              muted: queue.muted,
              onToggleMute: () => queue.setMuted(!queue.muted),
              testId: 'nvr-playback-mute',
            },
            fullscreen: {
              active: fs.fullscreen,
              onToggle: () => void (fs.fullscreen ? fs.exitFullscreen() : fs.toggleFullscreen()),
              testId: 'nvr-playback-fullscreen-btn',
            },
          }}
        >
          <NvrPlaybackVideo
            clip={queue.activeClip}
            cameraName={cameras.find((c) => c.id === cameraId)?.name}
            playing={queue.playing}
            rate={queue.rate}
            muted={queue.muted}
            videoRef={queue.videoRef}
            playerRef={queue.playerRef}
            ensureSession={ensureMediaSession}
            onStatusChange={queue.handlePlayerStatus}
            onProgress={queue.progress}
            onEnded={queue.finished}
            onError={queue.failed}
            onBlocked={queue.blocked}
            onUnexpectedPause={queue.unexpectedPause}
          />
          {!fs.fullscreen && hasStatusText && (
            <div className="hg-nvr-playback-overlay is-status" aria-hidden="true">
              {queue.loading ? (queue.playing ? '正在准备回看，准备就绪后播放…' : '正在准备回看，准备就绪后暂停…') : !bounds ? '正在读取录像…' : '近 30 天暂无录像'}
            </div>
          )}
          {showBufferPill && (
            <div className="hg-nvr-playback-buffer-pill" role="status" aria-live="polite" data-testid="nvr-playback-buffer-pill">
              {queue.statusDetail || (queue.playerStatus === 'reconnecting' ? '网络波动，正在恢复播放…' : '正在缓冲录像…')}
            </div>
          )}
          {fs.fullscreen && queue.loading && (
            <div className="hg-nvr-playback-buffer-pill" role="status" aria-live="polite" data-testid="nvr-playback-buffer-pill">
              {queue.playing ? '正在加载录像…' : '正在准备回看…'}
            </div>
          )}
        </NvrFullscreenStage>
        {bounds && !canPlay && <button type="button" className="hg-btn hg-btn-sm" onClick={onOpenRecordings}>
          到录像管理查看原片</button>}
        {metaError && <div role="alert" className="hg-nvr-banner is-error">{metaError}
          <button type="button" className="hg-btn hg-btn-sm" onClick={() => setRevision(i => i + 1)}>重新读取</button></div>}
        {queue.notice && <div role="status" className="hg-nvr-notice-box">{queue.notice}
          {canPlay && <button type="button" className="hg-btn hg-btn-sm" onClick={() => queue.seek(queue.timeMs)}>重新定位</button>}</div>}
      </div>
      {bounds && <NvrTimelineBar timeMs={queue.timeMs} selectedDate={selectedDate} deviceToday={today}
        deviceTimeZone={zone} deviceUtcOffsetMinutes={offset} recordedDays={days} bounds={bounds}
        cacheKey={`${cameraId}/${revision}`} loadCoverage={loadCoverage}
        isMotionCamera={cameras.find((c) => c.id === cameraId)?.recordingMode === 'motion'}
        onLatest={() => void seekLatest()} onSeek={ms => seek(ms)} onSelectDate={date => seek(recordingDayStartMs(date, zone, offset), recordingDayStartMs(shiftDate(date, 1), zone, offset))} />}
    </div>
  );
}

export function NvrPlaybackView(props: NvrPlaybackViewProps) {
  const [selection, setSelection] = useState('');
  const camera = props.cameras.find(c => c.id === selection) || props.cameras[0];
  if (props.engineStatus !== 'running') return <div className="hg-dm-panel" data-testid="nvr-playback-view">
    <p>启动录像引擎后即可使用时间轴回看。已保存的原片可在录像管理中播放。</p>
    <div className="hg-nvr-controls-group"><button type="button" className="hg-btn hg-btn-primary" onClick={props.onOpenStorage}>存储与引擎</button>
      <button type="button" className="hg-btn" onClick={props.onOpenRecordings}>录像管理</button></div>
  </div>;
  if (!camera) return <div className="hg-dm-panel" data-testid="nvr-playback-view">请先添加摄像头。</div>;
  return <div className="hg-nvr-playback-root" data-testid="nvr-playback-view">
    {props.cameras.length > 1 && <AdaptivePicker label="摄像机" sheetTitle="选择摄像机" variant="dual-line"
      options={props.cameras.map(c => ({ value: c.id, label: c.name }))} value={camera.id} onChange={setSelection} />}
    <CameraPlayback key={`${camera.id}/${props.runtimeCtx?.basePath}/${props.runtimeCtx?.sessionToken}`}
      {...props} cameraId={camera.id} />
  </div>;
}
