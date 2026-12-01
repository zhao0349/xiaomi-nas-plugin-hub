import React, { useEffect, useMemo, useRef, useState } from 'react';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import { findNvrOriginalAt, prepareNvrRange } from '../../lib/nvrPreparation';
import type { WorkbenchExecutionMode } from '../../lib/m5cWorkbenches';
import { dispatchNvrPreparedDownload } from '../../lib/nvrDownloadBridge';
import {
  attachNvrVideoPlayer,
  captureVideoFramePng,
  type NvrVideoPlayerHandle,
  type NvrVideoPlayerStatus,
} from '../../lib/nvrPlayer';
import {
  createDemoTimeline,
  extractLocalCalendarDate,
  extractLocalCalendarMonth,
  playbackSecondsToWallTime,
  wallTimeToPlaybackSeconds,
  formatAudioCodecLabel,
  formatClockTime,
  formatDurationHms,
  formatStorageCapacity,
  isG711AudioCodec,
  resolveNvrMediaUrl,
  recordingLocalTimeToIso,
  type NvrPreparation,
  type NvrCameraItem,
  type NvrCapabilities,
  type NvrDaysPayload,
  type NvrDownloadMode,
  type NvrPrepareDownloadResponse,
  type NvrTimelinePayload,
  type NvrTimelineSegment,
} from '../../lib/nvrState';
import {
  workbenchApiGet,
  workbenchApiPost,
  type WorkbenchRuntimeContext,
} from '../../lib/workbenchClient';
import { NvrTimelineBar } from './NvrTimelineBar';

export interface NvrPlaybackViewProps {
  executionMode: WorkbenchExecutionMode;
  cameras: NvrCameraItem[];
  capabilities: NvrCapabilities;
  runtimeCtx: WorkbenchRuntimeContext | null;
  ensureMediaSession: (force?: boolean) => Promise<boolean>;
  deviceTimeZone?: string | null;
}

const SPEED_OPTIONS = [0.5, 1, 2, 4] as const;
const hasVisibleOverlap = (job: NvrPreparation) => job.overlaps?.some((range) =>
  Date.parse(range.endTime) - Date.parse(range.startTime) >= 1000);

export const NvrPlaybackView: React.FC<NvrPlaybackViewProps> = ({
  executionMode,
  cameras,
  capabilities,
  runtimeCtx,
  ensureMediaSession,
  deviceTimeZone,
}) => {
  const stageRef = useRef<HTMLDivElement | null>(null);
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const playerHandleRef = useRef<NvrVideoPlayerHandle | null>(null);

  const [selectedCameraId, setSelectedCameraId] = useState<string>(() => cameras[0]?.id ?? '');
  const [selectedDate, setSelectedDate] = useState<string>(() => extractLocalCalendarDate());
  const [calendarMonth, setCalendarMonth] = useState<string>(() =>
    extractLocalCalendarMonth(extractLocalCalendarDate()),
  );
  const [recordedDays, setRecordedDays] = useState<string[]>([]);
  const [timeline, setTimeline] = useState<NvrTimelinePayload | null>(null);
  const [loadingTimeline, setLoadingTimeline] = useState<boolean>(false);
  const [timelineError, setTimelineError] = useState<string | null>(null);
  const [timelineRefresh, setTimelineRefresh] = useState(0);

  const [activeSegmentId, setActiveSegmentId] = useState<string | null>(null);
  const [currentDaySec, setCurrentDaySec] = useState<number>(0);
  const [muted, setMuted] = useState<boolean>(false);
  const [playbackRate, setPlaybackRate] = useState<number>(1);
  const [playbackWindowSec, setPlaybackWindowSec] = useState<60 | 120 | 300>(300);
  const [forceRawMp4, setForceRawMp4] = useState<boolean>(false);
  const [playerStatus, setPlayerStatus] = useState<NvrVideoPlayerStatus>('idle');
  const [playerError, setPlayerError] = useState<string | null>(null);
  const [actionTip, setActionTip] = useState<string | null>(null);
  const [playbackTarget, setPlaybackTarget] = useState<{
    cameraId: string; date: string; timeMs: number; segment?: NvrTimelineSegment; recordingId?: string;
  } | null>(null);
  const [playbackSession, setPlaybackSession] = useState<{
    job: NvrPreparation; initialSeekSec: number; sourceUrl: string; kind: 'hls' | 'mp4';
  } | null>(null);
  const [preparingPlayback, setPreparingPlayback] = useState<string | null>(null);
  const [rangeEnded, setRangeEnded] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const scopeRef = useRef('');
  const pageRequestRef = useRef<AbortController | null>(null);
  const dateTouchedRef = useRef(false);
  const deviceDateAdoptedRef = useRef(false);
  const timelineRef = useRef(timeline);
  timelineRef.current = timeline;

  const [downloadChoiceSeg, setDownloadChoiceSeg] = useState<NvrTimelineSegment | null>(null);
  const [downloadMode, setDownloadMode] = useState<NvrDownloadMode>('original');
  const [preparingDownloadId, setPreparingDownloadId] = useState<string | null>(null);
  const [exportStart, setExportStart] = useState('00:00:00');
  const [exportEnd, setExportEnd] = useState('00:05:00');
  const [exportBusy, setExportBusy] = useState(false);
  const exportRequestRef = useRef<AbortController | null>(null);
  const [downloadNotice, setDownloadNotice] = useState<{
    tone: 'ok' | 'info' | 'error'; text: string; fallbackUrl?: string | null; filename?: string;
  } | null>(null);

  useEffect(() => {
    if (!cameras.some((c) => c.id === selectedCameraId)) setSelectedCameraId(cameras[0]?.id ?? '');
  }, [cameras, selectedCameraId]);

  const activeSegment = useMemo(
    () => timeline?.segments.find((item) => item.id === activeSegmentId) ??
      (playbackTarget?.segment?.id === activeSegmentId ? playbackTarget.segment : null),
    [timeline?.segments, activeSegmentId, playbackTarget],
  );
  const clock = (iso: string) => formatClockTime(iso, timeline?.deviceTimeZone || deviceTimeZone);
  const audioLabel = (segment: NvrTimelineSegment) => segment.audioKnown === false
    ? '音轨待播放时确认' : formatAudioCodecLabel(segment.audioCodec);

  useEffect(() => {
    if (!selectedCameraId) { setRecordedDays([]); return; }
    if (executionMode === 'demo') {
      const today = extractLocalCalendarDate();
      setRecordedDays(calendarMonth === extractLocalCalendarMonth(today) ? [today] : []);
      return;
    }
    if (!runtimeCtx) return;
    const request = new AbortController();
    void workbenchApiGet<NvrDaysPayload>(runtimeCtx,
      `/api/recordings/days?cameraId=${encodeURIComponent(selectedCameraId)}&month=${encodeURIComponent(calendarMonth)}`,
      { timeoutMs: 10000, signal: request.signal }).then((res) => {
      if (request.signal.aborted || !res.ok || !res.data) return;
      setRecordedDays(res.data.days);
      if (!deviceDateAdoptedRef.current && res.data.deviceToday) {
        deviceDateAdoptedRef.current = true;
        if (!dateTouchedRef.current) {
          setSelectedDate(res.data.deviceToday);
          setCalendarMonth(extractLocalCalendarMonth(res.data.deviceToday));
        }
      }
    });
    return () => request.abort();
  }, [executionMode, runtimeCtx, selectedCameraId, calendarMonth, timelineRefresh]);

  // Refresh metadata in place. A different camera/day closes playback; a refresh never does.
  useEffect(() => {
    const scope = `${selectedCameraId}|${selectedDate}|${runtimeCtx?.basePath || ''}`;
    if (scopeRef.current !== scope) {
      scopeRef.current = scope;
      setTimeline(null);
      setPlaybackTarget(null);
      setPlaybackSession(null);
      setActiveSegmentId(null);
      setCurrentDaySec(0);
      setForceRawMp4(false);
      setPlayerError(null);
      setActionTip(null);
      exportRequestRef.current?.abort();
    }
    pageRequestRef.current?.abort();
    pageRequestRef.current = null;
    setLoadingMore(false);
    setTimelineError(null);
    if (!selectedCameraId || !selectedDate) return;
    if (executionMode === 'demo') {
      setTimeline(createDemoTimeline(selectedCameraId, selectedDate));
      return;
    }
    if (!runtimeCtx) return;
    const request = new AbortController();
    setLoadingTimeline(true);
    void workbenchApiGet<NvrTimelinePayload>(runtimeCtx,
      `/api/recordings/timeline?cameraId=${encodeURIComponent(selectedCameraId)}&date=${encodeURIComponent(selectedDate)}&limit=100`,
      { timeoutMs: 12000, signal: request.signal }).then((res) => {
      if (request.signal.aborted) return;
      setLoadingTimeline(false);
      if (!res.ok || !res.data) { setTimelineError(res.error || '加载当日录像时间轴失败'); return; }
      setTimeline(res.data);
    });
    return () => { request.abort(); pageRequestRef.current?.abort(); };
  }, [executionMode, runtimeCtx, selectedCameraId, selectedDate, timelineRefresh]);

  const loadMore = async () => {
    if (!runtimeCtx || !timeline?.nextCursor || loadingMore || pageRequestRef.current) return;
    const request = new AbortController();
    pageRequestRef.current = request;
    setLoadingMore(true);
    const res = await workbenchApiGet<NvrTimelinePayload>(runtimeCtx,
      `/api/recordings/timeline?cameraId=${encodeURIComponent(selectedCameraId)}&date=${encodeURIComponent(selectedDate)}&limit=100&seq=${encodeURIComponent(timeline.nextCursor)}`,
      { timeoutMs: 12000, signal: request.signal });
    if (pageRequestRef.current === request) pageRequestRef.current = null;
    if (request.signal.aborted) return;
    setLoadingMore(false);
    if (!res.ok || !res.data) { setTimelineError(res.error || '加载更多录像失败'); return; }
    const next = res.data;
    setTimeline((previous) => previous && previous.from === next.from && previous.cameraId === next.cameraId
      ? { ...next, segments: [...previous.segments, ...next.segments.filter((item) => !previous.segments.some((old) => old.id === item.id))] }
      : previous);
  };

  // Each explicit selection prepares one finite range. Moving between physical files never enters this effect.
  useEffect(() => {
    setPlaybackSession(null);
    setRangeEnded(false);
    setPlayerError(null);
    if (!playbackTarget || playbackTarget.cameraId !== selectedCameraId || playbackTarget.date !== selectedDate ||
        executionMode !== 'live' || !runtimeCtx) {
      setPreparingPlayback(null);
      return;
    }
    const request = new AbortController();
    let readyJobId: string | null = null;
    const releaseReadyJob = () => {
      if (!readyJobId) return;
      const jobId = readyJobId;
      readyJobId = null;
      void workbenchApiPost(runtimeCtx, '/api/recordings/cancel-preparation', { jobId }, { timeoutMs: 5000 });
    };
    setPreparingPlayback('正在准备所选录像范围…');
    const start = playbackTarget.timeMs;
    const dayEnd = Date.parse(timelineRef.current?.to ?? '');
    void (async () => {
      try {
        if (!await ensureMediaSession(false)) throw new Error('媒体授权已失效，请重新进入页面或重试。');
        if (request.signal.aborted) return;
        if (forceRawMp4) {
          const segment = playbackTarget.segment ?? await findNvrOriginalAt(runtimeCtx, selectedCameraId, start,
            playbackTarget.recordingId, request.signal);
          if (request.signal.aborted) return;
          const sourceUrl = resolveNvrMediaUrl(runtimeCtx, segment.playUrl, capabilities.mediaBasePath);
          if (!sourceUrl) throw new Error('无法解析原片媒体路径');
          setPlaybackSession({ kind: 'mp4', sourceUrl,
            initialSeekSec: Math.max(0, (start - Date.parse(segment.startTime)) / 1000),
            job: { jobId: '', state: 'ready', actualRange: { from: segment.startTime, to: segment.endTime },
              entries: [{ recordingId: segment.id, startTime: segment.startTime, endTime: segment.endTime,
                mediaStartSec: 0, mediaEndSec: segment.durationSec }] },
          });
          return;
        }
        const job = await prepareNvrRange(runtimeCtx, 'playback', {
          cameraId: selectedCameraId, from: new Date(start).toISOString(),
          to: new Date(Math.min(start + playbackWindowSec * 1000,
            Number.isFinite(dayEnd) ? dayEnd : start + playbackWindowSec * 1000)).toISOString(),
        }, request.signal, (next) => setPreparingPlayback(next.state === 'queued' ? '正在等待录像准备…' : '正在准备所选录像范围…'));
        readyJobId = job.jobId;
        if (request.signal.aborted) { releaseReadyJob(); return; }
        const sourceUrl = resolveNvrMediaUrl(runtimeCtx, job.mediaUrl || '', capabilities.mediaBasePath);
        if (!sourceUrl || !job.entries?.length || !job.actualRange) throw new Error('录像准备结果不完整，请重试');
        setPlaybackSession({ job, kind: 'hls', sourceUrl,
          initialSeekSec: wallTimeToPlaybackSeconds(job.entries, start) ?? 0 });
        setActiveSegmentId(job.entries[0].recordingId);
        const notices = [];
        if (job.gaps?.length) notices.push('所选范围含录像空档，播放会跳到下一段已有录像；时间轴保留实际空档。');
        if (hasVisibleOverlap(job)) notices.push('原片时间戳存在重叠，重叠画面将保留，时间轴可能短暂回退。');
        if (notices.length) setActionTip(notices.join(' '));
      } catch (error) {
        releaseReadyJob();
        if (!request.signal.aborted) {
          setPlayerStatus('error');
          setPlayerError(error instanceof Error ? error.message : '准备回放失败');
        }
      } finally {
        if (!request.signal.aborted) setPreparingPlayback(null);
      }
    })();
    return () => { request.abort(); releaseReadyJob(); };
  }, [playbackTarget, playbackWindowSec, forceRawMp4, executionMode, runtimeCtx, selectedCameraId, selectedDate, capabilities.mediaBasePath, ensureMediaSession]);

  useEffect(() => {
    const video = videoRef.current;
    if (!video || !playbackSession || executionMode !== 'live') return;
    const session = playbackSession;
    const handle = attachNvrVideoPlayer({
      video, kind: session.kind, sourceUrl: session.sourceUrl, isLive: false,
      muted, playbackRate, initialSeekSec: session.initialSeekSec,
      ensureSession: ensureMediaSession, onStatusChange: setPlayerStatus,
      onMediaError: (reason) => setPlayerError(reason),
      onEnded: () => { setRangeEnded(true); setActionTip('所选范围播放结束，可继续下一范围或重新定位。'); },
    });
    playerHandleRef.current = handle;
    const updateTime = () => {
      const point = playbackSecondsToWallTime(session.job.entries ?? [], video.currentTime);
      const dayStart = Date.parse(timelineRef.current?.from ?? '');
      if (!point || !Number.isFinite(dayStart)) return;
      setCurrentDaySec(Math.max(0, (point.timeMs - dayStart) / 1000));
      setActiveSegmentId(point.recordingId);
    };
    video.addEventListener('timeupdate', updateTime);
    return () => {
      video.removeEventListener('timeupdate', updateTime);
      handle.destroy();
      if (playerHandleRef.current === handle) playerHandleRef.current = null;
    };
  }, [playbackSession, executionMode, ensureMediaSession]);

  useEffect(() => { playerHandleRef.current?.setPlaybackRate(playbackRate); }, [playbackRate]);
  useEffect(() => { playerHandleRef.current?.setMuted(muted); }, [muted]);
  useEffect(() => () => { exportRequestRef.current?.abort(); }, []);

  const handleSeekDaySeconds = (daySec: number, selectedSegment?: NvrTimelineSegment) => {
    if (!timeline) return;
    const dayStart = Date.parse(timeline.from);
    const requestedMs = dayStart + daySec * 1000;
    const covered = (timeline.coverage ?? timeline.segments).find((item) => Date.parse(item.endTime) > requestedMs);
    if (!covered) { setActionTip('这个位置之后没有已封口录像。'); return; }
    const targetMs = Math.max(requestedMs, Date.parse(covered.startTime));
    setCurrentDaySec(Math.max(0, (targetMs - dayStart) / 1000));
    setActionTip(null);
    setRangeEnded(false);
    const actual = playbackSession?.job.actualRange;
    if (actual && targetMs >= Date.parse(actual.from) && targetMs < Date.parse(actual.to) && videoRef.current) {
      const offset = wallTimeToPlaybackSeconds(playbackSession.job.entries ?? [], targetMs);
      if (offset !== null) {
        try { videoRef.current.currentTime = offset; void videoRef.current.play().catch(() => {}); return; } catch { /* Prepare again if the media element is unavailable. */ }
      }
    }
    const segment = selectedSegment ?? timeline.segments.find((item) =>
      Date.parse(item.startTime) <= targetMs && Date.parse(item.endTime) > targetMs);
    setActiveSegmentId(segment?.id ?? null);
    setForceRawMp4(false);
    setPlaybackTarget({ cameraId: selectedCameraId, date: selectedDate, timeMs: targetMs, segment });
  };

  const dispatchDownload = async (prepared: NvrPrepareDownloadResponse) => {
    if (!runtimeCtx) return;
    const dispatched = await dispatchNvrPreparedDownload({ prepared, ctx: runtimeCtx, capabilities });
    setDownloadNotice({ tone: dispatched.ok ? 'info' : 'error',
      text: dispatched.ok ? dispatched.message : dispatched.error || dispatched.message,
      fallbackUrl: dispatched.fallbackBrowserUrl, filename: prepared.filename });
  };

  const executeDownload = async (seg: NvrTimelineSegment, mode: NvrDownloadMode) => {
    setDownloadNotice(null);
    if (executionMode === 'demo') {
      setDownloadNotice({ tone: 'info', text: '演示沙箱：真实设备将准备文件并交给当前客户端保存。' });
      return;
    }
    if (!runtimeCtx || preparingDownloadId !== null) return;
    setPreparingDownloadId(seg.id);
    try {
      const prep = await workbenchApiPost<NvrPrepareDownloadResponse>(runtimeCtx, '/api/recordings/prepare-download',
        { recordingId: seg.id, mode }, { timeoutMs: mode === 'compat_aac' ? 1_840_000 : 120_000 });
      if (!prep.ok || !prep.data) throw new Error(prep.error || '准备录像下载文件失败');
      if (!await ensureMediaSession(false)) throw new Error('媒体授权已失效，无法启动下载');
      await dispatchDownload(prep.data);
    } catch (error) {
      setDownloadNotice({ tone: 'error', text: error instanceof Error ? error.message : '准备下载失败' });
    } finally { setPreparingDownloadId(null); }
  };

  const handleClickSegmentDownload = (seg: NvrTimelineSegment) => {
    if (seg.audioKnown === false || isG711AudioCodec(seg.audioCodec)) {
      setDownloadMode('original');
      setDownloadChoiceSeg(seg);
    } else void executeDownload(seg, 'original');
  };

  const exportRange = async () => {
    if (executionMode === 'demo') { setDownloadNotice({ tone: 'info', text: '演示沙箱：真实设备会按所选范围准备独立导出文件。' }); return; }
    if (!runtimeCtx || !timeline || exportBusy) return;
    const offset = timeline.from.match(/(Z|[+-]\d{2}:\d{2})$/)?.[1] ?? 'Z';
    const zone = timeline.deviceTimeZone || deviceTimeZone;
    const fromMs = Date.parse(recordingLocalTimeToIso(selectedDate, exportStart, zone, offset) || '');
    const toMs = Date.parse(recordingLocalTimeToIso(selectedDate, exportEnd, zone, offset) || '');
    if (!Number.isFinite(fromMs) || !Number.isFinite(toMs) || toMs <= fromMs ||
        fromMs < Date.parse(timeline.from) || toMs > Date.parse(timeline.to)) {
      setDownloadNotice({ tone: 'error', text: '请选择当天有效的起止时间，结束时间须晚于开始时间。' }); return;
    }
    if (toMs - fromMs > 600_000) {
      setDownloadNotice({ tone: 'error', text: '单次范围导出最长 10 分钟，请缩小起止范围。大量原片可直接从录像库复制。' }); return;
    }
    const request = new AbortController();
    exportRequestRef.current?.abort();
    exportRequestRef.current = request;
    setExportBusy(true);
    setDownloadNotice({ tone: 'info', text: '正在准备所选范围的导出文件…' });
    let readyJobId: string | null = null;
    let downloadCalled = false;
    try {
      const result = await prepareNvrRange(runtimeCtx, 'export', { cameraId: selectedCameraId,
        from: new Date(fromMs).toISOString(), to: new Date(toMs).toISOString() }, request.signal);
      readyJobId = result.jobId;
      if (request.signal.aborted) return;
      if (!result.download) throw new Error('导出文件未就绪');
      if (result.actualRange) {
        setActionTip(`实际导出 ${clock(result.actualRange.from)} – ${clock(result.actualRange.to)}${result.gaps?.length ? '，包含录像空档，文件不填充空白画面' : ''}${hasVisibleOverlap(result) ? '，原片时间戳有重叠，重叠画面已保留' : ''}。`);
      }
      if (!await ensureMediaSession(false)) throw new Error('媒体授权已失效，请重试下载');
      if (!request.signal.aborted) { downloadCalled = true; await dispatchDownload(result.download); }
    } catch (error) {
      if (!request.signal.aborted) setDownloadNotice({ tone: 'error', text: error instanceof Error ? error.message : '导出失败' });
    } finally {
      if (readyJobId && !downloadCalled) {
        void workbenchApiPost(runtimeCtx, '/api/recordings/cancel-preparation', { jobId: readyJobId }, { timeoutMs: 5000 });
      }
      if (exportRequestRef.current === request) { setExportBusy(false); exportRequestRef.current = null; }
    }
  };

  // Calendar grid computation
  const calendarDays = useMemo(() => {
    const [y, m] = calendarMonth.split('-').map(Number);
    if (!y || !m) return [];
    const firstWeekday = new Date(y, m - 1, 1).getDay();
    const totalDays = new Date(y, m, 0).getDate();
    const cells: Array<{ dateStr: string; dayNum: number } | null> = [];
    for (let i = 0; i < firstWeekday; i += 1) {
      cells.push(null);
    }
    for (let d = 1; d <= totalDays; d += 1) {
      cells.push({
        dateStr: `${y}-${String(m).padStart(2, '0')}-${String(d).padStart(2, '0')}`,
        dayNum: d,
      });
    }
    return cells;
  }, [calendarMonth]);

  const recordedSet = useMemo(() => new Set(recordedDays), [recordedDays]);

  const shiftMonth = (delta: number) => {
    const [y, m] = calendarMonth.split('-').map(Number);
    if (!y || !m) return;
    const d = new Date(y, m - 1 + delta, 1);
    setCalendarMonth(`${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`);
  };

  if (!cameras.length) {
    return (
      <div className="hg-dm-panel" data-testid="nvr-playback-view">
        <p className="hg-field-hint">尚未添加摄像机，无法浏览录像回放。请先添加 RTSP 摄像机。</p>
      </div>
    );
  }

  return (
    <div className="hg-nvr-playback-root" data-testid="nvr-playback-view">
      {/* Camera strip */}
      <div className="hg-nvr-camera-strip">
        <div className="hg-nvr-chip-row" role="list" aria-label="选择回放摄像机">
          {cameras.map((cam) => (
            <button
              key={cam.id}
              type="button"
              className={`hg-btn hg-btn-sm ${cam.id === selectedCameraId ? 'hg-btn-primary' : ''}`}
              onClick={() => setSelectedCameraId(cam.id)}
            >
              {cam.name}
            </button>
          ))}
        </div>
        <button
          type="button"
          className="hg-btn hg-btn-sm"
          onClick={() => setTimelineRefresh((revision) => revision + 1)}
          disabled={loadingTimeline}
        >
          <HyperGlassIcon name="refresh" size={14} className={loadingTimeline ? 'hg-spin' : ''} />
          <span>{loadingTimeline ? '加载中…' : '刷新时间轴'}</span>
        </button>
      </div>

      {downloadNotice ? (
        <div
          className={`hg-nvr-banner ${downloadNotice.tone === 'error' ? 'is-error' : downloadNotice.tone === 'ok' ? 'is-ok' : 'is-info'}`}
          role={downloadNotice.tone === 'error' ? 'alert' : 'status'}
        >
          <span>{downloadNotice.text}</span>
          {downloadNotice.fallbackUrl ? (
            <a
              className="hg-btn hg-btn-sm"
              href={downloadNotice.fallbackUrl}
              download={downloadNotice.filename || 'recording.mp4'}
            >
              直链下载 MP4
            </a>
          ) : null}
        </div>
      ) : null}

      <div className="hg-nvr-playback-grid">
        {/* Calendar Column */}
        <aside className="hg-dm-panel hg-nvr-calendar-panel">
          <div className="hg-nvr-calendar-head">
            <button type="button" className="hg-btn hg-btn-sm" onClick={() => shiftMonth(-1)} aria-label="上个月">
              ◀
            </button>
            <strong className="hg-tabular">{calendarMonth}</strong>
            <button type="button" className="hg-btn hg-btn-sm" onClick={() => shiftMonth(1)} aria-label="下个月">
              ▶
            </button>
          </div>
          <div className="hg-nvr-cal-weekdays" aria-hidden="true">
            {['日', '一', '二', '三', '四', '五', '六'].map((w) => (
              <span key={w}>{w}</span>
            ))}
          </div>
          <div className="hg-nvr-cal-grid">
            {calendarDays.map((cell, idx) =>
              cell ? (
                <button
                  key={cell.dateStr}
                  type="button"
                  className={`hg-nvr-cal-day hg-tabular ${cell.dateStr === selectedDate ? 'is-selected' : ''} ${recordedSet.has(cell.dateStr) ? 'has-recordings' : ''}`}
                  onClick={() => { dateTouchedRef.current = true; setSelectedDate(cell.dateStr); }}
                  aria-label={`${cell.dateStr}${recordedSet.has(cell.dateStr) ? '（有录像）' : ''}`}
                >
                  <span>{cell.dayNum}</span>
                  {recordedSet.has(cell.dateStr) ? <i className="hg-nvr-cal-dot" aria-hidden="true" /> : null}
                </button>
              ) : (
                <span key={`empty-${idx}`} />
              ),
            )}
          </div>
          <p className="hg-field-hint">圆点表示当天有录像。日期和时间按 NAS 时区显示；选择时间后开始回放，刷新不会打断当前播放。</p>
        </aside>

        {/* Player & Timeline Column */}
        <div className="hg-nvr-playback-main">
          <div ref={stageRef} className="hg-dm-panel hg-nvr-stage-card">
            <div className="hg-nvr-stage-header">
              <div className="hg-nvr-stage-title-group">
                <strong className="hg-tabular">{selectedDate} 录像回放</strong>
                {activeSegment ? (
                  <span className="hg-dm-status-pill hg-pill-neutral hg-tabular">
                    {clock(activeSegment.startTime)} – {clock(activeSegment.endTime)} ·{' '}
                    {audioLabel(activeSegment)}
                  </span>
                ) : null}
              </div>
              {executionMode === 'live' && playbackTarget ? (
                <span className="hg-field-hint">
                  {preparingPlayback || (playerStatus === 'connecting' ? '正在加载所选范围…' : playerStatus === 'playing' ? '播放中' : '')}
                </span>
              ) : null}
            </div>

            <div className="hg-nvr-stage-box">
              {executionMode === 'live' ? (
                playbackTarget ? (
                  <video
                    ref={videoRef}
                    className="hg-nvr-video"
                    controls
                    playsInline
                    data-testid="nvr-playback-video"
                  />
                ) : (
                  <div className="hg-nvr-demo-canvas">
                    <HyperGlassIcon name="calendar" size={36} />
                    <span>{loadingTimeline ? '正在查询录像清单…' : timeline?.segments.length ? '选择时间轴或录像，开始回放' : '当日暂无已封口录像'}</span>
                  </div>
                )
              ) : (
                <div className="hg-nvr-demo-canvas" data-testid="nvr-playback-demo-stage">
                  <HyperGlassIcon name="camera-video" size={40} />
                  <strong>
                    {activeSegment
                      ? `${selectedDate} ${clock(activeSegment.startTime)} 录像回放（沙箱）`
                      : timeline?.segments.length ? '选择录像开始回放（沙箱）' : '当日暂无录像'}
                  </strong>
                  {activeSegment ? (
                    <span>
                      {activeSegment.videoCodec.toUpperCase()} · {audioLabel(activeSegment)} ·{' '}
                      {formatStorageCapacity(activeSegment.fileSize)}
                    </span>
                  ) : null}
                </div>
              )}
            </div>

            {timelineError ? <div className="hg-nvr-banner is-error">{timelineError}</div> : null}

            {playerError ? (
              <div className="hg-nvr-banner is-error" role="alert">
                <span>{playerError}</span>
                {playbackTarget && !forceRawMp4 ? (
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    onClick={() => {
                      const entry = playbackSession?.job.entries?.find((item) => item.recordingId === activeSegmentId);
                      const wallMs = timeline ? Date.parse(timeline.from) + currentDaySec * 1000 : playbackTarget.timeMs;
                      const timeMs = entry
                        ? Math.max(Date.parse(entry.startTime), Math.min(wallMs, Date.parse(entry.endTime) - 1))
                        : playbackTarget.timeMs;
                      setPlaybackTarget({ cameraId: selectedCameraId, date: selectedDate, timeMs,
                        segment: activeSegment ?? undefined, recordingId: entry?.recordingId });
                      setForceRawMp4(true);
                    }}
                  >
                    改用无转码原片播放
                  </button>
                ) : null}
              </div>
            ) : null}

            {actionTip ? <div className="hg-nvr-banner is-info">{actionTip}</div> : null}
            {preparingPlayback ? <div className="hg-nvr-banner is-info" role="status"><HyperGlassIcon name="refresh" size={14} className="hg-spin" /> {preparingPlayback}</div> : null}
            {playerError && playbackTarget ? <button type="button" className="hg-btn hg-btn-sm" onClick={() => setPlaybackTarget({ ...playbackTarget })}>重试所选范围</button> : null}
            {rangeEnded && playbackSession?.job.actualRange && timeline ? (
              <button type="button" className="hg-btn hg-btn-sm" onClick={() => handleSeekDaySeconds((Date.parse(playbackSession.job.actualRange!.to) - Date.parse(timeline.from)) / 1000)}>继续下一范围</button>
            ) : null}

            <div className="hg-nvr-controls-group">
              <span className="hg-field-hint">单次回放范围</span>
              {([60, 120, 300] as const).map((seconds) => (
                <button key={seconds} type="button" className={`hg-btn hg-btn-sm ${playbackWindowSec === seconds ? 'hg-btn-primary' : ''}`}
                  onClick={() => {
                    if (seconds === playbackWindowSec) return;
                    setPlaybackWindowSec(seconds);
                    setForceRawMp4(false);
                    const point = playbackSession && videoRef.current
                      ? playbackSecondsToWallTime(playbackSession.job.entries ?? [], videoRef.current.currentTime) : null;
                    if (point) setPlaybackTarget({ cameraId: selectedCameraId, date: selectedDate, timeMs: point.timeMs,
                      segment: timeline?.segments.find((segment) => segment.id === point.recordingId) });
                  }}>
                  {seconds / 60} 分钟
                </button>
              ))}
              <span className="hg-field-hint">准备超出容量时可缩短范围。</span>
            </div>

            <NvrTimelineBar
              dateStr={selectedDate}
              timeline={timeline}
              currentDaySec={currentDaySec}
              activeSegmentId={activeSegmentId}
              onSeekSeconds={handleSeekDaySeconds}
            />

            <div className="hg-nvr-controls-bar">
              <div className="hg-nvr-controls-group">
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={executionMode === 'live' ? !playbackSession : !activeSegment}
                  onClick={() => setMuted((m) => !m)}
                >
                  <HyperGlassIcon name={muted ? 'volume-off' : 'volume-on'} size={15} />
                  <span>{muted ? '取消静音' : '静音'}</span>
                </button>
                {SPEED_OPTIONS.map((spd) => (
                  <button
                    key={spd}
                    type="button"
                    className={`hg-btn hg-btn-sm hg-tabular ${playbackRate === spd ? 'hg-btn-primary' : ''}`}
                    onClick={() => setPlaybackRate(spd)}
                  >
                    {spd}×
                  </button>
                ))}
              </div>
              <div className="hg-nvr-controls-group">
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={executionMode === 'live' ? !playbackSession : !activeSegment}
                  onClick={() => {
                    if (executionMode === 'demo') {
                      setActionTip('演示沙箱：已模拟保存当前回放画面截图');
                      return;
                    }
                    const res = captureVideoFramePng(videoRef.current, `nvr-vod-${selectedDate}`);
                    setActionTip(res.ok ? `已抓拍 ${res.filename}` : res.error || '抓拍失败');
                  }}
                >
                  <HyperGlassIcon name="snapshot" size={15} />
                  <span>抓拍</span>
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={executionMode === 'live' ? !playbackSession : !activeSegment}
                  onClick={() => {
                    const el = stageRef.current;
                    if (!el) return;
                    if (document.fullscreenElement) {
                      void document.exitFullscreen();
                    } else if (typeof el.requestFullscreen === 'function') {
                      void el.requestFullscreen().catch(() => {
                        setActionTip('当前宿主限制全屏请求，可横屏查看');
                      });
                    }
                  }}
                >
                  <HyperGlassIcon name="fullscreen" size={15} />
                  <span>全屏</span>
                </button>
              </div>
            </div>
          </div>

          <section className="hg-dm-panel">
            <h3 className="hg-dm-panel-title">按时间范围导出</h3>
            <p className="hg-field-hint">{selectedDate} · NAS 当地时间，单次最长 10 分钟。原片保持不变，导出范围会显示关键帧边界和录像空档；大量原片可直接从录像库复制。</p>
            <div className="hg-nvr-controls-group">
              <label>开始 <input className="hg-text-input hg-tabular" type="time" step="1" value={exportStart} disabled={exportBusy} onChange={(event) => setExportStart(event.target.value)} /></label>
              <label>结束 <input className="hg-text-input hg-tabular" type="time" step="1" value={exportEnd} disabled={exportBusy} onChange={(event) => setExportEnd(event.target.value)} /></label>
              <button type="button" className="hg-btn hg-btn-sm" disabled={!timeline || exportBusy} onClick={() => void exportRange()}>{exportBusy ? '正在准备导出…' : '准备并下载'}</button>
              {exportBusy ? <button type="button" className="hg-btn hg-btn-sm" onClick={() => { exportRequestRef.current?.abort(); setDownloadNotice({ tone: 'info', text: '已取消等待导出。' }); }}>取消</button> : null}
            </div>
          </section>

          {/* Segment List */}
          <section className="hg-dm-panel">
            <div className="hg-dm-panel-head">
              <h3 className="hg-dm-panel-title">当日原片（已载入 {timeline?.segments.length ?? 0} / {timeline?.totalRecordings ?? timeline?.segments.length ?? 0} 份）</h3>
            </div>
            {!timeline?.segments.length ? (
              <p className="hg-field-hint">当天没有已封口的录像文件。</p>
            ) : (
              <div className="hg-nvr-segment-list">
                {timeline.segments.map((seg) => {
                  const isBusy = preparingDownloadId === seg.id;
                  return (
                    <div
                      key={seg.id}
                      className={`hg-nvr-segment-row ${seg.id === activeSegmentId ? 'is-active' : ''}`}
                    >
                      <div className="hg-nvr-segment-meta hg-tabular">
                        <strong>
                          {clock(seg.startTime)} – {clock(seg.endTime)}
                        </strong>
                        <span className="hg-field-hint">
                          {seg.displayName ? `${seg.displayName} · ` : ''}时长 {formatDurationHms(seg.durationSec)} · {seg.videoCodec.toUpperCase()} ·{' '}
                          {audioLabel(seg)} · {formatStorageCapacity(seg.fileSize)}
                        </span>
                      </div>
                      <div className="hg-nvr-controls-group">
                        <button
                          type="button"
                          className={`hg-btn hg-btn-sm ${seg.id === activeSegmentId ? 'hg-btn-primary' : ''}`}
                          onClick={() => {
                            if (timeline) handleSeekDaySeconds(Math.max(0, (Date.parse(seg.startTime) - Date.parse(timeline.from)) / 1000), seg);
                          }}
                        >
                          播放
                        </button>
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          disabled={preparingDownloadId !== null}
                          onClick={() => handleClickSegmentDownload(seg)}
                          data-testid={`nvr-download-seg-${seg.id}`}
                        >
                          <HyperGlassIcon name="download-install" size={14} />
                          <span>{isBusy ? '准备中…' : '下载'}</span>
                        </button>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}

            {timeline?.hasMore ? (
              <button type="button" className="hg-btn hg-btn-sm" disabled={loadingMore || loadingTimeline} onClick={() => void loadMore()}>
                {loadingMore ? '加载中…' : '加载更多原片'}
              </button>
            ) : null}
            {preparingDownloadId ? <p className="hg-field-hint" role="status">正在准备下载文件；音频兼容处理完成后才会提交下载。</p> : null}

          </section>
        </div>
      </div>

      {/* G.711 Download Mode Choice Modal */}
      <HyperGlassModal
        isOpen={Boolean(downloadChoiceSeg)}
        modalId="nvr-download-choice-modal"
        title="选择录像下载格式"
        subtitle={downloadChoiceSeg?.audioKnown === false ? "原片音轨尚未解析。可以直接保存原片，也可准备 AAC 兼容版。" : "该录像采用 G.711 音轨，部分播放器不支持直接播放原音。"}
        onClose={() => setDownloadChoiceSeg(null)}
        footer={
          <div className="hg-nvr-modal-footer-right">
            <button type="button" className="hg-btn" onClick={() => setDownloadChoiceSeg(null)}>
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              onClick={() => {
                const seg = downloadChoiceSeg;
                setDownloadChoiceSeg(null);
                if (seg) {
                  void executeDownload(seg, downloadMode);
                }
              }}
              data-testid="nvr-confirm-download-btn"
            >
              开始下载
            </button>
          </div>
        }
      >
        <div className="hg-nvr-choice-list">
          <button
            type="button"
            className={`hg-nvr-choice-card ${downloadMode === 'compat_aac' ? 'is-selected' : ''}`}
            disabled={!capabilities.hasFfmpeg}
            onClick={() => setDownloadMode('compat_aac')}
          >
            <strong>兼容有声版（转 AAC）</strong>
            <span>
              {capabilities.hasFfmpeg
                ? '保留原画质，仅将音轨转为常用的 AAC 格式；准备完成后再下载。'
                : '当前宿主机未检测到 FFmpeg，暂无法转码 AAC。'}
            </span>
          </button>
          <button
            type="button"
            className={`hg-nvr-choice-card ${downloadMode === 'original' ? 'is-selected' : ''}`}
            onClick={() => setDownloadMode('original')}
          >
            <strong>原始录像 MP4（最快）</strong>
            <span>直接导出原始分段文件，无需等待音频转码；适合用 VLC/PotPlayer 播放或存档。</span>
          </button>
        </div>
      </HyperGlassModal>
    </div>
  );
};
