import { useEffect, useRef, useState } from 'react';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import { AdaptivePicker } from '../../components/AdaptivePicker';
import { TimePicker } from '../../components/TimePicker';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';
import { dispatchNvrPreparedDownload } from '../../lib/nvrDownloadBridge';
import { prepareNvrRange } from '../../lib/nvrPreparation';
import { attachNvrVideoPlayer } from '../../lib/nvrPlayer';
import { createDemoTimeline, formatClockTime, formatAudioCodecLabel, formatDurationHms, formatStorageCapacity,
  isG711AudioCodec, recordingLocalTimeToIso, resolveNvrMediaUrl,
  type NvrTimelineSegment, type NvrDownloadMode, type NvrPrepareDownloadResponse, type NvrPreparation,
  type NvrCameraItem, type NvrCapabilities } from '../../lib/nvrState';
import { workbenchApiGet, workbenchApiPost, type WorkbenchRuntimeContext } from '../../lib/workbenchClient';
import type { WorkbenchExecutionMode } from '../../lib/pluginWorkbenches';
import { RecordingFilters, initialRecordingFilter, filterDate, pad } from './NvrRecordingFilters';
import { RecordingPages } from './NvrRecordingPages';
import { ForgetRecording } from './NvrForgetRecording';
import { BulkDeleteRecordings } from './NvrBulkDelete';
import { NvrFullscreenStage, useNvrFullscreen } from './NvrFullscreenStage';
import type { MissingCleanup } from './NvrMissingCleanup';

interface RecordingsPage {
  segments: NvrTimelineSegment[]; total: number; page: number; totalPages: number;
  from: string; to: string; deviceTimeZone?: string | null;
}
interface DownloadNotice {
  tone: 'info' | 'error'; text: string; fallbackUrl?: string | null; filename?: string;
}
function DownloadFeedback({ notice }: { notice: DownloadNotice }) {
  return <div className={`hg-nvr-banner is-${notice.tone}`} role={notice.tone === 'error' ? 'alert' : 'status'}>
    <span>{notice.text}</span>
    {notice.fallbackUrl && <a className="hg-btn hg-btn-sm" href={notice.fallbackUrl} download={notice.filename || 'recording.mp4'}>直链下载 MP4</a>}
  </div>;
}
interface NvrRecordingsProps {
  missingCleanup?: MissingCleanup;
  executionMode: WorkbenchExecutionMode;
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

export function NvrRecordingsView({ executionMode, runtimeCtx, capabilities, cameras, ensureMediaSession, deviceTimeZone, missingCleanup }: NvrRecordingsProps) {
  const [camera, setCamera] = useState('');
  const selectedCameraId = cameras.some(c => c.id === camera) ? camera : cameras[0]?.id ?? '';
  const [filter, setFilter] = useState(() => initialRecordingFilter(deviceTimeZone));
  const selectedDate = filterDate(filter);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);
  const [revision, refresh] = useState(0);
  const [result, setResult] = useState<{ key: string; data: RecordingsPage } | null>(null);
  const [listError, setListError] = useState('');
  const [hiddenDemo, setHiddenDemo] = useState<string[]>([]);
  const [selected, setSelected] = useState<NvrTimelineSegment | null>(null);
  const playingDate = useRef('');
  const [playError, setPlayError] = useState('');
  const [actionTip, setActionTip] = useState<string | null>(null);
  const video = useRef<HTMLVideoElement>(null);
  const fs = useNvrFullscreen();
  const [originalPaused, setOriginalPaused] = useState(true);
  const playerPanel = useRef<HTMLElement>(null);
  const [downloadChoiceSeg, setDownloadChoiceSeg] = useState<NvrTimelineSegment | null>(null);
  const [downloadMode, setDownloadMode] = useState<NvrDownloadMode>('original');
  const [preparingDownloadId, setPreparingDownloadId] = useState<string | null>(null);
  const [exportStart, setExportStart] = useState(() => exportClock(Math.max(0, filter.hour * 60 + filter.minute - 5)));
  const [exportEnd, setExportEnd] = useState(() => exportClock(Math.max(1, filter.hour * 60 + filter.minute)));
  const [exportBusy, setExportBusy] = useState(false);
  const exportRequestRef = useRef<AbortController | null>(null);
  const [downloadNotice, setDownloadNotice] = useState<DownloadNotice | null>(null);
  const [segmentNotice, setSegmentNotice] = useState<{ id: string; notice: DownloadNotice } | null>(null);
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
      let data: RecordingsPage;
      if (executionMode === 'demo') {
        const day = createDemoTimeline(selectedCameraId, selectedDate);
        const segments = day.segments.filter(seg => {
          const time = formatClockTime(seg.startTime, day.deviceTimeZone);
          return !hiddenDemo.includes(selectedDate + '/' + seg.id) && (!hour || time.slice(0, 2) === hour)
            && (!minute || time.slice(3, 5) === minute);
        });
        data = { ...day, deviceTimeZone: Intl.DateTimeFormat().resolvedOptions().timeZone,
          total: segments.length, totalPages: Math.ceil(segments.length / pageSize), page,
          segments: segments.slice((page - 1) * pageSize, page * pageSize) };
      } else {
        if (!runtimeCtx) throw new Error('录像服务不可用');
        const res = await workbenchApiGet<RecordingsPage>(runtimeCtx, '/api/recordings/list?' + query, { signal: request.signal });
        if (!res.ok || !res.data) throw new Error(res.error || '读取录像列表失败');
        data = res.data;
      }
      if (request.signal.aborted) return;
      const last = Math.max(1, data.totalPages);
      if (page > last) { setPage(last); return; }
      setResult({ key: query, data });
    };
    if (selectedCameraId) void load().catch(e => {
      if (!request.signal.aborted) { setResult(null); setListError(e instanceof Error ? e.message : '读取录像列表失败'); }
    });
    return () => request.abort();
  }, [query, revision, selectedCameraId, selectedDate, pageSize, page, hour, minute, hiddenDemo, runtimeCtx, executionMode,
    missingCleanup?.job?.id, missingCleanup?.job?.status]);

  useEffect(() => () => exportRequestRef.current?.abort(), []);
  useEffect(() => {
    setActionTip(null);
    const request = exportRequestRef.current;
    request?.abort();
    setDownloadNotice(request ? { tone: 'info', text: '已切换摄像机，原摄像机的导出已取消。' } : null);
  }, [selectedCameraId]);
  useEffect(() => {
    setOriginalPaused(true);
    if (!selected || !video.current || !runtimeCtx || executionMode === 'demo') return;
    const url = resolveNvrMediaUrl(runtimeCtx, selected.playUrl, capabilities.mediaBasePath);
    let active = true;
    let handle: ReturnType<typeof attachNvrVideoPlayer> | undefined;
    const target = video.current;
    void (async () => {
      if (!url || !await ensureMediaSession()) throw new Error('无法访问录像原片，请刷新后重试');
      if (!active) return;
      handle = attachNvrVideoPlayer({ video: target, kind: 'mp4', sourceUrl: url, isLive: false, muted: target.muted,
        ensureSession: ensureMediaSession, onMediaError: reason => { if (active) setPlayError(reason); } });
    })().catch(e => { if (active) setPlayError(e instanceof Error ? e.message : '播放失败'); });
    return () => { active = false; handle?.destroy(); };
  }, [selected, runtimeCtx, ensureMediaSession, executionMode, capabilities.mediaBasePath]);

  function toggleOriginalPlayback() {
    const player = video.current;
    if (!player) return;
    if (!player.paused) player.pause();
    else void player.play().catch((error: Error) => {
      if (error.name !== 'AbortError') setPlayError(error.message || '无法播放录像原片');
    });
  }

  const dispatchDownload = async (prepared: NvrPrepareDownloadResponse, ctx: WorkbenchRuntimeContext): Promise<DownloadNotice> => {
    const dispatched = await dispatchNvrPreparedDownload({ prepared, ctx, capabilities });
    return { tone: dispatched.ok ? 'info' : 'error',
      text: dispatched.ok ? dispatched.message : dispatched.error || dispatched.message,
      fallbackUrl: dispatched.fallbackBrowserUrl, filename: prepared.filename };
  };

  const executeDownload = async (seg: NvrTimelineSegment, mode: NvrDownloadMode) => {
    setSegmentNotice(null);
    if (executionMode === 'demo') {
      setSegmentNotice({ id: seg.id, notice: { tone: 'info', text: '演示沙箱：真实设备将准备文件并交给当前客户端保存。' } });
      return;
    }
    if (!runtimeCtx || preparingDownloadId !== null) return;
    setPreparingDownloadId(seg.id);
    try {
      const prep = await workbenchApiPost<NvrPrepareDownloadResponse>(runtimeCtx, '/api/recordings/prepare-download',
        { recordingId: seg.id, mode }, { timeoutMs: mode === 'compat_aac' ? 1_840_000 : 120_000 });
      if (!prep.ok || !prep.data) throw new Error(prep.error || '准备录像下载文件失败');
      if (!await ensureMediaSession(false)) throw new Error('媒体授权已失效，无法启动下载');
      setSegmentNotice({ id: seg.id, notice: await dispatchDownload(prep.data, runtimeCtx) });
    } catch (error) {
      setSegmentNotice({ id: seg.id, notice: { tone: 'error', text: error instanceof Error ? error.message : '准备下载失败' } });
    } finally { setPreparingDownloadId(null); }
  };

  const handleClickSegmentDownload = (seg: NvrTimelineSegment) => {
    if (seg.audioKnown === false || isG711AudioCodec(seg.audioCodec)) {
      setDownloadMode('original');
      setDownloadChoiceSeg(seg);
    } else void executeDownload(seg, 'original');
  };

  const exportRange = async () => {
    if (!listing || exportBusy) return;
    const offset = listing.from.match(/(Z|[+-]\d{2}:\d{2})$/)?.[1] ?? 'Z';
    const zone = listing.deviceTimeZone || deviceTimeZone;
    const fromMs = Date.parse(recordingLocalTimeToIso(selectedDate, exportStart, zone, offset) || '');
    const toMs = Date.parse(recordingLocalTimeToIso(selectedDate, exportEnd, zone, offset) || '');
    if (!Number.isFinite(fromMs) || !Number.isFinite(toMs) || toMs <= fromMs ||
        fromMs < Date.parse(listing.from) || toMs > Date.parse(listing.to)) {
      setDownloadNotice({ tone: 'error', text: '请选择当天有效的起止时间，结束时间须晚于开始时间。' }); return;
    }
    if (toMs - fromMs > 600_000) {
      setDownloadNotice({ tone: 'error', text: '单次范围导出最长 10 分钟，请缩小起止范围。大量原片可直接从录像库复制。' }); return;
    }
    if (executionMode === 'demo') { setDownloadNotice({ tone: 'info', text: '演示沙箱：真实设备会按所选范围准备独立导出文件。' }); return; }
    if (!runtimeCtx) return;
    const request = new AbortController();
    exportRequestRef.current?.abort();
    exportRequestRef.current = request;
    setExportBusy(true);
    setActionTip(null);
    setDownloadNotice({ tone: 'info', text: `正在准备 ${selectedDate} ${exportStart}–${exportEnd} 的导出文件…` });
    let readyJobId: string | null = null;
    let downloadCalled = false;
    try {
      const result = await prepareNvrRange(runtimeCtx, 'export', { cameraId: selectedCameraId,
        from: new Date(fromMs).toISOString(), to: new Date(toMs).toISOString() }, request.signal);
      readyJobId = result.jobId;
      if (request.signal.aborted) return;
      if (!result.download) throw new Error('导出文件未就绪');
      if (result.actualRange) {
        const start = exportTimestamp(result.actualRange.from, zone, offset);
        const end = exportTimestamp(result.actualRange.to, zone, offset);
        setActionTip(`实际导出 ${start} – ${end}${result.gaps?.length ? '，包含录像空档，文件不填充空白画面' : ''}${hasVisibleOverlap(result) ? '，原片时间戳有重叠，重叠画面已保留' : ''}。`);
      }
      if (!await ensureMediaSession(false)) throw new Error('媒体授权已失效，请重试下载');
      if (!request.signal.aborted) {
        downloadCalled = true;
        const notice = await dispatchDownload(result.download, runtimeCtx);
        if (!request.signal.aborted) setDownloadNotice(notice);
      }
    } catch (error) {
      if (!request.signal.aborted) setDownloadNotice({ tone: 'error', text: error instanceof Error ? error.message : '导出失败' });
    } finally {
      if (readyJobId && !downloadCalled) {
        void workbenchApiPost(runtimeCtx, '/api/recordings/cancel-preparation', { jobId: readyJobId }, { timeoutMs: 5000 });
      }
      if (exportRequestRef.current === request) { setExportBusy(false); exportRequestRef.current = null; }
    }
  };

  return (
    <div className="nvr-recordings-root" data-testid="nvr-recordings-view">
    <section ref={playerPanel} tabIndex={-1} aria-label="原片回放" className="hg-dm-panel hg-nvr-stage-card">
      <div className="hg-nvr-stage-header"><h3 className="hg-dm-panel-title">原片回放</h3>
        {cameras.length > 1 ? (
          <AdaptivePicker label="摄像机" sheetTitle="选择摄像机" variant="dual-line"
            options={cameras.map(c => ({ value: c.id, label: c.name }))} value={selectedCameraId}
            onChange={id => { setCamera(id); setSelected(null); setPlayError(''); setPage(1); }} />
        ) : <span className="hg-field-hint">{cameras[0]?.name ?? '暂无摄像机'}</span>}</div>
      <NvrFullscreenStage controls={fs} className="nvr-original-stage" paused={originalPaused || !!playError}
        showInlinePlay={!!selected && executionMode !== 'demo' && !playError}
        onTogglePlayback={toggleOriginalPlayback}>
        {selected && executionMode !== 'demo' ? <video ref={video} controls={!fs.fullscreen} controlsList="nofullscreen"
          playsInline preload="metadata" aria-label="录像原片"
          onPlaying={() => { setOriginalPaused(false); setPlayError(''); }}
          onPause={() => setOriginalPaused(true)} onEnded={() => setOriginalPaused(true)}
          onEmptied={() => setOriginalPaused(true)} onError={() => setOriginalPaused(true)} />
          : !fs.fullscreen && <span>{selected ? '演示模式不提供录像文件' : '选择下方录像即可播放'}</span>}
      </NvrFullscreenStage>
      {selected && executionMode !== 'demo' && <div className="hg-nvr-controls-group">
        <button type="button" className="hg-btn hg-btn-sm" aria-pressed={fs.fullscreen}
          data-testid="nvr-original-fullscreen-btn" onClick={() => void fs.toggleFullscreen()}>
          <HyperGlassIcon name={fs.fullscreen ? 'fullscreen-exit' : 'fullscreen'} size={16} />
          {fs.fullscreen ? '退出全屏' : '全屏'}
        </button>
      </div>}
      {playError && <p className="hg-nvr-banner is-error" role="alert">{playError}</p>}
      {selected && <p className="hg-field-hint">{selected.displayName ?? (clock(selected.startTime) + ' – ' + clock(selected.endTime))}</p>}
      {selected && (selected.audioKnown === false || isG711AudioCodec(selected.audioCodec)) &&
        <p className="hg-field-hint">{selected.audioKnown === false ? '原片音轨尚未识别。' : '部分浏览器无法播放原片的 G.711 音轨。'}如需兼容音频，可在该录像的下载菜单中选择 AAC 兼容版。</p>}
    </section>
    <section className="hg-dm-panel nvr-export-panel">
      <h3 className="hg-dm-panel-title">按时间范围导出</h3>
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
          {exportBusy ? <button type="button" className="hg-btn hg-btn-sm" onClick={() => { exportRequestRef.current?.abort(); setDownloadNotice({ tone: 'info', text: '已取消等待导出。' }); }}>取消</button> : null}
        </div>
      </div>
      {downloadNotice && <DownloadFeedback notice={downloadNotice} />}
    </section>
    {actionTip && <p role="status" className="hg-field-hint">{actionTip}</p>}
    <section className="hg-dm-panel">
      <div className="hg-nvr-stage-header"><h3 className="hg-dm-panel-title">当日原始录像</h3>
        <BulkDeleteRecordings key={selectedCameraId} cameraId={selectedCameraId} cameraName={cameras.find(c => c.id === selectedCameraId)?.name || selectedCameraId}
          filter={filter} missingCleanup={missingCleanup}
          ctx={runtimeCtx} demo={executionMode === 'demo'} hiddenDemo={hiddenDemo}
          onDeleted={(range, count, ids) => {
            const date = filterDate(range);
            if (selected && playingDate.current === date) {
              const time = clock(selected.startTime);
              if ((!range.useHour || time.slice(0, 2) === pad(range.hour))
                && (!range.useMinute || time.slice(3, 5) === pad(range.minute))) {
                setSelected(null); setPlayError('');
              }
            }
            if (ids.length) setHiddenDemo(prev => [...prev, ...ids.map(id => date + '/' + id)]);
            setResult(null); refresh(n => n + 1); setActionTip(`已删除 ${count} 条录像记录。`);
          }} /></div>
      <RecordingFilters value={filter} onChange={next => { setPage(1); setFilter(next); }} />
      {listError ? <p role="alert" className="hg-nvr-banner is-error">{listError}
        <button className="hg-btn hg-btn-sm" onClick={() => refresh(n => n + 1)}>重试</button></p>
        : !listing ? <p className="hg-field-hint">{selectedCameraId ? '正在读取录像…' : '暂无摄像机'}</p>
        : !listing.segments.length ? <div className="nvr-recordings-empty" role="status">
          <HyperGlassIcon name="camera-video" size={52} />
          <p>所选时段没有录像</p>
        </div> : null}
      <div className="hg-nvr-segment-list">{listing?.segments.map(seg =>
        <div key={seg.id} className={'hg-nvr-segment-row' + (selected?.id === seg.id ? ' is-active' : '')}>
          <div className="hg-nvr-segment-meta hg-tabular"><strong>{clock(seg.startTime)} – {clock(seg.endTime)}</strong>
            <span className="hg-field-hint">{seg.displayName} · {formatDurationHms(seg.durationSec)} · {seg.videoCodec.toUpperCase()}
              {' · '}{seg.audioKnown === false ? '音轨待确认' : formatAudioCodecLabel(seg.audioCodec)} · {formatStorageCapacity(seg.fileSize)}</span></div>
          <div className="hg-nvr-controls-group">
            <button className="hg-btn hg-btn-sm" onClick={() => {
              playingDate.current = selectedDate; setPlayError(''); setSelected({ ...seg });
              playerPanel.current?.focus({ preventScroll: true });
              playerPanel.current?.scrollIntoView({ block: 'start' });
            }}>播放</button>
            <button className="hg-btn hg-btn-sm" disabled={preparingDownloadId !== null}
              data-testid={`nvr-download-seg-${seg.id}`} onClick={() => handleClickSegmentDownload(seg)}>
              <HyperGlassIcon name="download-install" size={14} />{preparingDownloadId === seg.id ? '准备中…' : '下载'}</button>
            <ForgetRecording segment={seg} ctx={runtimeCtx} demo={executionMode === 'demo'} onDeleted={() => {
              if (selected?.id === seg.id) { setSelected(null); setPlayError(''); }
              if (executionMode === 'demo') setHiddenDemo(prev => [...prev, selectedDate + '/' + seg.id]);
              setResult(null); refresh(n => n + 1);
            }} />
          </div>
          {segmentNotice?.id === seg.id && <DownloadFeedback notice={segmentNotice.notice} />}
        </div>)}</div>
      {listing && <RecordingPages page={page} pageSize={pageSize} totalPages={listing.totalPages} total={listing.total}
        onPage={setPage} onSize={size => { setPageSize(size); setPage(1); }} />}
    </section>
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
