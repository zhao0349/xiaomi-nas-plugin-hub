import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';
import { useToast } from '../../components/NotificationCenterProvider';
import { detectFrontendHostChannel } from '../../lib/navigation';
import type { NasDownloadBridgeCapabilities } from '../../lib/nasDownload';
import { dispatchNvrSnapshotDownload } from '../../lib/nvrDownloadBridge';
import { NvrWsAudioPlayer } from '../../lib/nvrAudioDecoder';
import {
  attachNvrVideoPlayer,
  captureVideoFramePngBlob,
  type NvrVideoPlayerHandle,
  type NvrVideoPlayerStatus,
} from '../../lib/nvrPlayer';
import {
  applyLiveAudioModeSelection,
  applyLiveTransportModeSelection,
  buildNvrWebSocketUrl,
  detectBrowserHevcSupport,
  hasConfiguredSubStream,
  resolveLiveSettingsHints,
  resolveLiveStreamPlan,
  resolveNvrMediaUrl,
  type NvrCameraItem,
  type NvrEngineStatus,
  type NvrLiveAudioMode,
  type NvrLiveTransportMode,
  type NvrQualityMode,
} from '../../lib/nvrState';
import type { WorkbenchRuntimeContext } from '../../lib/workbenchClient';
import { NvrFullscreenStage, useNvrFullscreen } from './NvrFullscreenStage';

export interface NvrLiveViewProps {
  cameras: NvrCameraItem[];
  engineStatus: NvrEngineStatus;
  hasFfmpeg: boolean;
  mediaBasePath: string;
  downloadBridge?: NasDownloadBridgeCapabilities;
  runtimeCtx: WorkbenchRuntimeContext | null;
  ensureMediaSession: (force?: boolean) => Promise<boolean>;
  onNavigateTab: (tab: 'cameras' | 'storage' | 'playback') => void;
}

const STATUS_BADGE_MAP: Record<NvrVideoPlayerStatus, { label: string; cls: string }> = {
  idle: { label: '待机', cls: 'hg-pill-neutral' },
  connecting: { label: '连接中…', cls: 'hg-pill-warn' },
  playing: { label: '直播中', cls: 'hg-pill-ok' },
  buffering: { label: '缓冲中…', cls: 'hg-pill-warn' },
  reconnecting: { label: '重连中…', cls: 'hg-pill-warn' },
  lagging: { label: '画面有延迟', cls: 'hg-pill-warn' },
  error: { label: '播放异常', cls: 'hg-pill-danger' },
};

interface LiveGridTileProps {
  camera: NvrCameraItem;
  engineStatus: NvrEngineStatus;
  mediaBasePath: string;
  runtimeCtx: WorkbenchRuntimeContext | null;
  ensureMediaSession: (force?: boolean) => Promise<boolean>;
  isVisible: boolean;
  onFocusCamera: (cameraId: string) => void;
}

const LiveGridTile: React.FC<LiveGridTileProps> = ({
  camera,
  engineStatus,
  mediaBasePath,
  runtimeCtx,
  ensureMediaSession,
  isVisible,
  onFocusCamera,
}) => {
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const [status, setStatus] = useState<NvrVideoPlayerStatus>('idle');

  const quality = hasConfiguredSubStream(camera) ? 'sub' : 'main';
  const relPath = `live/${encodeURIComponent(camera.id)}/hls/index.m3u8?quality=${quality}&audio=none`;

  useEffect(() => {
    const videoEl = videoRef.current;
    if (
      !videoEl ||
      !runtimeCtx ||
      engineStatus !== 'running' ||
      !camera.enabled ||
      !isVisible
    ) {
      setStatus('idle');
      return undefined;
    }

    let handle: NvrVideoPlayerHandle | null = null;
    let cancelled = false;

    void ensureMediaSession(false).then((ok) => {
      if (cancelled || !videoEl) {
        return;
      }
      if (!ok) {
        setStatus('error');
        return;
      }
      const sourceUrl = resolveNvrMediaUrl(runtimeCtx, relPath, mediaBasePath);
      if (!sourceUrl) {
        setStatus('error');
        return;
      }
      handle = attachNvrVideoPlayer({
        video: videoEl,
        kind: 'hls',
        sourceUrl,
        isLive: true,
        muted: true,
        ensureSession: ensureMediaSession,
        onStatusChange: (next) => setStatus(next),
      });
    });

    return () => {
      cancelled = true;
      handle?.destroy();
    };
  }, [runtimeCtx, engineStatus, camera.enabled, isVisible, relPath, mediaBasePath, ensureMediaSession]);

  const badge = STATUS_BADGE_MAP[status];

  return (
    <div className="hg-nvr-grid-tile">
      <div className="hg-nvr-stage-box is-grid">
        <video ref={videoRef} className="hg-nvr-video" muted playsInline />
        <div className="hg-nvr-grid-overlay">
          <span className="hg-nvr-tile-name">{camera.name}</span>
          <span className={`hg-dm-status-pill ${badge.cls}`}>{badge.label}</span>
        </div>
      </div>
      <div className="hg-nvr-grid-foot">
        <span className="hg-nvr-codec-text">
          {quality === 'sub' ? '子码流（静音）' : '主码流（静音）'}
        </span>
        <button
          type="button"
          className="hg-btn hg-btn-sm"
          onClick={() => onFocusCamera(camera.id)}
        >
          单路放大
        </button>
      </div>
    </div>
  );
};

export const NvrLiveView: React.FC<NvrLiveViewProps> = ({
  cameras,
  engineStatus,
  hasFfmpeg,
  mediaBasePath,
  downloadBridge,
  runtimeCtx,
  ensureMediaSession,
  onNavigateTab,
}) => {
  const fs = useNvrFullscreen();
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const playerHandleRef = useRef<NvrVideoPlayerHandle | null>(null);
  const wsAudioRef = useRef<NvrWsAudioPlayer | null>(null);
  const wantsPlayback = useRef(true);
  const [paused, setPaused] = useState(true);
  const [userPaused, setUserPaused] = useState(false);

  const [selectedCameraId, setSelectedCameraId] = useState<string>(
    () => cameras.find((c) => c.enabled)?.id ?? cameras[0]?.id ?? '',
  );
  const [viewMode, setViewMode] = useState<'single' | 'grid'>('single');
  const [qualityPref, setQualityPref] = useState<NvrQualityMode>('auto');
  const [muted, setMuted] = useState<boolean>(true);
  const [audioMode, setAudioMode] = useState<NvrLiveAudioMode>('hls_aac');
  const [transportMode, setTransportMode] = useState<NvrLiveTransportMode>('hls');
  const [settingsOpen, setSettingsOpen] = useState<boolean>(false);
  const [playerStatus, setPlayerStatus] = useState<NvrVideoPlayerStatus>('idle');
  const [statusDetail, setStatusDetail] = useState<string>('');
  const [lagSec, setLagSec] = useState<number | null>(null);
  const [errorBanner, setErrorBanner] = useState<string | null>(null);
  const [wsAudioNotice, setWsAudioNotice] = useState<string | null>(null);
  const toast = useToast();
  const [snapshotBusy, setSnapshotBusy] = useState<boolean>(false);
  const [retryNonce, setRetryNonce] = useState<number>(0);
  const [audioRetryNonce, setAudioRetryNonce] = useState(0);

  const [isVisible, setIsVisible] = useState<boolean>(() =>
    typeof document !== 'undefined' ? document.visibilityState !== 'hidden' : true,
  );
  const [viewportWidth, setViewportWidth] = useState<number>(() =>
    typeof window !== 'undefined' ? window.innerWidth : 1280,
  );

  const hostChannel = useMemo(() => detectFrontendHostChannel(), []);
  const canPlayHevc = useMemo(() => detectBrowserHevcSupport(), []);

  useEffect(() => {
    if (!cameras.some((c) => c.id === selectedCameraId)) {
      setSelectedCameraId(cameras.find((c) => c.enabled)?.id ?? cameras[0]?.id ?? '');
    }
  }, [cameras, selectedCameraId]);

  useEffect(() => {
    if (typeof window === 'undefined' || typeof document === 'undefined') {
      return undefined;
    }
    const onResize = () => setViewportWidth(window.innerWidth);
    const onVisibility = () => setIsVisible(document.visibilityState !== 'hidden');
    window.addEventListener('resize', onResize);
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      window.removeEventListener('resize', onResize);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, []);

  const activeCamera = useMemo(
    () => cameras.find((c) => c.id === selectedCameraId) ?? cameras[0] ?? null,
    [cameras, selectedCameraId],
  );

  useEffect(() => {
    wantsPlayback.current = true;
    setUserPaused(false);
    setPaused(true);
  }, [activeCamera?.id, viewMode]);

  const plan = useMemo(() => {
    if (!activeCamera) {
      return null;
    }
    return resolveLiveStreamPlan({
      camera: activeCamera,
      qualityPref,
      hostChannel,
      viewportWidth,
      canPlayHevc,
      audioWanted: !muted,
      preferredAudioMode: audioMode,
      preferredTransport: transportMode,
      hasFfmpeg,
    });
  }, [
    activeCamera,
    qualityPref,
    hostChannel,
    viewportWidth,
    canPlayHevc,
    muted,
    audioMode,
    transportMode,
    hasFfmpeg,
  ]);

  // Attach primary single-view video stream
  useEffect(() => {
    playerHandleRef.current?.destroy();
    playerHandleRef.current = null;
    setErrorBanner(null);
    setPaused(true);

    const videoEl = videoRef.current;
    if (
      viewMode !== 'single' ||
      !videoEl ||
      !runtimeCtx ||
      !activeCamera ||
      !plan ||
      !activeCamera.enabled ||
      engineStatus !== 'running' ||
      !isVisible
    ) {
      setPlayerStatus('idle');
      setLagSec(null);
      return undefined;
    }

    let cancelled = false;
    let handle: NvrVideoPlayerHandle | null = null;

    void ensureMediaSession(false).then((ok) => {
      if (cancelled || !videoEl) {
        return;
      }
      if (!ok) {
        setPlayerStatus('error');
        setErrorBanner('媒体播放会话已失效或无法申请，请重试或重新进入插件。');
        return;
      }
      const url = resolveNvrMediaUrl(runtimeCtx, plan.videoMediaPath, mediaBasePath);
      if (!url) {
        setPlayerStatus('error');
        setErrorBanner('无法解析摄像机媒体流路径。');
        return;
      }
      handle = attachNvrVideoPlayer({
        video: videoEl,
        kind: plan.transport,
        sourceUrl: url,
        isLive: true,
        shouldResume: () => wantsPlayback.current,
        muted: muted || plan.audioChannel === 'ws_audio',
        ensureSession: ensureMediaSession,
        onStatusChange: (st, detail) => {
          setPlayerStatus(st);
          if (st === 'error') setPaused(true);
          setStatusDetail(detail || '');
        },
        onLagUpdate: (lag) => setLagSec(lag),
        onMediaError: (reason) => setErrorBanner(reason),
      });
      playerHandleRef.current = handle;
    });

    return () => {
      cancelled = true;
      handle?.destroy();
      playerHandleRef.current = null;
    };
  }, [
    viewMode,
    runtimeCtx,
    activeCamera?.id,
    activeCamera?.enabled,
    plan?.videoMediaPath,
    plan?.transport,
    engineStatus,
    isVisible,
    retryNonce,
    mediaBasePath,
    ensureMediaSession,
  ]);

  // Sync mute state on video without restarting stream when videoMediaPath didn't change
  useEffect(() => {
    const videoMuted = muted || plan?.audioChannel === 'ws_audio';
    playerHandleRef.current?.setMuted(videoMuted);
  }, [muted, plan?.audioChannel]);

  // Attach client-side G.711 WebSocket audio player when audioChannel === 'ws_audio'
  useEffect(() => {
    wsAudioRef.current?.destroy();
    wsAudioRef.current = null;
    setWsAudioNotice(null);

    if (
      viewMode !== 'single' ||
      !runtimeCtx ||
      !activeCamera?.enabled ||
      engineStatus !== 'running' ||
      !isVisible ||
      paused ||
      muted ||
      plan?.audioChannel !== 'ws_audio' ||
      !plan.audioWsMediaPath
    ) {
      return undefined;
    }

    const wsUrl = buildNvrWebSocketUrl(runtimeCtx, plan.audioWsMediaPath, mediaBasePath);
    if (!wsUrl) {
      setWsAudioNotice('当前连接地址无法建立音频 WebSocket');
      return undefined;
    }

    let cancelled = false;
    const player = new NvrWsAudioPlayer({
      onStatus: (st, detail) => {
        if (cancelled) return;
        if (st === 'unsupported' || st === 'error') {
          setWsAudioNotice(detail || 'WS 音频通道不可用');
        } else if (st === 'closed') {
          setWsAudioNotice((prior) => prior || detail || '音频连接已关闭');
        }
      },
    });
    wsAudioRef.current = player;

    void ensureMediaSession(false).then((ok) => {
      if (cancelled) return;
      if (ok) {
        player.connect(wsUrl);
      } else {
        setWsAudioNotice('媒体会话已失效，未能连接音频');
      }
    });

    return () => {
      cancelled = true;
      player.destroy();
      wsAudioRef.current = null;
    };
  }, [
    viewMode,
    runtimeCtx,
    activeCamera?.id,
    activeCamera?.enabled,
    engineStatus,
    isVisible,
    paused,
    muted,
    plan?.audioChannel,
    plan?.audioWsMediaPath,
    audioRetryNonce,
    mediaBasePath,
    ensureMediaSession,
  ]);

  const canControlPlayback = engineStatus === 'running' && Boolean(activeCamera?.enabled);
  const isActiveOrLoading =
    !userPaused &&
    (!paused ||
      playerStatus === 'connecting' ||
      playerStatus === 'buffering' ||
      playerStatus === 'reconnecting');
  const displayPaused = !isActiveOrLoading;

  const resumePlaybackIntent = () => {
    wantsPlayback.current = true;
    setUserPaused(false);
  };

  const togglePlayback = () => {
    if (!canControlPlayback) return;
    const video = videoRef.current;
    if (isActiveOrLoading) {
      wantsPlayback.current = false;
      setUserPaused(true);
      wsAudioRef.current?.setMuted(true);
      video?.pause();
      setPaused(true);
      return;
    }
    resumePlaybackIntent();
    if (!playerHandleRef.current) {
      setRetryNonce((n) => n + 1);
      return;
    }
    playerHandleRef.current.jumpToLiveEdge();
    if (video?.paused) {
      void video.play().catch(() => setPaused(true));
    }
  };

  const handleSelectAudioMode = (nextAudio: NvrLiveAudioMode) => {
    if (!plan) return;
    const next = applyLiveAudioModeSelection(nextAudio, transportMode, plan);
    if (!next) return;
    setAudioMode(next.audioMode);
    setTransportMode(next.transportMode);
  };

  const handleSelectTransport = (nextTransport: NvrLiveTransportMode) => {
    if (!plan) return;
    const next = applyLiveTransportModeSelection(nextTransport, audioMode, plan);
    if (!next) return;
    setAudioMode(next.audioMode);
    setTransportMode(next.transportMode);
  };

  const handleSnapshot = useCallback(async () => {
    if (snapshotBusy) {
      return;
    }
    setSnapshotBusy(true);
    try {
      const captured = await captureVideoFramePngBlob(
        videoRef.current,
        activeCamera?.name || 'nvr-live',
      );
      if (!captured.ok || !captured.blob) {
        toast(captured.error || '抓拍失败');
        return;
      }
      const dispatched = await dispatchNvrSnapshotDownload({
        filename: captured.filename,
        blob: captured.blob,
        runtimeCtx,
        downloadBridge,
      });
      toast(
        dispatched.ok
          ? dispatched.dispatchedVia === 'browser_blob'
            ? `已抓拍并保存 ${captured.filename}`
            : dispatched.message
          : dispatched.message || dispatched.error || '抓拍失败',
      );
    } finally {
      setSnapshotBusy(false);
    }
  }, [activeCamera?.name, downloadBridge, runtimeCtx, snapshotBusy, toast]);

  if (!activeCamera) {
    return (
      <div className="hg-dm-panel">
        <p className="hg-field-hint">尚未添加摄像机，请前往「摄像机」页添加 RTSP 摄像机。</p>
      </div>
    );
  }

  const badge = userPaused ? { cls: 'hg-pill-neutral', label: '已暂停' } : STATUS_BADGE_MAP[playerStatus];
  const gridCameras = cameras.filter((c) => c.enabled).slice(0, 4);
  const canToggleAudio = Boolean(plan?.hasAudioTrack);
  const settingsHints = plan
    ? resolveLiveSettingsHints({ camera: activeCamera, plan, hasFfmpeg })
    : { audioHint: null, transportHint: null };

  return (
    <div className="hg-nvr-live-root" data-testid="nvr-live-view">
      {/* Camera Switcher & Layout Toggle */}
      <div className="hg-nvr-camera-strip">
        <div className="hg-nvr-chip-row" role="list" aria-label="切换摄像机">
          {cameras.map((cam) => (
            <button
              key={cam.id}
              type="button"
              className={`hg-btn hg-btn-sm ${cam.id === activeCamera.id && viewMode === 'single' ? 'hg-btn-primary' : ''}`}
              onClick={() => {
                setSelectedCameraId(cam.id);
                setViewMode('single');
              }}
              data-testid={`nvr-live-cam-${cam.id}`}
            >
              <span>{cam.name}</span>
              {!cam.enabled ? <span className="hg-nvr-chip-sub">已停用</span> : null}
            </button>
          ))}
        </div>

        {cameras.length > 1 ? (
          <button
            type="button"
            className="hg-btn hg-btn-sm"
            onClick={() => setViewMode((m) => (m === 'single' ? 'grid' : 'single'))}
            data-testid="nvr-layout-toggle-btn"
          >
            <HyperGlassIcon name={viewMode === 'single' ? 'grid-2x2' : 'single-view'} size={15} />
            <span>{viewMode === 'single' ? '2×2 多画面' : '单路大屏'}</span>
          </button>
        ) : null}
      </div>

      {engineStatus !== 'running' ? (
        <div className="hg-nvr-banner is-warn">
          <span>
            录像引擎当前处于「{engineStatus === 'starting' ? '启动恢复中' : engineStatus === 'failed' ? '异常' : '已停止'}」，实时流暂不可用。
          </span>
          <button
            type="button"
            className="hg-btn hg-btn-sm"
            onClick={() => onNavigateTab('storage')}
          >
            前往存储与引擎
          </button>
        </div>
      ) : null}

      {viewMode === 'grid' ? (
        <div className="hg-nvr-grid-2x2" data-testid="nvr-grid-2x2">
          {gridCameras.length > 0 ? (
            gridCameras.map((cam) => (
              <LiveGridTile
                key={cam.id}
                camera={cam}
                engineStatus={engineStatus}
                mediaBasePath={mediaBasePath}
                runtimeCtx={runtimeCtx}
                ensureMediaSession={ensureMediaSession}
                isVisible={isVisible}
                onFocusCamera={(id) => {
                  setSelectedCameraId(id);
                  setViewMode('single');
                }}
              />
            ))
          ) : (
            <div className="hg-dm-panel">当前没有启用的摄像机，请在「摄像机」页启用设备。</div>
          )}
        </div>
      ) : (
        <div className="hg-dm-panel hg-nvr-stage-card">
          <div className="hg-nvr-stage-header">
            <div className="hg-nvr-stage-title-group">
              <strong className="hg-nvr-stage-title">{activeCamera.name}</strong>
              <span className={`hg-dm-status-pill ${badge.cls}`} data-testid="nvr-live-status-pill">
                {badge.label}
              </span>
              {plan ? (
                <span className="hg-dm-status-pill hg-pill-neutral">
                  {plan.effectiveQuality === 'sub' ? '流畅子码流' : '高清主码流'} ·{' '}
                  {plan.transport === 'flv' ? 'HTTP-FLV' : 'HLS'}
                </span>
              ) : null}
              {lagSec !== null && lagSec > 8 ? (
                <button
                  type="button"
                  className="hg-btn hg-btn-sm hg-btn-primary"
                  onClick={() => {
                    resumePlaybackIntent();
                    playerHandleRef.current?.jumpToLiveEdge();
                  }}
                >
                  回到最新画面（落后 {Math.round(lagSec)}s）
                </button>
              ) : null}
            </div>

            <button
              type="button"
              className="hg-btn hg-btn-sm"
              onClick={() => onNavigateTab('playback')}
            >
              <HyperGlassIcon name="calendar" size={14} />
              <span>查看历史回放</span>
            </button>
          </div>

          <NvrFullscreenStage
            controls={fs}
            paused={displayPaused}
            showInlinePlay={userPaused}
            onTogglePlayback={togglePlayback}
            role={canControlPlayback ? 'button' : undefined}
            tabIndex={canControlPlayback ? 0 : -1}
            aria-label={canControlPlayback ? (displayPaused ? '继续直播' : '暂停直播') : undefined}
            aria-pressed={canControlPlayback ? !displayPaused : undefined}
            data-testid="nvr-live-stage"
            onClick={canControlPlayback ? togglePlayback : undefined}
            onKeyDown={canControlPlayback ? (e) => {
              if (e.key === ' ' || e.key === 'Enter') {
                e.preventDefault();
                togglePlayback();
              }
            } : undefined}
          >
            <video
              ref={videoRef}
              className="hg-nvr-video"
              muted
              playsInline
              onPlaying={(event) => {
                if (wantsPlayback.current) setPaused(false);
                else event.currentTarget.pause();
              }}
              onPause={(event) => { if (event.currentTarget.paused) setPaused(true); }}
              onEmptied={() => setPaused(true)}
              onError={() => setPaused(true)}
              data-testid="nvr-live-video"
            />
          </NvrFullscreenStage>

          {statusDetail && playerStatus !== 'playing' && playerStatus !== 'idle' ? (
            <p className="hg-field-hint">{statusDetail}</p>
          ) : null}

          {plan?.fallbackNotice ? (
            <div className="hg-nvr-banner is-info">{plan.fallbackNotice}</div>
          ) : null}

          {wsAudioNotice ? (
            <div className="hg-nvr-banner is-warn">
              <span>{wsAudioNotice}</span>
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                onClick={() => setAudioRetryNonce((n) => n + 1)}
              >
                重新连接音频
              </button>
              {plan?.canUseHlsAac ? (
                <button type="button" className="hg-btn hg-btn-sm" onClick={() => handleSelectAudioMode('hls_aac')}>
                  改用兼容有声（HLS+AAC）
                </button>
              ) : null}
            </div>
          ) : null}

          {errorBanner ? (
            <div className="hg-nvr-banner is-error" role="alert">
              <span>{errorBanner}</span>
              <div className="hg-nvr-banner-actions">
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  onClick={() => {
                    resumePlaybackIntent();
                    setRetryNonce((n) => n + 1);
                  }}
                >
                  重试播放
                </button>
                {plan?.transport === 'flv' ? (
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    onClick={() => {
                      resumePlaybackIntent();
                      handleSelectTransport('hls');
                    }}
                  >
                    切回标准 HLS
                  </button>
                ) : null}
                {plan?.effectiveQuality === 'main' && plan.hasSubStream ? (
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    onClick={() => {
                      resumePlaybackIntent();
                      setQualityPref('sub');
                    }}
                  >
                    切至流畅子码流
                  </button>
                ) : null}
              </div>
            </div>
          ) : null}

          {/* Controls Bar */}
          <div className="hg-nvr-controls-bar">
            <div className="hg-nvr-controls-group">
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                disabled={!canControlPlayback}
                onClick={togglePlayback}
                data-testid="nvr-live-play-toggle-btn"
              >
                <HyperGlassIcon name={displayPaused ? 'play' : 'pause'} size={15} />
                <span>{displayPaused ? '继续直播' : '暂停'}</span>
              </button>
              <button
                type="button"
                className={`hg-btn hg-btn-sm ${!muted ? 'hg-btn-primary' : ''}`}
                disabled={!canToggleAudio}
                aria-pressed={muted}
                onClick={() => setMuted((m) => !m)}
                data-testid="nvr-live-mute-btn"
              >
                <HyperGlassIcon name={muted ? 'volume-off' : 'volume-on'} size={15} />
                <span>
                  {!canToggleAudio ? '无音轨' : muted ? '取消静音' : '静音'}
                </span>
              </button>

              {plan?.hasSubStream ? (
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  onClick={() =>
                    setQualityPref((prev) =>
                      prev === 'main' || (prev === 'auto' && plan.effectiveQuality === 'main')
                        ? 'sub'
                        : 'main',
                    )
                  }
                  data-testid="nvr-live-quality-btn"
                >
                  <span>
                    {plan.effectiveQuality === 'sub' ? '切到高清主码流' : '切到流畅子码流'}
                  </span>
                </button>
              ) : null}

              <button
                type="button"
                className="hg-btn hg-btn-sm"
                disabled={snapshotBusy}
                onClick={() => void handleSnapshot()}
                data-testid="nvr-live-snapshot-btn"
              >
                <HyperGlassIcon name="snapshot" size={15} />
                <span>{snapshotBusy ? '抓拍中…' : '抓拍'}</span>
              </button>
            </div>

            <div className="hg-nvr-controls-group">
              <button
                type="button"
                className={`hg-btn hg-btn-sm ${settingsOpen ? 'hg-btn-primary' : ''}`}
                onClick={() => setSettingsOpen((o) => !o)}
                data-testid="nvr-live-settings-btn"
              >
                <span>传输与音频设置</span>
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                aria-pressed={fs.fullscreen}
                onClick={() => void fs.toggleFullscreen()}
                data-testid="nvr-live-fullscreen-btn"
              >
                <HyperGlassIcon name={fs.fullscreen ? 'fullscreen-exit' : 'fullscreen'} size={15} />
                <span>{fs.fullscreen ? '退出全屏' : '全屏'}</span>
              </button>
            </div>
          </div>

          {settingsOpen ? (
            <div className="hg-nvr-settings-drawer" data-testid="nvr-live-settings-drawer">
              <div className="hg-nvr-setting-item">
                <span className="hg-field-label">开声播放模式</span>
                <div className="hg-nvr-controls-group">
                  <button
                    type="button"
                    className={`hg-btn hg-btn-sm ${plan?.effectiveAudioMode === 'hls_aac' ? 'hg-btn-primary' : ''}`}
                    aria-pressed={plan?.effectiveAudioMode === 'hls_aac'}
                    disabled={!plan?.canUseHlsAac}
                    onClick={() => handleSelectAudioMode('hls_aac')}
                  >
                    兼容有声（HLS + AAC）
                  </button>
                  <button
                    type="button"
                    className={`hg-btn hg-btn-sm ${plan?.effectiveAudioMode === 'ws_audio' ? 'hg-btn-primary' : ''}`}
                    aria-pressed={plan?.effectiveAudioMode === 'ws_audio'}
                    disabled={!plan?.canUseWsAudio}
                    onClick={() => handleSelectAudioMode('ws_audio')}
                  >
                    低开销音频（WS G.711）
                  </button>
                </div>
                {settingsHints.audioHint ? <p className="hg-field-hint">{settingsHints.audioHint}</p> : null}
              </div>

              <div className="hg-nvr-setting-item">
                <span className="hg-field-label">视频流传输协议</span>
                <div className="hg-nvr-controls-group">
                  <button
                    type="button"
                    className={`hg-btn hg-btn-sm ${plan?.transport === 'hls' ? 'hg-btn-primary' : ''}`}
                    aria-pressed={plan?.transport === 'hls'}
                    onClick={() => handleSelectTransport('hls')}
                  >
                    标准（HLS）
                  </button>
                  <button
                    type="button"
                    className={`hg-btn hg-btn-sm ${plan?.transport === 'flv' ? 'hg-btn-primary' : ''}`}
                    aria-pressed={plan?.transport === 'flv'}
                    disabled={!plan?.canSelectFlv}
                    title={settingsHints.transportHint ?? '使用低延迟 HTTP-FLV'}
                    onClick={() => handleSelectTransport('flv')}
                  >
                    低延迟（HTTP-FLV）
                  </button>
                </div>
                {settingsHints.transportHint ? <p className="hg-field-hint">{settingsHints.transportHint}</p> : null}
              </div>
            </div>
          ) : null}
        </div>
      )}
    </div>
  );
};
