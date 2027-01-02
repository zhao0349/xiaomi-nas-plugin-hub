import { useEffect, useRef, useState } from 'react';
import { HyperGlassModal } from '../../../../frontend/src/components/HyperGlassModal';
import { AdaptivePicker } from '../../../../frontend/src/components/AdaptivePicker';
import { TimePicker } from '../../../../frontend/src/components/TimePicker';
import { HyperGlassIcon } from '../../../../frontend/src/components/HyperGlassIcon';
import { dispatchNvrPreparedDownload, dispatchNvrSnapshotDownload } from '../lib/nvrDownloadBridge';
import { useNotificationCenter } from '../../../../frontend/src/components/NotificationCenterProvider';
import { sanitizeNotificationLinkAction, type NotificationLinkAction } from '../../../../frontend/src/lib/notificationCenter';
import { prepareNvrRange } from '../lib/nvrPreparation';
import { attachNvrVideoPlayer, captureVideoFramePngBlob, type NvrVideoPlayerHandle } from '../lib/nvrPlayer';
import { NVR_NOTIFICATION_STAGES, formatClockTime, formatAudioCodecLabel, formatDurationHms, formatStorageCapacity,
  isG711AudioCodec, recordingLocalTimeToIso, resolveNvrMediaUrl,
  type NvrTimelineSegment, type NvrDownloadMode, type NvrPrepareDownloadResponse, type NvrPreparation,
  type NvrCameraItem, type NvrCapabilities } from '../lib/nvrState';
import { workbenchApiGet, workbenchApiPost, type WorkbenchRuntimeContext } from '../../../../frontend/src/lib/workbenchClient';
import { NvrFullscreenStage, useNvrFullscreen } from './NvrFullscreenStage';
import { NVR_PLAYBACK_RATES } from './NvrPlayerControls';
import { RecordingFilters, initialRecordingFilter, filterDate, pad } from './NvrRecordingFilters';
import { RecordingPages } from './NvrRecordingPages';
import { ForgetRecording } from './NvrForgetRecording';
import { BulkDeleteRecordings } from './NvrBulkDelete';
import type { MissingCleanup } from './NvrMissingCleanup';

interface RecordingsPage {
  segments: NvrTimelineSegment[]; total: number; page: number; totalPages: number;
  from: string; to: string; deviceTimeZone?: string | null;
}
function toSafeLinkAction(href: string | null | undefined, filename?: string): NotificationLinkAction | null {
  const trimmed = typeof href === 'string' ? href.trim() : '';
  if (!trimmed) return null;
  let relHref = trimmed;
  if (!trimmed.startsWith('/') && typeof window !== 'undefined') {
    try {
      const parsed = new URL(trimmed, window.location.href);
      if (parsed.origin !== window.location.origin) return null;
      relHref = `${parsed.pathname}${parsed.search}${parsed.hash}`;
    } catch {
      return null;
    }
  }
  // eslint-disable-next-line no-control-regex -- sanitize ASCII control characters in download filenames
  const cleanDownload = filename?.trim().replace(/[\\/\x00-\x1f\x7f<>"]+/g, '_').slice(0, 128);
  return sanitizeNotificationLinkAction(
    cleanDownload
      ? { label: '直链下载 MP4', href: relHref, download: cleanDownload }
      : { label: '直链下载 MP4', href: relHref },
  );
}
interface NvrRecordingsProps {
  missingCleanup?: MissingCleanup;
  cameras: NvrCameraItem[];
  capabilities: NvrCapabilities;
  runtimeCtx: WorkbenchRuntimeContext | null;
  ensureMediaSession: (force?: boolean) => Promise<boolean>;
  deviceTimeZone?: string | null;
}
const hasVisibleOverlap = (job: NvrPreparation) => job.overlaps?.some((range) =>
  Date.parse(range.endTime) - Date.parse(range.startTime) >= 1000);
const exportClock = (minute: number) => `${pad(Math.floor(minute / 60))}:${pad(minute % 60)}:00`;
function exportTimestamp(iso: string, zone: string | null | undefined, offset: string) {
  const instant = Date.parse(iso);
  if (zone) {
    try {
      return new Intl.DateTimeFormat('sv-SE', { timeZone: zone, dateStyle: 'short', timeStyle: 'medium', hourCycle: 'h23' }).format(instant);
    } catch { /* Use the listing's NAS-local offset for an unknown firmware zone. */ }
  }
  const local = instant - Date.parse('1970-01-01T00:00:00' + offset);
  return new Date(local).toISOString().slice(0, 19).replace('T', ' ');
}

export function NvrRecordingsView({ runtimeCtx, capabilities, cameras, ensureMediaSession, deviceTimeZone, missingCleanup }: NvrRecordingsProps) {
  const { publish, remove, toast } = useNotificationCenter();
  const [camera, setCamera] = useState('');
  const selectedCameraId = cameras.some(c => c.id === camera) ? camera : cameras[0]?.id ?? '';
  const [filter, setFilter] = useState(() => initialRecordingFilter(deviceTimeZone));
  const selectedDate = filterDate(filter);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);
  const [revision, refresh] = useState(0);
  const [result, setResult] = useState<{ key: string; data: RecordingsPage } | null>(null);
  const [listError, setListError] = useState('');
  const [selected, setSelected] = useState<NvrTimelineSegment | null>(null);
  const playingDate = useRef('');
  const [playError, setPlayError] = useState('');
  const video = useRef<HTMLVideoElement>(null);
  const playerHandleRef = useRef<NvrVideoPlayerHandle | null>(null);
  const fs = useNvrFullscreen();
  const [origPlaying, setOrigPlaying] = useState(false);
  const [origTime, setOrigTime] = useState(0);
  const [origDuration, setOrigDuration] = useState(0);
  const [origMuted, setOrigMuted] = useState(false);
  const [origRate, setOrigRate] = useState(1);
  const origRateRef = useRef(1);
  origRateRef.current = origRate;
  const snapshotRunRef = useRef(0);
  const [snapshotBusy, setSnapshotBusy] = useState(false);
  const playerPanel = useRef<HTMLElement>(null);
  const [downloadChoice, setDownloadChoice] = useState<NvrTimelineSegment | null>(null);
  const [downloadMode, setDownloadMode] = useState<NvrDownloadMode>('original');
  const [preparingDownload, setPreparingDownload] = useState<{ id: string; cameraId: string; label: string } | null>(null);
  const downloadAbortRef = useRef<AbortController | null>(null);
  const [exportStart, setExportStart] = useState(() => exportClock(Math.max(0, filter.hour * 60 + filter.minute - 5)));
  const [exportEnd, setExportEnd] = useState(() => exportClock(Math.max(1, filter.hour * 60 + filter.minute)));
  const [exportBusy, setExportBusy] = useState(false);
  const [exportValidationError, setExportValidationError] = useState('');
  const exportRequestRef = useRef<AbortController | null>(null);
  const exportNotifIdRef = useRef<string | null>(null);
  const hour = filter.useHour ? pad(filter.hour) : '';
  const minute = filter.useMinute ? pad(filter.minute) : '';
  const params = new URLSearchParams({ cameraId: selectedCameraId, date: selectedDate, page: String(page), pageSize: String(pageSize) });
  if (hour) params.set('hour', hour);
  if (minute) params.set('minute', minute);
  // Older native Hub entries forward seq but omit new query field names.
  params.set('seq', [page, pageSize, hour, minute].join(','));
  const query = params.toString();
  const listing = result?.key === query ? result.data : null;
  const clock = (iso: string) => formatClockTime(iso, listing?.deviceTimeZone || deviceTimeZone);
  useEffect(() => {
    const request = new AbortController();
    setListError('');
    const load = async () => {
      if (!runtimeCtx) throw new Error('录像服务不可用');
      const res = await workbenchApiGet<RecordingsPage>(runtimeCtx, '/api/recordings/list?' + query, { signal: request.signal });
      if (!res.ok || !res.data) throw new Error(res.error || '读取录像列表失败');
      const data = res.data;
      if (request.signal.aborted) return;
      const last = Math.max(1, data.totalPages);
      if (page > last) { setPage(last); return; }
      setResult({ key: query, data });
    };
    if (selectedCameraId) void load().catch(e => {
      if (!request.signal.aborted) { setResult(null); setListError(e instanceof Error ? e.message : '读取录像列表失败'); }
    });
    return () => request.abort();
  }, [query, revision, selectedCameraId, selectedDate, pageSize, page, hour, minute, runtimeCtx,
    missingCleanup?.job?.id, missingCleanup?.job?.status]);

  useEffect(() => () => {
    snapshotRunRef.current += 1;
    exportRequestRef.current?.abort();
    downloadAbortRef.current?.abort();
  }, []);
  useEffect(() => {
    snapshotRunRef.current += 1;
    setSelected(null);
    setPlayError('');
    setPage(1);
    setDownloadChoice(null);
    setExportValidationError('');
    const request = exportRequestRef.current;
    request?.abort();
    if (request) {
      if (exportNotifIdRef.current) {
        void remove(exportNotifIdRef.current);
        exportNotifIdRef.current = null;
      }
      toast('已切换摄像机，原摄像机的导出已取消。');
    }
  }, [selectedCameraId, remove, toast]);
  useEffect(() => {
    snapshotRunRef.current += 1;
    setOrigPlaying(false);
    setOrigTime(0);
    origRateRef.current = 1;
    setOrigRate(1);
    setOrigMuted(video.current?.muted ?? false);
    setOrigDuration(selected?.durationSec && Number.isFinite(selected.durationSec) ? selected.durationSec : 0);
    if (video.current) {
      video.current.playbackRate = 1;
    }
    if (!selected || !video.current || !runtimeCtx) {
      playerHandleRef.current = null;
      return;
    }
    const url = resolveNvrMediaUrl(runtimeCtx, selected.playUrl, capabilities.mediaBasePath);
    let active = true;
    let handle: NvrVideoPlayerHandle | undefined;
    const target = video.current;
    void (async () => {
      if (!url || !await ensureMediaSession()) throw new Error('无法访问录像原片，请刷新后重试');
      if (!active) return;
      handle = attachNvrVideoPlayer({ video: target, kind: 'mp4', sourceUrl: url, isLive: false, muted: target.muted,
        playbackRate: origRateRef.current,
        ensureSession: ensureMediaSession, onMediaError: reason => { if (active) setPlayError(reason); } });
      playerHandleRef.current = handle;
    })().catch(e => { if (active) setPlayError(e instanceof Error ? e.message : '播放失败'); });
    return () => {
      active = false;
      if (playerHandleRef.current === handle) playerHandleRef.current = null;
      handle?.destroy();
    };
  }, [selected, runtimeCtx, ensureMediaSession, capabilities.mediaBasePath]);

  useEffect(() => {
    if (!selected && fs.fullscreen) {
      void fs.exitFullscreen();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Effect only depends on fs.fullscreen and fs.exitFullscreen, not the wrapper object.
  }, [selected, fs.fullscreen, fs.exitFullscreen]);

  const syncOriginalFromVideo = (target: HTMLVideoElement | null) => {
    if (!target) return;
    setOrigPlaying(!target.paused && !target.ended);
    if (Number.isFinite(target.currentTime)) setOrigTime(target.currentTime);
    if (Number.isFinite(target.duration) && target.duration > 0) setOrigDuration(target.duration);
    setOrigMuted(target.muted);
    if (Number.isFinite(target.playbackRate) && target.playbackRate > 0) setOrigRate(target.playbackRate);
  };

  const toggleOriginalPlay = () => {
    const target = video.current;
    if (!target || !selected) return;
    if (target.paused || target.ended) {
      if (target.ended) {
        try {
          target.currentTime = 0;
        } catch {
          // Ignore seek errors on unready media elements.
        }
        playerHandleRef.current?.seekTo(0);
        setOrigTime(0);
      }
      void target.play().catch(() => setOrigPlaying(false));
    } else {
      target.pause();
    }
  };

  const seekOriginal = (sec: number) => {
    const target = video.current;
    const maxDur = target && Number.isFinite(target.duration) && target.duration > 0
      ? target.duration
      : origDuration;
    const clamped = maxDur > 0 ? Math.max(0, Math.min(maxDur, sec)) : Math.max(0, sec);
    if (target) {
      try {
        target.currentTime = clamped;
      } catch {
        // Ignore seek errors on unready media elements.
      }
    }
    playerHandleRef.current?.seekTo(clamped);
    setOrigTime(clamped);
  };

  const toggleOriginalMute = () => {
    const target = video.current;
    const nextMuted = !(target ? target.muted : origMuted);
    if (target) target.muted = nextMuted;
    playerHandleRef.current?.setMuted(nextMuted);
    setOrigMuted(nextMuted);
  };

  const setOriginalRate = (nextRate: number) => {
    origRateRef.current = nextRate;
    if (video.current) video.current.playbackRate = nextRate;
    playerHandleRef.current?.setPlaybackRate(nextRate);
    setOrigRate(nextRate);
  };

  const handleSnapshot = async () => {
    if (snapshotBusy || !selected) return;
    const runId = snapshotRunRef.current + 1;
    snapshotRunRef.current = runId;
    setSnapshotBusy(true);
    try {
      const target = video.current;
      const result = await captureVideoFramePngBlob(
        target && target.readyState >= 2 ? target : null,
        `nvr-raw-${playingDate.current || selectedDate}`,
      );
      if (snapshotRunRef.current !== runId) return;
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
      if (snapshotRunRef.current !== runId) return;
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
  };

  const executeDownload = async (seg: NvrTimelineSegment, mode: NvrDownloadMode) => {
    if (!runtimeCtx || preparingDownload !== null) return;
    const label = `${clock(seg.startTime)} – ${clock(seg.endTime)}`;
    const notifId = `nvr:download:${seg.id.replace(/[^A-Za-z0-9:._-]/g, '_')}`.slice(0, 96);
    const title = `下载录像 (${label})`;
    const controller = new AbortController();
    downloadAbortRef.current?.abort();
    downloadAbortRef.current = controller;
    setPreparingDownload({ id: seg.id, cameraId: seg.cameraId, label });
    toast(`开始准备录像下载：${label}`);
    void publish({
      id: notifId,
      ownerPluginId: 'nvr',
      ownerLabel: '摄像头录像',
      title,
      status: 'running',
      stage: NVR_NOTIFICATION_STAGES.preparing,
      progressMode: 'indeterminate',
      detail: `正在准备录像（${label}）的下载文件…`,
      leaseMs: 180_000,
    });
    try {
      const prep = await workbenchApiPost<NvrPrepareDownloadResponse>(
        runtimeCtx,
        '/api/recordings/prepare-download',
        { recordingId: seg.id, mode },
        { signal: controller.signal, timeoutMs: mode === 'compat_aac' ? 1_840_000 : 120_000 },
      );
      if (controller.signal.aborted) {
        void remove(notifId);
        return;
      }
      if (!prep.ok || !prep.data) throw new Error(prep.error || '准备录像下载文件失败');
      if (!await ensureMediaSession(false)) throw new Error('媒体授权已失效，无法启动下载');
      if (controller.signal.aborted) {
        void remove(notifId);
        return;
      }
      const dispatched = await dispatchNvrPreparedDownload({ prepared: prep.data, ctx: runtimeCtx, capabilities });
      if (controller.signal.aborted) {
        void remove(notifId);
        return;
      }
      const msg = dispatched.message || dispatched.error || (dispatched.ok ? '已发起下载' : '下载失败');
      toast(msg);
      void publish({
        id: notifId,
        ownerPluginId: 'nvr',
        ownerLabel: '摄像头录像',
        title,
        status: dispatched.ok ? 'succeeded' : 'failed',
        stage: dispatched.ok ? NVR_NOTIFICATION_STAGES.completed : NVR_NOTIFICATION_STAGES.downloadFailed,
        progressMode: 'determinate',
        percent: dispatched.ok ? 100 : null,
        detail: msg,
        error: dispatched.ok ? null : (dispatched.error || msg),
        linkAction: toSafeLinkAction(dispatched.fallbackBrowserUrl, prep.data.filename),
      });
    } catch (error) {
      if (controller.signal.aborted) {
        void remove(notifId);
      } else {
        const errText = error instanceof Error ? error.message : '准备下载失败';
        toast(errText);
        void publish({
          id: notifId,
          ownerPluginId: 'nvr',
          ownerLabel: '摄像头录像',
          title,
          status: 'failed',
          stage: NVR_NOTIFICATION_STAGES.downloadFailed,
          progressMode: 'indeterminate',
          detail: errText,
          error: errText,
        });
      }
    } finally {
      if (downloadAbortRef.current === controller) {
        downloadAbortRef.current = null;
        setPreparingDownload(null);
      }
    }
  };

  const handleClickSegmentDownload = (seg: NvrTimelineSegment) => {
    if (seg.audioKnown === false || isG711AudioCodec(seg.audioCodec)) {
      setDownloadMode('original');
      setDownloadChoice(seg);
    } else void executeDownload(seg, 'original');
  };

  const exportRange = async () => {
    if (!listing || exportBusy) return;
    setExportValidationError('');
    const offset = listing.from.match(/(Z|[+-]\d{2}:\d{2})$/)?.[1] ?? 'Z';
    const zone = listing.deviceTimeZone || deviceTimeZone;
    const fromMs = Date.parse(recordingLocalTimeToIso(selectedDate, exportStart, zone, offset) || '');
    const toMs = Date.parse(recordingLocalTimeToIso(selectedDate, exportEnd, zone, offset) || '');
    if (!Number.isFinite(fromMs) || !Number.isFinite(toMs) || toMs <= fromMs ||
        fromMs < Date.parse(listing.from) || toMs > Date.parse(listing.to)) {
      setExportValidationError('请选择当天唯一有效的起止时间，结束须晚于开始。夏令时回拨的重复时段请按原片导出。'); return;
    }
    if (toMs - fromMs > 600_000) {
      setExportValidationError('单次范围导出最长 10 分钟，请缩小起止范围。大量原片可直接从录像库复制。'); return;
    }
    if (!runtimeCtx) return;
    const request = new AbortController();
    exportRequestRef.current?.abort();
    exportRequestRef.current = request;
    const rangeLabel = `${selectedDate} ${exportStart}–${exportEnd}`;
    const exportNotifId = `nvr:export:${Date.now().toString(36)}`;
    exportNotifIdRef.current = exportNotifId;
    setExportBusy(true);
    toast(`开始准备导出：${rangeLabel}`);
    void publish({
      id: exportNotifId,
      ownerPluginId: 'nvr',
      ownerLabel: '摄像头录像',
      title: `导出录像 (${rangeLabel})`,
      status: 'running',
      stage: NVR_NOTIFICATION_STAGES.exporting,
      progressMode: 'indeterminate',
      detail: `正在准备 ${rangeLabel} 的导出文件…`,
      leaseMs: 180_000,
    });
    let readyJobId: string | null = null;
    let downloadCalled = false;
    try {
      const result = await prepareNvrRange(runtimeCtx, 'export', { cameraId: selectedCameraId,
        from: new Date(fromMs).toISOString(), to: new Date(toMs).toISOString() }, request.signal);
      readyJobId = result.jobId;
      if (request.signal.aborted) {
        void remove(exportNotifId);
        return;
      }
      if (!result.download) throw new Error('导出文件未就绪');
      let rangeSummary = '';
      if (result.actualRange) {
        const start = exportTimestamp(result.actualRange.from, zone, offset);
        const end = exportTimestamp(result.actualRange.to, zone, offset);
        rangeSummary = `实际导出 ${start} – ${end}${result.gaps?.length ? '，包含录像空档，文件不填充空白画面' : ''}${hasVisibleOverlap(result) ? '，原片时间戳有重叠，重叠画面已保留' : ''}`;
      }
      if (!await ensureMediaSession(false)) throw new Error('媒体授权已失效，请重试下载');
      if (!request.signal.aborted) {
        downloadCalled = true;
        const dispatched = await dispatchNvrPreparedDownload({ prepared: result.download, ctx: runtimeCtx, capabilities });
        if (request.signal.aborted) {
          void remove(exportNotifId);
          return;
        }
        const dispatchMsg = dispatched.message || dispatched.error || (dispatched.ok ? '已发起导出下载' : '导出下载失败');
        const detail = rangeSummary ? `${dispatchMsg}（${rangeSummary}）` : dispatchMsg;
        toast(detail);
        void publish({
          id: exportNotifId,
          ownerPluginId: 'nvr',
          ownerLabel: '摄像头录像',
          title: `导出录像 (${rangeLabel})`,
          status: dispatched.ok ? 'succeeded' : 'failed',
          stage: dispatched.ok ? NVR_NOTIFICATION_STAGES.completed : NVR_NOTIFICATION_STAGES.exportFailed,
          progressMode: 'determinate',
          percent: dispatched.ok ? 100 : null,
          detail,
          error: dispatched.ok ? null : (dispatched.error || dispatchMsg),
          linkAction: toSafeLinkAction(dispatched.fallbackBrowserUrl, result.download.filename),
        });
      } else {
        void remove(exportNotifId);
      }
    } catch (error) {
      if (request.signal.aborted) {
        void remove(exportNotifId);
      } else {
        const errText = error instanceof Error ? error.message : '导出失败';
        toast(errText);
        void publish({
          id: exportNotifId,
          ownerPluginId: 'nvr',
          ownerLabel: '摄像头录像',
          title: `导出录像 (${rangeLabel})`,
          status: 'failed',
          stage: NVR_NOTIFICATION_STAGES.exportFailed,
          progressMode: 'indeterminate',
          detail: errText,
          error: errText,
        });
      }
    } finally {
      if (readyJobId && !downloadCalled) {
        void workbenchApiPost(runtimeCtx, '/api/recordings/cancel-preparation', { jobId: readyJobId }, { timeoutMs: 5000 });
      }
      if (exportRequestRef.current === request) {
        setExportBusy(false);
        exportRequestRef.current = null;
        if (exportNotifIdRef.current === exportNotifId) {
          exportNotifIdRef.current = null;
        }
      }
    }
  };

  return (
    <div className="nvr-recordings-root" data-testid="nvr-recordings-view">
    <section ref={playerPanel} tabIndex={-1} aria-label="原片回放" className="hg-dm-panel hg-nvr-stage-card">
      <div className="hg-nvr-stage-header"><h2 className="hg-dm-panel-title">原片回放</h2>
        {cameras.length > 1 ? (
          <AdaptivePicker label="摄像机" sheetTitle="选择摄像机" variant="dual-line"
            options={cameras.map(c => ({ value: c.id, label: c.name }))} value={selectedCameraId}
            onChange={id => { setCamera(id); setSelected(null); setPlayError(''); setPage(1); }} />
        ) : <span className="hg-field-hint">{cameras[0]?.name ?? '暂无摄像机'}</span>}</div>
      {selected ? (
        <NvrFullscreenStage
          controls={fs}
          paused={!origPlaying}
          showInlinePlay
          className="nvr-original-stage"
          role="button"
          tabIndex={0}
          aria-label={origPlaying ? '暂停原片' : '播放原片'}
          aria-pressed={origPlaying}
          data-testid="nvr-original-stage"
          onClick={toggleOriginalPlay}
          onKeyDown={(e) => {
            if (e.key === ' ' || e.key === 'Enter') {
              e.preventDefault();
              toggleOriginalPlay();
            } else if (e.key === 'ArrowLeft') {
              e.preventDefault();
              seekOriginal(origTime - 5);
            } else if (e.key === 'ArrowRight') {
              e.preventDefault();
              seekOriginal(origTime + 5);
            }
          }}
          bar={{
            playing: origPlaying,
            canPlay: Boolean(selected),
            onTogglePlay: toggleOriginalPlay,
            playTestId: 'nvr-original-play-toggle-btn',
            scrubber: {
              currentTime: origTime,
              duration: origDuration,
              onSeek: seekOriginal,
            },
            snapshot: {
              busy: snapshotBusy,
              disabled: snapshotBusy || Boolean(playError),
              onClick: () => void handleSnapshot(),
              testId: 'nvr-original-snapshot-btn',
            },
            speed: {
              rate: origRate,
              rates: NVR_PLAYBACK_RATES,
              testIdPrefix: 'nvr-original-rate',
              onSelectRate: setOriginalRate,
            },
            mute: {
              muted: origMuted,
              onToggleMute: toggleOriginalMute,
              testId: 'nvr-original-mute-btn',
            },
            fullscreen: {
              active: fs.fullscreen,
              onToggle: () => void (fs.fullscreen ? fs.exitFullscreen() : fs.toggleFullscreen()),
              testId: 'nvr-original-fullscreen-btn',
            },
          }}
        >
          <video
            ref={video}
            controls={false}
            playsInline
            preload="metadata"
            aria-label="录像原片"
            onPlay={(e) => syncOriginalFromVideo(e.currentTarget)}
            onPlaying={(e) => {
              setPlayError('');
              syncOriginalFromVideo(e.currentTarget);
            }}
            onPause={(e) => syncOriginalFromVideo(e.currentTarget)}
            onEnded={(e) => {
              setOrigPlaying(false);
              syncOriginalFromVideo(e.currentTarget);
            }}
            onTimeUpdate={(e) => {
              if (Number.isFinite(e.currentTarget.currentTime)) {
                setOrigTime(e.currentTarget.currentTime);
              }
            }}
            onLoadedMetadata={(e) => syncOriginalFromVideo(e.currentTarget)}
            onDurationChange={(e) => {
              if (Number.isFinite(e.currentTarget.duration) && e.currentTarget.duration > 0) {
                setOrigDuration(e.currentTarget.duration);
              }
            }}
            onVolumeChange={(e) => setOrigMuted(e.currentTarget.muted)}
            onRateChange={(e) => {
              if (Number.isFinite(e.currentTarget.playbackRate) && e.currentTarget.playbackRate > 0) {
                setOrigRate(e.currentTarget.playbackRate);
              }
            }}
          />
        </NvrFullscreenStage>
      ) : (
        <div className="nvr-original-stage is-empty">
          <span>选择下方录像即可播放</span>
        </div>
      )}
      {selected && (
        <div className="nvr-original-meta-row">
          <p className="hg-field-hint">{selected.displayName ?? (clock(selected.startTime) + ' – ' + clock(selected.endTime))}</p>
          <button type="button" className="hg-btn hg-btn-sm" disabled={preparingDownload !== null}
            data-testid="nvr-original-download-btn" onClick={() => handleClickSegmentDownload(selected)}>
            <HyperGlassIcon name="download-install" size={14} />
            {preparingDownload?.id === selected.id ? '准备中…' : '下载当前原片'}
          </button>
        </div>
      )}
      {playError && <p className="hg-nvr-banner is-error" role="alert">{playError}</p>}
      {selected && (selected.audioKnown === false || isG711AudioCodec(selected.audioCodec)) &&
        <p className="hg-field-hint">{selected.audioKnown === false ? '原片音轨尚未识别。' : '部分浏览器无法播放原片的 G.711 音轨。'}如需兼容音频，可点击上方「下载当前原片」或在下方列表中选择 AAC 兼容版。</p>}
    </section>
    <section className="hg-dm-panel nvr-export-panel">
      <h2 className="hg-dm-panel-title">按时间范围导出</h2>
      <p className="hg-field-hint">NAS 当地时间，单次最长 10 分钟。日期与下方录像列表同步。原片保持不变，导出范围会显示关键帧边界和录像空档；大量原片可直接从录像库复制。</p>
      <div className="nvr-export-controls">
        <div role="group" aria-label="导出日期"><RecordingFilters dateOnly value={filter}
          onChange={next => { setPage(1); setFilter(next); }} /></div>
        <div className="nvr-export-times">
          <TimePicker label="开始" testId="nvr-export-start" value={exportStart} onChange={setExportStart} showSeconds disabled={exportBusy} />
          <TimePicker label="结束" testId="nvr-export-end" value={exportEnd} onChange={setExportEnd} showSeconds disabled={exportBusy} />
        </div>
        <div className="nvr-export-actions">
          <button type="button" className="hg-btn hg-btn-sm" disabled={!listing || !exportStart || !exportEnd || exportBusy} onClick={() => void exportRange()}>{exportBusy ? '正在准备导出…' : '准备并下载'}</button>
          {exportBusy ? <button type="button" className="hg-btn hg-btn-sm" onClick={() => {
            exportRequestRef.current?.abort();
            if (exportNotifIdRef.current) {
              void remove(exportNotifIdRef.current);
              exportNotifIdRef.current = null;
            }
            toast('已取消等待导出。');
          }}>取消</button> : null}
        </div>
      </div>
      {exportValidationError ? <div className="hg-nvr-banner is-error" role="alert">{exportValidationError}</div> : null}
    </section>
    <section className="hg-dm-panel">
      <div className="hg-nvr-stage-header"><h2 className="hg-dm-panel-title">当日原始录像</h2>
        <BulkDeleteRecordings key={selectedCameraId} cameraId={selectedCameraId} cameraName={cameras.find(c => c.id === selectedCameraId)?.name || selectedCameraId}
          filter={filter} missingCleanup={missingCleanup}
          ctx={runtimeCtx}
          onDeleted={(range, count) => {
            const date = filterDate(range);
            if (selected && playingDate.current === date) {
              const time = clock(selected.startTime);
              if ((!range.useHour || time.slice(0, 2) === pad(range.hour))
                && (!range.useMinute || time.slice(3, 5) === pad(range.minute))) {
                setSelected(null); setPlayError('');
              }
            }
            setResult(null); refresh(n => n + 1); toast(`已删除 ${count} 条录像记录。`);
          }} /></div>
      <RecordingFilters value={filter} onChange={next => { setPage(1); setFilter(next); }} />
      {listError ? <p role="alert" className="hg-nvr-banner is-error">{listError}
        <button type="button" className="hg-btn hg-btn-sm" onClick={() => refresh(n => n + 1)}>重试</button></p>
        : !listing ? <p className="hg-field-hint">{selectedCameraId ? '正在读取录像…' : '暂无摄像机'}</p>
        : !listing.segments.length ? <div className="nvr-recordings-empty" role="status">
          <HyperGlassIcon name="camera-video" size={52} />
          <p>所选时段没有录像</p>
        </div> : null}
      <div className="hg-nvr-segment-list">{listing?.segments.map(seg =>
        <div key={seg.id} className={'hg-nvr-segment-row' + (selected?.id === seg.id ? ' is-active' : '')}>
          <div className="hg-nvr-segment-meta hg-tabular-nums"><strong>{clock(seg.startTime)} – {clock(seg.endTime)}</strong>
            <span className="hg-field-hint">{seg.displayName} · {formatDurationHms(seg.durationSec)} · {seg.videoCodec.toUpperCase()}
              {' · '}{seg.audioKnown === false ? '音轨待确认' : formatAudioCodecLabel(seg.audioCodec)} · {formatStorageCapacity(seg.fileSize)}</span></div>
          <div className="hg-nvr-controls-group">
            <button type="button" className="hg-btn hg-btn-sm" onClick={() => {
              playingDate.current = selectedDate; setPlayError(''); setSelected({ ...seg });
              playerPanel.current?.focus({ preventScroll: true });
              playerPanel.current?.scrollIntoView({ block: 'start' });
            }}>播放</button>
            <button type="button" className="hg-btn hg-btn-sm" disabled={preparingDownload !== null}
              data-testid={`nvr-download-seg-${seg.id}`} onClick={() => handleClickSegmentDownload(seg)}>
              <HyperGlassIcon name="download-install" size={14} />{preparingDownload?.id === seg.id ? '准备中…' : '下载'}</button>
            <ForgetRecording segment={seg} ctx={runtimeCtx} onDeleted={() => {
              if (selected?.id === seg.id) { setSelected(null); setPlayError(''); }
              if (downloadChoice?.id === seg.id) setDownloadChoice(null);
              setResult(null); refresh(n => n + 1);
            }} />
          </div>
        </div>)}</div>
      {listing && <RecordingPages page={page} pageSize={pageSize} totalPages={listing.totalPages} total={listing.total}
        onPage={setPage} onSize={size => { setPageSize(size); setPage(1); }} />}
    </section>
      <HyperGlassModal
        isOpen={Boolean(downloadChoice)}
        modalId="nvr-download-choice-modal"
        title="选择录像下载格式"
        subtitle={downloadChoice?.audioKnown === false ? "原片音轨尚未解析。可以直接保存原片，也可准备 AAC 兼容版。" : "该录像采用 G.711 音轨，部分播放器不支持直接播放原音。"}
        onClose={() => setDownloadChoice(null)}
        footer={
          <div className="hg-nvr-modal-footer-right">
            <button type="button" className="hg-btn" onClick={() => setDownloadChoice(null)}>
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              onClick={() => {
                const choice = downloadChoice;
                setDownloadChoice(null);
                if (choice) {
                  void executeDownload(choice, downloadMode);
                }
              }}
              data-testid="nvr-confirm-download-btn"
            >
              开始下载
            </button>
          </div>
        }
      >
        <div className="hg-nvr-choice-list" role="group" aria-label="选择录像下载格式">
          <button
            type="button"
            className={`hg-nvr-choice-card ${downloadMode === 'compat_aac' ? 'is-selected' : ''}`}
            aria-pressed={downloadMode === 'compat_aac'}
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
            aria-pressed={downloadMode === 'original'}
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
