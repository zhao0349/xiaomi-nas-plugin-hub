import { useCallback, useEffect, useRef, useState } from 'react';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';
import { AdaptivePicker } from '../../components/AdaptivePicker';
import type { WorkbenchExecutionMode } from '../../lib/m5cWorkbenches';
import { exclusiveEndMs, locatePlayback, recentPlaybackBounds } from '../../lib/nvrContinuousPlayback';
import {
  createDemoTimeline, extractLocalCalendarDate, recordingLocalTimeToIso,
  type NvrCameraItem, type NvrCapabilities, type NvrDaysPayload, type NvrEngineStatus, type NvrTimelineGap,
} from '../../lib/nvrState';
import { workbenchApiGet, type WorkbenchRuntimeContext } from '../../lib/workbenchClient';
import { NvrPlaybackVideo } from './NvrPlaybackVideo';
import { captureVideoFramePng } from '../../lib/nvrPlayer';
import { NvrTimelineBar } from './NvrTimelineBar';
import { deviceDate } from './nvrTimelineWindow';
import { useNvrPlaybackQueue } from './useNvrPlaybackQueue';

export interface NvrPlaybackViewProps {
  executionMode: WorkbenchExecutionMode;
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
const SPEEDS = [.5, 1, 2, 4];
function shiftDate(date: string, days: number) {
  return new Date(Date.parse(date + 'T00:00:00Z') + days * DAY).toISOString().slice(0, 10);
}
function dayStart(date: string, zone: string | null | undefined, offset: number) {
  const n = Math.abs(offset);
  const fixed = `${offset < 0 ? '-' : '+'}${String(Math.floor(n / 60)).padStart(2, '0')}:${String(n % 60).padStart(2, '0')}`;
  return Date.parse(recordingLocalTimeToIso(date, '00:00:00', zone, fixed) || '');
}

function isPanelFullscreen(panel: HTMLElement) {
  // The desktop shell virtualizes getRootNode(). The panel still matches the browser's fullscreen state.
  return panel.matches(':fullscreen');
}

function CameraPlayback({ cameraId, executionMode, runtimeCtx, capabilities, ensureMediaSession, deviceTimeZone, onOpenRecordings }:
  NvrPlaybackViewProps & { cameraId: string }) {
  const demo = executionMode === 'demo';
  const [bounds, setBounds] = useState<Bounds | null>(null);
  const [days, setDays] = useState<string[]>([]);
  const [metaError, setMetaError] = useState('');
  const [snapshotNotice, setSnapshotNotice] = useState('');
  const playbackPanel = useRef<HTMLDivElement>(null);
  const [nativeFullscreen, setNativeFullscreen] = useState(false);
  const [windowFullscreen, setWindowFullscreen] = useState(false);
  const fullscreen = nativeFullscreen || windowFullscreen;
  useEffect(() => {
    const panel = playbackPanel.current;
    if (!panel) return;
    const sync = () => setNativeFullscreen(isPanelFullscreen(panel));
    panel.addEventListener('fullscreenchange', sync);
    return () => panel.removeEventListener('fullscreenchange', sync);
  }, []);
  useEffect(() => {
    if (!windowFullscreen) return;
    const escape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setWindowFullscreen(false);
    };
    document.addEventListener('keydown', escape);
    return () => document.removeEventListener('keydown', escape);
  }, [windowFullscreen]);

  async function toggleFullscreen() {
    const panel = playbackPanel.current;
    if (!panel) return;
    if (windowFullscreen) { setWindowFullscreen(false); return; }
    if (isPanelFullscreen(panel)) {
      try { await panel.ownerDocument.exitFullscreen(); }
      catch { /* The browser can leave fullscreen before this click completes. */ }
      setNativeFullscreen(isPanelFullscreen(panel));
      return;
    }
    if (panel.ownerDocument.fullscreenEnabled && panel.requestFullscreen) {
      try {
        await panel.requestFullscreen();
        setNativeFullscreen(isPanelFullscreen(panel));
        return;
      }
      catch { /* Some embedded clients only allow expansion inside the workbench. */ }
    }
    setWindowFullscreen(true);
  }
  const [revision, setRevision] = useState(0);
  const queue = useNvrPlaybackQueue(demo ? null : runtimeCtx, cameraId, capabilities.mediaBasePath,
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
      if (demo) {
        const date = extractLocalCalendarDate();
        const rows = createDemoTimeline(cameraId, date).segments;
        setBounds({ firstStart: rows[0].startTime, lastEnd: rows[rows.length - 1].endTime,
          deviceToday: date, deviceUtcOffsetMinutes: -new Date().getTimezoneOffset() });
        setDays([date]);
        position.current(Date.parse(rows[0].startTime));
        return;
      }
      if (!runtimeCtx) return;
      const camera = encodeURIComponent(cameraId);
      const result = await workbenchApiGet<Bounds>(runtimeCtx, `/api/recordings/bounds?cameraId=${camera}`, { signal: request.signal });
      if (request.signal.aborted) return;
      if (!result.ok || !result.data) throw new Error(result.error || '无法读取录像范围');
      const info = result.data;
      const tz = info.deviceTimeZone || deviceTimeZone;
      const off = info.deviceUtcOffsetMinutes ?? 0;
      const firstOfToday = dayStart(info.deviceToday, tz, off);
      const recent = await recentPlaybackBounds(info.firstStart, info.lastEnd, dayStart(shiftDate(info.deviceToday, -29), tz, off),
        ms => locatePlayback(runtimeCtx, cameraId, ms, request.signal));
      if (request.signal.aborted) return;
      if (recent.firstStart && recent.lastEnd && !hasSelection.current) {
        // Open the latest populated day with its first recording selected and paused.
        const lastMs = exclusiveEndMs(recent.lastEnd) - 1;
        const first = Math.max(Date.parse(recent.firstStart), lastMs >= firstOfToday
          ? firstOfToday : dayStart(deviceDate(lastMs, tz, off), tz, off));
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
        if (demo || document.visibilityState !== 'hidden') {
          await read();
          if (!request.signal.aborted) setMetaError('');
        }
      } catch (err) {
        if (!request.signal.aborted) setMetaError(err instanceof Error ? err.message : '无法读取录像');
      } finally {
        if (!demo && !request.signal.aborted) timer = window.setTimeout(() => void refresh(), 30_000);
      }
    };
    void refresh();
    return () => { request.abort(); window.clearTimeout(timer); };
  }, [cameraId, demo, runtimeCtx, deviceTimeZone, revision]);

  const loadCoverage = useCallback(async (fromMs: number, toMs: number, signal: AbortSignal): Promise<NvrTimelineGap[]> => {
    if (demo) {
      const selected = createDemoTimeline(cameraId, extractLocalCalendarDate()).segments;
      return selected.filter(s => Date.parse(s.startTime) < toMs && Date.parse(s.endTime) > fromMs);
    }
    if (!runtimeCtx) return [];
    const q = new URLSearchParams({ cameraId, from: new Date(fromMs).toISOString(), to: new Date(toMs).toISOString() });
    const r = await workbenchApiGet<{ coverage: NvrTimelineGap[] }>(runtimeCtx, `/api/recordings/coverage?${q}`, { signal });
    if (!r.ok || !r.data) throw new Error(r.error || '无法载入时间轴');
    return r.data.coverage;
  }, [cameraId, demo, runtimeCtx]);

  const latestLookup = useRef<AbortController | null>(null);
  useEffect(() => () => latestLookup.current?.abort(), []);
  const seek = (ms: number, end?: number) => {
    latestLookup.current?.abort();
    if (!bounds?.firstStart || !bounds.lastEnd) return;
    const first = Date.parse(bounds.firstStart);
    const last = exclusiveEndMs(bounds.lastEnd);
    if (end !== undefined && (end <= first || ms >= last)) return;
    ms = Math.max(first, Math.min(ms, last));
    if (demo) {
      const row = createDemoTimeline(cameraId, today).segments.find(s => Date.parse(s.endTime) > ms);
      if (row && (end === undefined || Date.parse(row.startTime) < end)) queue.updateTime(Math.max(ms, Date.parse(row.startTime)));
      else queue.setNotice('该时间后没有录像');
    } else queue.seek(ms, end);
  };
  const seekLatest = async () => {
    if (!bounds?.lastEnd) return;
    if (demo) {
      const latest = createDemoTimeline(cameraId, today).segments.at(-1);
      if (latest) seek(Date.parse(latest.startTime));
      return;
    }
    if (!runtimeCtx) return;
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
  const toggle = () => { if (bounds?.firstStart && !demo) queue.toggle(); };
  const canPlay = Boolean(bounds?.firstStart);
  const selectedDate = deviceDate(queue.timeMs, zone, offset);
  function snapshot() {
    if (demo) { setSnapshotNotice('演示沙箱：已模拟抓拍当前回看画面'); return; }
    const active = queue.clips[0];
    const video = active && queue.players.current.get(active.jobId)?.video;
    const result = captureVideoFramePng(video && video.readyState >= 2 ? video : null, `nvr-vod-${selectedDate}`);
    setSnapshotNotice(result.ok ? `已抓拍 ${result.filename}` : result.error || '抓拍失败');
  }
  return (
    <div ref={playbackPanel} className={`hg-nvr-playback-main${fullscreen ? ' is-expanded' : ''}${windowFullscreen ? ' is-window-fullscreen' : ''}`}>
      <div className="hg-dm-panel hg-nvr-stage-card">
        <div className="hg-nvr-stage-box" role="button" aria-label={queue.playing ? '暂停回看' : '播放录像'}
          aria-pressed={queue.playing} tabIndex={canPlay ? 0 : -1} data-testid="nvr-playback-stage"
          onClick={toggle} onKeyDown={e => { if (e.key === ' ' || e.key === 'Enter') { e.preventDefault(); toggle(); } }}>
          {queue.clips.map((clip, i) => <NvrPlaybackVideo key={clip.jobId} clip={clip} active={i === 0} playing={queue.playing}
            rate={queue.rate} muted={queue.muted} players={queue.players} ensureSession={ensureMediaSession}
            onProgress={queue.progress} onEnded={queue.finished} onError={queue.failed} onBlocked={queue.blocked} />)}
          {(!queue.clips.length || !queue.playing || queue.loading) && <div className="hg-nvr-playback-overlay"
            style={{ position: 'absolute', color: 'white', pointerEvents: 'none' }} aria-hidden="true">
            {queue.loading ? (queue.playing ? '正在准备回看，准备就绪后播放…' : '正在准备回看，准备就绪后暂停…') : !bounds ? '正在读取录像…' : !canPlay ? '近 30 天暂无录像' : demo ? '回看预览' : <HyperGlassIcon name="play" size={38} />}
          </div>}
        </div>
        {bounds && !canPlay && <button type="button" className="hg-btn hg-btn-sm" onClick={onOpenRecordings}>
          到录像管理查看原片</button>}
        <div className="hg-nvr-controls-bar">
          <div className="hg-nvr-controls-group" role="group" aria-label="回看倍速">
            {SPEEDS.map(speed => <button key={speed} type="button" aria-pressed={queue.rate === speed}
              className={`hg-btn hg-btn-sm hg-tabular${queue.rate === speed ? ' hg-btn-primary' : ''}`}
              data-testid={`nvr-playback-rate-${speed}`} onClick={() => queue.setRate(speed)}>{speed}×</button>)}
          </div>
          <div className="hg-nvr-controls-group">
            <button type="button" className="hg-btn hg-btn-sm" disabled={!canPlay || demo} onClick={toggle}>
              <HyperGlassIcon name={queue.playing ? 'pause' : 'play'} size={16} />{queue.playing ? '暂停' : '播放'}
            </button>
            <button type="button" className="hg-btn hg-btn-sm" aria-pressed={queue.muted} data-testid="nvr-playback-mute"
              onClick={() => queue.setMuted(!queue.muted)}><HyperGlassIcon name={queue.muted ? 'volume-off' : 'volume-on'} size={16} />
              {queue.muted ? '开启声音' : '静音'}</button>
            <button type="button" className="hg-btn hg-btn-sm" disabled={!queue.clips.length && !demo}
              data-testid="nvr-playback-snapshot" onClick={snapshot}><HyperGlassIcon name="snapshot" size={16} />抓拍</button>
            <button type="button" className="hg-btn hg-btn-sm" aria-pressed={fullscreen} data-testid="nvr-playback-fullscreen-btn"
              onClick={() => void toggleFullscreen()}>
              <HyperGlassIcon name={fullscreen ? 'fullscreen-exit' : 'fullscreen'} size={16} />
              {fullscreen ? '退出全屏' : '全屏'}
            </button>
          </div>
        </div>
        {snapshotNotice && <div role="status" className="hg-nvr-notice-box">{snapshotNotice}</div>}
        {metaError && <div role="alert" className="hg-nvr-banner is-error">{metaError}
          <button type="button" className="hg-btn hg-btn-sm" onClick={() => setRevision(i => i + 1)}>重新读取</button></div>}
        {queue.notice && <div role="status" className="hg-nvr-notice-box">{queue.notice}
          {canPlay && !demo && <button type="button" className="hg-btn hg-btn-sm" onClick={() => queue.seek(queue.timeMs)}>重新定位</button>}</div>}
      </div>
      {bounds && <NvrTimelineBar timeMs={queue.timeMs} selectedDate={selectedDate} deviceToday={today}
        deviceTimeZone={zone} deviceUtcOffsetMinutes={offset} recordedDays={days} bounds={bounds}
        cacheKey={`${cameraId}/${executionMode}/${revision}`} loadCoverage={loadCoverage}
        onLatest={() => void seekLatest()} onSeek={ms => seek(ms)} onSelectDate={date => seek(dayStart(date, zone, offset), dayStart(shiftDate(date, 1), zone, offset))} />}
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
    <CameraPlayback key={`${camera.id}/${props.executionMode}/${props.runtimeCtx?.basePath}/${props.runtimeCtx?.sessionToken}`}
      {...props} cameraId={camera.id} />
  </div>;
}
