import React, { useEffect, useMemo, useRef, useState } from 'react';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import { ProgressBar } from '../../components/ProgressBar';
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
  findNextSegmentAfter,
  findSegmentAtDaySeconds,
  formatAudioCodecLabel,
  formatClockTime,
  formatDurationHms,
  formatStorageCapacity,
  isG711AudioCodec,
  resolveNvrMediaUrl,
  resolvePlaybackSegmentSource,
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
}

const SPEED_OPTIONS = [0.5, 1, 2, 4] as const;

export const NvrPlaybackView: React.FC<NvrPlaybackViewProps> = ({
  executionMode,
  cameras,
  capabilities,
  runtimeCtx,
  ensureMediaSession,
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
  const [seekOffsetSec, setSeekOffsetSec] = useState<number>(0);
  const [currentDaySec, setCurrentDaySec] = useState<number>(0);
  const [muted, setMuted] = useState<boolean>(false);
  const [playbackRate, setPlaybackRate] = useState<number>(1);
  const [forceRawMp4, setForceRawMp4] = useState<boolean>(false);
  const [playerStatus, setPlayerStatus] = useState<NvrVideoPlayerStatus>('idle');
  const [playerError, setPlayerError] = useState<string | null>(null);
  const [actionTip, setActionTip] = useState<string | null>(null);

  // Smart G.711 download modal & progress state
  const [downloadChoiceSeg, setDownloadChoiceSeg] = useState<NvrTimelineSegment | null>(null);
  const [downloadMode, setDownloadMode] = useState<NvrDownloadMode>('compat_aac');
  const [preparingDownloadId, setPreparingDownloadId] = useState<string | null>(null);
  const [downloadNotice, setDownloadNotice] = useState<{
    tone: 'ok' | 'error';
    text: string;
    fallbackUrl?: string | null;
    filename?: string;
  } | null>(null);

  useEffect(() => {
    if (!cameras.some((c) => c.id === selectedCameraId)) {
      setSelectedCameraId(cameras[0]?.id ?? '');
    }
  }, [cameras, selectedCameraId]);

  const activeSegment = useMemo(
    () => timeline?.segments.find((s) => s.id === activeSegmentId) ?? null,
    [timeline?.segments, activeSegmentId],
  );

  // Fetch recorded calendar days for month
  useEffect(() => {
    setRecordedDays([]);
    if (!selectedCameraId) {
      return;
    }
    if (executionMode === 'demo') {
      const today = extractLocalCalendarDate();
      const month = extractLocalCalendarMonth(today);
      if (calendarMonth === month) {
        const yday = new Date(Date.now() - 86400_000);
        const list = [today, extractLocalCalendarDate(yday)].filter((d) =>
          d.startsWith(calendarMonth),
        );
        setRecordedDays(Array.from(new Set(list)).sort());
      } else {
        setRecordedDays([]);
      }
      return;
    }
    if (!runtimeCtx) return;
    let cancelled = false;
    void workbenchApiGet<NvrDaysPayload>(
      runtimeCtx,
      `/api/recordings/days?cameraId=${encodeURIComponent(selectedCameraId)}&month=${encodeURIComponent(calendarMonth)}`,
      { timeoutMs: 10000 },
    ).then((res) => {
      if (!cancelled && res.ok && res.data && Array.isArray(res.data.days)) {
        setRecordedDays(res.data.days);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [executionMode, runtimeCtx, selectedCameraId, calendarMonth]);

  // Fetch timeline for selected calendar day
  useEffect(() => {
    setTimeline(null);
    setActiveSegmentId(null);
    setSeekOffsetSec(0);
    setCurrentDaySec(0);
    setTimelineError(null);
    setLoadingTimeline(false);
    setForceRawMp4(false);
    if (!selectedCameraId || !selectedDate) {
      return;
    }
    const showTimeline = (next: NvrTimelinePayload) => {
      setTimeline(next);
      const first = next.segments[0];
      if (first) {
        const startOffset = (Date.parse(first.startTime) - Date.parse(next.from)) / 1000;
        setActiveSegmentId(first.id);
        setSeekOffsetSec(Math.max(0, -startOffset));
        setCurrentDaySec(Math.max(0, Math.round(startOffset)));
      }
    };
    if (executionMode === 'demo') {
      showTimeline(createDemoTimeline(selectedCameraId, selectedDate));
      return;
    }
    if (!runtimeCtx) return;

    const request = new AbortController();
    setLoadingTimeline(true);
    void workbenchApiGet<NvrTimelinePayload>(
      runtimeCtx,
      `/api/recordings/timeline?cameraId=${encodeURIComponent(selectedCameraId)}&date=${encodeURIComponent(selectedDate)}`,
      { timeoutMs: 12000, signal: request.signal },
    ).then((res) => {
      if (request.signal.aborted) return;
      setLoadingTimeline(false);
      if (!res.ok || !res.data) {
        setTimelineError(res.error || '加载当日录像时间轴失败');
        return;
      }
      showTimeline(res.data);
    });
    return () => request.abort();
  }, [executionMode, runtimeCtx, selectedCameraId, selectedDate, timelineRefresh]);

  // Attach playback video when activeSegment changes
  useEffect(() => {
    playerHandleRef.current?.destroy();
    playerHandleRef.current = null;
    setPlayerError(null);

    const videoEl = videoRef.current;
    if (executionMode !== 'live' || !videoEl || !runtimeCtx || !activeSegment) {
      setPlayerStatus('idle');
      return undefined;
    }

    const plan = resolvePlaybackSegmentSource(activeSegment, !forceRawMp4);
    let cancelled = false;
    let handle: NvrVideoPlayerHandle | null = null;

    void ensureMediaSession(false).then((ok) => {
      if (cancelled || !videoEl) return;
      if (!ok) {
        setPlayerStatus('error');
        setPlayerError('媒体授权已失效，请重新进入页面或重试。');
        return;
      }
      const sourceUrl = resolveNvrMediaUrl(
        runtimeCtx,
        plan.relativeUrl,
        capabilities.mediaBasePath,
      );
      if (!sourceUrl) {
        setPlayerStatus('error');
        setPlayerError('无法解析录像媒体路径');
        return;
      }
      handle = attachNvrVideoPlayer({
        video: videoEl,
        kind: plan.kind,
        sourceUrl,
        isLive: false,
        muted,
        playbackRate,
        initialSeekSec: seekOffsetSec,
        ensureSession: ensureMediaSession,
        onStatusChange: (st) => setPlayerStatus(st),
        onMediaError: (reason) => setPlayerError(reason),
        onEnded: () => {
          const next = findNextSegmentAfter(timeline?.segments ?? [], activeSegment.id);
          if (next) {
            setForceRawMp4(false);
            setSeekOffsetSec(0);
            setActiveSegmentId(next.id);
          }
        },
      });
      playerHandleRef.current = handle;
    });

    const onTimeUpdate = () => {
      if (!activeSegment || !timeline?.from) return;
      const dayStartMs = Date.parse(timeline.from);
      const segStartMs = Date.parse(activeSegment.startTime);
      if (Number.isFinite(dayStartMs) && Number.isFinite(segStartMs)) {
        const absSec = Math.round((segStartMs - dayStartMs) / 1000 + videoEl.currentTime);
        setCurrentDaySec(Math.max(0, Math.min(86400, absSec)));
      }
    };
    videoEl.addEventListener('timeupdate', onTimeUpdate);

    return () => {
      cancelled = true;
      videoEl.removeEventListener('timeupdate', onTimeUpdate);
      handle?.destroy();
      playerHandleRef.current = null;
    };
  }, [
    executionMode,
    runtimeCtx,
    activeSegment?.id,
    forceRawMp4,
    capabilities.mediaBasePath,
    ensureMediaSession,
  ]);

  useEffect(() => {
    playerHandleRef.current?.setPlaybackRate(playbackRate);
  }, [playbackRate]);

  useEffect(() => {
    playerHandleRef.current?.setMuted(muted);
  }, [muted]);

  const handleSeekDaySeconds = (daySec: number) => {
    setCurrentDaySec(daySec);
    if (!timeline?.segments.length) return;
    const dayStartMs = Date.parse(timeline.from);
    const hit = findSegmentAtDaySeconds(timeline.segments, dayStartMs, daySec);
    if (!hit) return;
    setActionTip(null);
    if (hit.segment.id === activeSegmentId && videoRef.current && executionMode === 'live') {
      try {
        videoRef.current.currentTime = hit.offsetSec;
      } catch {
        setSeekOffsetSec(hit.offsetSec);
      }
    } else {
      setForceRawMp4(false);
      setSeekOffsetSec(hit.offsetSec);
      setActiveSegmentId(hit.segment.id);
    }
  };

  const executeDownload = async (seg: NvrTimelineSegment, mode: NvrDownloadMode) => {
    setDownloadNotice(null);
    if (executionMode === 'demo') {
      setDownloadNotice({
        tone: 'ok',
        text: `演示沙箱：已模拟准备录像 ${seg.id}（${mode === 'compat_aac' ? '兼容有声版 AAC' : '原始录像'}），真实设备将触发当前端流式下载。`,
      });
      return;
    }
    if (!runtimeCtx) {
      setDownloadNotice({ tone: 'error', text: '未获取到服务端上下文，无法准备下载' });
      return;
    }
    setPreparingDownloadId(seg.id);
    try {
      const prep = await workbenchApiPost<NvrPrepareDownloadResponse>(
        runtimeCtx,
        '/api/recordings/prepare-download',
        { recordingId: seg.id, mode },
        // The gateway waits up to 1830 seconds for an AAC export to finish.
        { timeoutMs: mode === 'compat_aac' ? 1_840_000 : 120_000 },
      );
      if (!prep.ok || !prep.data) {
        setDownloadNotice({ tone: 'error', text: prep.error || '准备录像下载文件失败' });
        return;
      }
      const okSession = await ensureMediaSession(false);
      if (!okSession) {
        setDownloadNotice({ tone: 'error', text: '媒体授权已失效，无法启动流式下载' });
        return;
      }
      const dispatched = await dispatchNvrPreparedDownload({
        prepared: prep.data,
        ctx: runtimeCtx,
        capabilities,
      });
      setDownloadNotice({
        tone: dispatched.ok ? 'ok' : 'error',
        text: dispatched.ok ? dispatched.message : dispatched.error || dispatched.message,
        fallbackUrl: dispatched.fallbackBrowserUrl,
        filename: prep.data.filename,
      });
    } finally {
      setPreparingDownloadId(null);
    }
  };

  const handleClickSegmentDownload = (seg: NvrTimelineSegment) => {
    if (isG711AudioCodec(seg.audioCodec)) {
      setDownloadMode(capabilities.hasFfmpeg ? 'compat_aac' : 'original');
      setDownloadChoiceSeg(seg);
      return;
    }
    void executeDownload(seg, 'original');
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
          className={`hg-nvr-banner ${downloadNotice.tone === 'error' ? 'is-error' : 'is-ok'}`}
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
                  onClick={() => setSelectedDate(cell.dateStr)}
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
          <p className="hg-field-hint">圆点表示当天有录像。日历和时间轴按 NAS 当地日期，片段起止时间按本机时区显示。</p>
        </aside>

        {/* Player & Timeline Column */}
        <div className="hg-nvr-playback-main">
          <div ref={stageRef} className="hg-dm-panel hg-nvr-stage-card">
            <div className="hg-nvr-stage-header">
              <div className="hg-nvr-stage-title-group">
                <strong className="hg-tabular">{selectedDate} 录像回放</strong>
                {activeSegment ? (
                  <span className="hg-dm-status-pill hg-pill-neutral hg-tabular">
                    {formatClockTime(activeSegment.startTime)} – {formatClockTime(activeSegment.endTime)} ·{' '}
                    {formatAudioCodecLabel(activeSegment.audioCodec)}
                  </span>
                ) : null}
              </div>
              {executionMode === 'live' && activeSegment ? (
                <span className="hg-field-hint">
                  {playerStatus === 'connecting' ? '正在加载片段…' : playerStatus === 'playing' ? '播放中' : ''}
                </span>
              ) : null}
            </div>

            <div className="hg-nvr-stage-box">
              {executionMode === 'live' ? (
                activeSegment ? (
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
                    <span>{loadingTimeline ? '正在查询录像清单…' : '当日暂无已封口录像片段'}</span>
                  </div>
                )
              ) : (
                <div className="hg-nvr-demo-canvas" data-testid="nvr-playback-demo-stage">
                  <HyperGlassIcon name="camera-video" size={40} />
                  <strong>
                    {activeSegment
                      ? `${selectedDate} ${formatClockTime(activeSegment.startTime)} 录像回放（沙箱）`
                      : '当日暂无录像'}
                  </strong>
                  {activeSegment ? (
                    <span>
                      {activeSegment.videoCodec.toUpperCase()} · {formatAudioCodecLabel(activeSegment.audioCodec)} ·{' '}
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
                {activeSegment && !forceRawMp4 && activeSegment.aacHlsUrl ? (
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    onClick={() => setForceRawMp4(true)}
                  >
                    改用无转码原片播放
                  </button>
                ) : null}
              </div>
            ) : null}

            {actionTip ? <div className="hg-nvr-banner is-info">{actionTip}</div> : null}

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
                  disabled={!activeSegment}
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
                  disabled={!activeSegment}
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
                  disabled={!activeSegment}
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

          {/* Segment List */}
          <section className="hg-dm-panel">
            <div className="hg-dm-panel-head">
              <h3 className="hg-dm-panel-title">当日录像片段清单（{timeline?.segments.length ?? 0} 段）</h3>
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
                          {formatClockTime(seg.startTime)} – {formatClockTime(seg.endTime)}
                        </strong>
                        <span className="hg-field-hint">
                          时长 {formatDurationHms(seg.durationSec)} · {seg.videoCodec.toUpperCase()} ·{' '}
                          {formatAudioCodecLabel(seg.audioCodec)} · {formatStorageCapacity(seg.fileSize)}
                        </span>
                      </div>
                      <div className="hg-nvr-controls-group">
                        <button
                          type="button"
                          className={`hg-btn hg-btn-sm ${seg.id === activeSegmentId ? 'hg-btn-primary' : ''}`}
                          onClick={() => {
                            setForceRawMp4(false);
                            setSeekOffsetSec(0);
                            setActiveSegmentId(seg.id);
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

            {preparingDownloadId ? (
              <ProgressBar
                ariaLabel="正在准备下载录像文件"
                showHeader
                model={{
                  kind: 'task',
                  fillPercent: 60,
                  tone: 'primary',
                  valueLabel: '处理中…',
                  statusLabel: '正在准备下载文件（G.711 转封装 AAC 需等待转码完成，请勿关闭页面）',
                  captionLabel: null,
                }}
              />
            ) : null}
          </section>
        </div>
      </div>

      {/* G.711 Download Mode Choice Modal */}
      <HyperGlassModal
        isOpen={Boolean(downloadChoiceSeg)}
        modalId="nvr-download-choice-modal"
        title="选择录像下载格式"
        subtitle="该录像采用摄像机原始 G.711 音轨，部分手机相册或桌面播放器不支持直接播放原音"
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
            <strong>兼容有声版（转 AAC · 推荐）</strong>
            <span>
              {capabilities.hasFfmpeg
                ? '保留原画质仅将音轨转为 AAC，确保手机、Windows 播放器正常有声。'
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
