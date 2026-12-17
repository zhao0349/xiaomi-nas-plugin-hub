import type Hls from 'hls.js';
import type mpegts from 'mpegts.js';

export { NvrMediaSessionManager, type NvrMediaSessionManagerOptions } from './nvrSession';

export type NvrVideoPlayerStatus =
  | 'idle'
  | 'connecting'
  | 'playing'
  | 'buffering'
  | 'reconnecting'
  | 'lagging'
  | 'error';

export type NvrVideoEngineKind = 'hls' | 'flv' | 'mp4';

export interface AttachNvrVideoPlayerOptions {
  video: HTMLVideoElement;
  kind: NvrVideoEngineKind;
  sourceUrl: string;
  isLive: boolean;
  autoPlay?: boolean;
  /** Controlled replay re-reads the current user's intent after an asynchronous reconnect. */
  shouldResume?: () => boolean;
  muted: boolean;
  playbackRate?: number;
  initialSeekSec?: number;
  ensureSession?: (force?: boolean) => Promise<boolean>;
  onStatusChange?: (status: NvrVideoPlayerStatus, detail?: string) => void;
  onLagUpdate?: (lagSec: number | null) => void;
  onEnded?: () => void;
  onMediaError?: (reason: string, suggestFallback: boolean) => void;
  onPlayBlocked?: () => void;
  onUnexpectedPause?: () => void;
}

export interface NvrVideoPlayerHandle {
  destroy: () => void;
  jumpToLiveEdge: () => void;
  seekTo: (seconds: number) => void;
  setPlaybackRate: (rate: number) => void;
  setMuted: (muted: boolean) => void;
}

type HlsCtor = typeof Hls;
type MpegtsMod = typeof mpegts;

/** HLS buffers are measured in media seconds; keep a short wall-clock lead at each speed. */
export function nvrVodBufferPolicy(rate: number) {
  const speed = Math.max(0.5, Math.min(4, rate));
  return {
    backBufferLength: 10,
    maxBufferLength: Math.min(60, Math.ceil(30 * Math.max(1, speed))),
    maxMaxBufferLength: Math.min(90, Math.ceil(60 * Math.max(1, speed))),
  };
}

let cachedHlsCtor: HlsCtor | null = null;
let cachedMpegtsMod: MpegtsMod | null = null;

async function loadHlsCtor(): Promise<HlsCtor> {
  if (!cachedHlsCtor) {
    const mod = await import('hls.js');
    cachedHlsCtor = (mod.default ?? mod) as HlsCtor;
  }
  return cachedHlsCtor;
}

async function loadMpegtsMod(): Promise<MpegtsMod> {
  if (!cachedMpegtsMod) {
    const mod = await import('mpegts.js');
    cachedMpegtsMod = (mod.default ?? mod) as MpegtsMod;
  }
  return cachedMpegtsMod;
}

export function isHlsPlaybackSupported(video?: Pick<HTMLVideoElement, 'canPlayType'> | null): {
  mse: boolean;
  native: boolean;
} {
  let mse = false;
  if (typeof window !== 'undefined') {
    const ms =
      (window as unknown as { MediaSource?: typeof MediaSource; ManagedMediaSource?: typeof MediaSource })
        .ManagedMediaSource ??
      (typeof MediaSource !== 'undefined' ? MediaSource : undefined);
    try {
      mse = Boolean(ms && typeof ms.isTypeSupported === 'function' && ms.isTypeSupported('video/mp4; codecs="avc1.42E01E"'));
    } catch {
      mse = false;
    }
  }
  let native = false;
  if (video && typeof video.canPlayType === 'function') {
    const can = video.canPlayType('application/vnd.apple.mpegurl');
    native = can === 'probably' || can === 'maybe';
  }
  return { mse, native };
}

export function isFlvPlaybackSupported(): boolean {
  if (typeof window === 'undefined' || typeof MediaSource === 'undefined') {
    return false;
  }
  try {
    return (
      typeof MediaSource.isTypeSupported === 'function' &&
      MediaSource.isTypeSupported('video/mp4; codecs="avc1.42E01E"')
    );
  } catch {
    return false;
  }
}

export function buildFlvMediaDataSource(sourceUrl: string) {
  return {
    type: 'flv' as const,
    isLive: true,
    hasAudio: false,
    hasVideo: true,
    url: sourceUrl,
    withCredentials: true,
  };
}

function tryPlayVideo(video: HTMLVideoElement): void {
  try {
    const p = video.play();
    if (p && typeof p.catch === 'function') {
      p.catch(() => {
        // Autoplay restriction or immediate teardown; UI keeps explicit play control
      });
    }
  } catch {
    // Ignore synchronous play errors on torn-down media element
  }
}

export function computeLiveEdgeLagSeconds(video: Pick<HTMLMediaElement, 'buffered' | 'currentTime'>): number | null {
  try {
    if (!video.buffered || video.buffered.length === 0) {
      return null;
    }
    const end = video.buffered.end(video.buffered.length - 1);
    if (!Number.isFinite(end) || !Number.isFinite(video.currentTime)) {
      return null;
    }
    return Math.max(0, end - video.currentTime);
  } catch {
    return null;
  }
}

function dataUrlToBlob(dataUrl: string): Blob | null {
  const comma = dataUrl.indexOf(',');
  if (comma < 0) {
    return null;
  }
  const header = dataUrl.slice(0, comma);
  const body = dataUrl.slice(comma + 1);
  const mimeMatch = header.match(/^data:([^;]+);base64$/i);
  if (!mimeMatch || typeof atob !== 'function') {
    return null;
  }
  const bin = atob(body);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i += 1) {
    bytes[i] = bin.charCodeAt(i);
  }
  return new Blob([bytes], { type: mimeMatch[1] || 'image/png' });
}

export async function captureVideoFramePngBlob(
  video: HTMLVideoElement | null,
  filenameBase: string,
  docOverride?: Document | null,
): Promise<{ ok: boolean; error: string | null; filename: string; blob: Blob | null }> {
  if (!video || video.videoWidth <= 0 || video.videoHeight <= 0) {
    return { ok: false, error: '当前画面尚未就绪，无法抓拍', filename: '', blob: null };
  }
  const doc = docOverride ?? (typeof document !== 'undefined' ? document : null);
  if (!doc || typeof doc.createElement !== 'function') {
    return { ok: false, error: '当前环境不支持画布抓拍', filename: '', blob: null };
  }
  const canvas = doc.createElement('canvas');
  canvas.width = video.videoWidth;
  canvas.height = video.videoHeight;
  const ctx = canvas.getContext('2d');
  if (!ctx) {
    return { ok: false, error: '无法创建抓拍画布上下文', filename: '', blob: null };
  }
  const safeName =
    `${String(filenameBase || 'snapshot').replace(/[^A-Za-z0-9_.-]+/g, '_')}-${Date.now()}.png`;
  try {
    ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
    let blob: Blob | null = null;
    if (typeof canvas.toBlob === 'function') {
      blob = await new Promise<Blob | null>((resolve) => {
        canvas.toBlob((res) => resolve(res), 'image/png');
      });
    }
    if (!blob) {
      blob = dataUrlToBlob(canvas.toDataURL('image/png'));
    }
    if (!blob) {
      return { ok: false, error: '无法编码抓拍图像', filename: '', blob: null };
    }
    return { ok: true, error: null, filename: safeName, blob };
  } catch (err) {
    return {
      ok: false,
      error: err instanceof Error && err.message ? err.message : '抓拍失败（可能受媒体跨域或解码状态限制）',
      filename: '',
      blob: null,
    };
  }
}

export function captureVideoFramePng(
  video: HTMLVideoElement | null,
  filenameBase: string,
  docOverride?: Document | null,
): { ok: boolean; error: string | null; filename: string } {
  if (!video || video.videoWidth <= 0 || video.videoHeight <= 0) {
    return { ok: false, error: '当前画面尚未就绪，无法抓拍', filename: '' };
  }
  const doc = docOverride ?? (typeof document !== 'undefined' ? document : null);
  if (!doc || typeof doc.createElement !== 'function') {
    return { ok: false, error: '当前环境不支持画布抓拍', filename: '' };
  }
  const canvas = doc.createElement('canvas');
  canvas.width = video.videoWidth;
  canvas.height = video.videoHeight;
  const ctx = canvas.getContext('2d');
  if (!ctx) {
    return { ok: false, error: '无法创建抓拍画布上下文', filename: '' };
  }
  const safeName =
    `${String(filenameBase || 'snapshot').replace(/[^A-Za-z0-9_.-]+/g, '_')}-${Date.now()}.png`;
  try {
    ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
    const dataUrl = canvas.toDataURL('image/png');
    const anchor = doc.createElement('a');
    anchor.href = dataUrl;
    anchor.download = safeName;
    anchor.style.display = 'none';
    const host = doc.body ?? doc.documentElement;
    if (!host || typeof host.appendChild !== 'function') {
      return { ok: false, error: '无法触发抓拍图片保存', filename: '' };
    }
    host.appendChild(anchor);
    try {
      anchor.click();
    } finally {
      if (typeof anchor.remove === 'function') {
        anchor.remove();
      } else if (typeof host.removeChild === 'function') {
        host.removeChild(anchor);
      }
    }
    return { ok: true, error: null, filename: safeName };
  } catch (err) {
    return {
      ok: false,
      error: err instanceof Error && err.message ? err.message : '抓拍失败（可能受媒体跨域或解码状态限制）',
      filename: '',
    };
  }
}

export function attachNvrVideoPlayer(options: AttachNvrVideoPlayerOptions): NvrVideoPlayerHandle {
  const {
    video,
    kind,
    sourceUrl,
    isLive,
    muted,
    playbackRate = 1,
    initialSeekSec,
    ensureSession,
    onStatusChange,
    onLagUpdate,
    onEnded,
    onMediaError,
    onPlayBlocked,
    onUnexpectedPause,
  } = options;

  let destroyed = false;
  let hlsInstance: Hls | null = null;
  let flvPlayer: ReturnType<MpegtsMod['createPlayer']> | null = null;
  let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  let lagTimer: ReturnType<typeof setInterval> | null = null;
  let vodWatchdogTimer: ReturnType<typeof setInterval> | null = null;
  let playRetryTimer: ReturnType<typeof setTimeout> | null = null;
  let pauseCheckTimer: ReturnType<typeof setTimeout> | null = null;
  let authRetryTimer: ReturnType<typeof setTimeout> | null = null;
  let authRetried = false;
  let authRetryCount = 0;
  let mediaRecoveryUsed = false;
  let mediaRecoveryCount = 0;
  let recoveringMedia = false;
  let recoveringUntilMs = 0;
  let networkRetries = 0;
  let pendingSeekSec = initialSeekSec;
  let desiredPlaybackRate = playbackRate;
  let wentOffline = false;
  let wantsPlay = options.autoPlay ?? true;
  let playStarted = false;
  let endedEmitted = false;
  let playAttemptSeq = 0;
  let lastWatchdogTime = -1;
  let stalledTicks = 0;
  let progressTicks = 0;
  let stallNudges = 0;
  let lastUnexpectedResumeMs = -Infinity;
  const shouldPlay = () => options.shouldResume?.() ?? wantsPlay;
  const startPosition = () => isLive ? -1 : pendingSeekSec ?? video.currentTime;
  let nativeRetrying = false;
  let authRefresh: Promise<boolean> | null = null;
  let currentStatus: NvrVideoPlayerStatus = 'idle';

  const emitStatus = (status: NvrVideoPlayerStatus, detail?: string) => {
    currentStatus = status;
    if (!destroyed) {
      onStatusChange?.(status, detail);
    }
  };

  video.muted = muted;
  video.playsInline = true;
  if (!isLive) {
    video.playbackRate = desiredPlaybackRate;
  }

  const clearPlayRetryTimer = () => {
    if (playRetryTimer !== null) {
      clearTimeout(playRetryTimer);
      playRetryTimer = null;
    }
  };

  const clearPauseCheckTimer = () => {
    if (pauseCheckTimer !== null) {
      clearTimeout(pauseCheckTimer);
      pauseCheckTimer = null;
    }
  };

  const clearTimers = () => {
    if (reconnectTimer !== null) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    if (authRetryTimer !== null) {
      clearTimeout(authRetryTimer);
      authRetryTimer = null;
    }
    clearPlayRetryTimer();
    clearPauseCheckTimer();
    if (lagTimer !== null) {
      clearInterval(lagTimer);
      lagTimer = null;
    }
    if (vodWatchdogTimer !== null) {
      clearInterval(vodWatchdogTimer);
      vodWatchdogTimer = null;
    }
  };

  const requestPlay = (abortRetriesLeft = 3, otherRetriesLeft = 1): void => {
    if (destroyed || !shouldPlay() || video.ended) {
      return;
    }
    const seq = ++playAttemptSeq;
    const handleRejection = (err: unknown) => {
      if (destroyed || seq !== playAttemptSeq || !shouldPlay() || video.ended || !video.paused) {
        return;
      }
      const name = err instanceof Error
        ? err.name
        : (typeof err === 'object' && err !== null && 'name' in err ? String((err as { name?: unknown }).name) : '');
      if (name === 'NotAllowedError') {
        emitStatus('idle');
        onPlayBlocked?.();
        return;
      }
      if (name === 'AbortError' && abortRetriesLeft > 0) {
        clearPlayRetryTimer();
        playRetryTimer = setTimeout(() => {
          playRetryTimer = null;
          if (!destroyed && seq === playAttemptSeq && shouldPlay() && video.paused && !video.ended) {
            requestPlay(abortRetriesLeft - 1, otherRetriesLeft);
          }
        }, 150);
        return;
      }
      if (otherRetriesLeft > 0) {
        clearPlayRetryTimer();
        playRetryTimer = setTimeout(() => {
          playRetryTimer = null;
          if (!destroyed && seq === playAttemptSeq && shouldPlay() && video.paused && !video.ended) {
            requestPlay(abortRetriesLeft, otherRetriesLeft - 1);
          }
        }, 250);
        return;
      }
      emitStatus('idle');
      (onUnexpectedPause ?? onPlayBlocked)?.();
    };
    try {
      const p = video.play();
      if (p && typeof p.then === 'function') {
        p.then(
          () => {
            if (!destroyed && seq === playAttemptSeq) {
              clearPlayRetryTimer();
            }
          },
          (err) => handleRejection(err),
        );
      }
    } catch (err) {
      handleRejection(err);
    }
  };

  const handlePlay = () => {
    playStarted = true;
    wantsPlay = true;
    endedEmitted = false;
    clearPauseCheckTimer();
  };

  const handlePause = () => {
    // A source reload or a failed first frame can leave the video paused by itself.
    if (playStarted && video.paused && !video.error) wantsPlay = false;
    if (
      destroyed ||
      isLive ||
      !video.paused ||
      video.ended ||
      video.error ||
      (recoveringMedia && Date.now() < recoveringUntilMs) ||
      !options.shouldResume?.()
    ) {
      return;
    }
    clearPauseCheckTimer();
    pauseCheckTimer = setTimeout(() => {
      pauseCheckTimer = null;
      if (
        destroyed ||
        !options.shouldResume?.() ||
        !video.paused ||
        video.ended ||
        video.error ||
        (recoveringMedia && Date.now() < recoveringUntilMs)
      ) {
        return;
      }
      const now = Date.now();
      if (video.readyState >= 2 && now - lastUnexpectedResumeMs > 2000) {
        lastUnexpectedResumeMs = now;
        requestPlay(0, 0);
        return;
      }
      emitStatus('idle');
      options.onUnexpectedPause?.();
    }, 180);
  };

  const applyInitialSeek = () => {
    if (!isLive && typeof pendingSeekSec === 'number' && pendingSeekSec >= 0 && Number.isFinite(pendingSeekSec)) {
      try {
        video.currentTime = pendingSeekSec;
        pendingSeekSec = undefined;
      } catch {
        // Ignore seek before metadata is loaded; retry on loadedmetadata
      }
    }
  };

  const handlePlaying = () => {
    handlePlay();
    networkRetries = 0;
    authRetryCount = 0;
    recoveringMedia = false;
    recoveringUntilMs = 0;
    stalledTicks = 0;
    if (reconnectTimer !== null) { clearTimeout(reconnectTimer); reconnectTimer = null; }
    if (!hlsInstance) authRetried = false;
    const lag = isLive ? computeLiveEdgeLagSeconds(video) : null;
    if (isLive) {
      onLagUpdate?.(lag);
    }
    emitStatus(isLive && lag !== null && lag > 8 ? 'lagging' : 'playing');
  };

  const handleWaiting = () => {
    if (!destroyed && !video.paused && !video.ended) {
      emitStatus('buffering', isLive ? undefined : '正在缓冲录像…');
    }
  };

  const handleStalled = () => {
    if (!destroyed && !video.paused && !video.ended) {
      emitStatus('buffering', isLive ? undefined : '正在缓冲录像…');
    }
  };

  const handleCanPlay = () => {
    if (destroyed || isLive) return;
    if (recoveringMedia) {
      recoveringMedia = false;
      recoveringUntilMs = 0;
    }
    if (shouldPlay() && video.paused && !video.ended) {
      requestPlay();
    }
  };

  const handleLoadedMetadata = () => {
    applyInitialSeek();
    if (!isLive) {
      video.playbackRate = desiredPlaybackRate;
    }
  };

  const handleVideoEnded = () => {
    if (!destroyed && !endedEmitted) {
      endedEmitted = true;
      onEnded?.();
    }
  };

  const handleNativeMediaError = async () => {
    if (destroyed) {
      return;
    }
    if ((kind === 'hls' && hlsInstance) || (kind === 'flv' && flvPlayer)) {
      return;
    }
    if (nativeRetrying) return;
    if (!authRetried && ensureSession) {
      authRetried = true;
      nativeRetrying = true;
      if (!isLive && video.currentTime > 0) pendingSeekSec = video.currentTime;
      emitStatus('reconnecting', '正在刷新媒体访问会话...');
      const ok = await ensureSession(true).catch(() => false);
      nativeRetrying = false;
      if (ok && !destroyed) {
        const sep = sourceUrl.includes('?') ? '&' : '?';
        playStarted = false;
        video.src = `${sourceUrl}${sep}_r=${Date.now()}`;
        video.load();
        if (shouldPlay()) requestPlay();
        return;
      }
    }
    emitStatus('error', '视频加载或解码失败');
    onMediaError?.('录像或流媒体无法在当前浏览器解码播放，可尝试切换播放方式或直接下载', true);
  };

  video.addEventListener('play', handlePlay);
  video.addEventListener('pause', handlePause);
  video.addEventListener('playing', handlePlaying);
  video.addEventListener('waiting', handleWaiting);
  video.addEventListener('stalled', handleStalled);
  video.addEventListener('canplay', handleCanPlay);
  video.addEventListener('loadedmetadata', handleLoadedMetadata);
  video.addEventListener('ended', handleVideoEnded);
  video.addEventListener('error', handleNativeMediaError);

  if (isLive) {
    lagTimer = setInterval(() => {
      if (destroyed) {
        return;
      }
      const lag = computeLiveEdgeLagSeconds(video);
      onLagUpdate?.(lag);
      if (lag !== null && lag > 8 && !video.paused && !video.ended) {
        emitStatus('lagging');
      }
    }, 1000);
  } else if (options.shouldResume || options.onEnded) {
    vodWatchdogTimer = setInterval(() => {
      if (
        destroyed ||
        !shouldPlay() ||
        video.paused ||
        video.ended ||
        video.error ||
        (recoveringMedia && Date.now() < recoveringUntilMs)
      ) {
        stalledTicks = 0;
        lastWatchdogTime = Number.isFinite(video.currentTime) ? video.currentTime : -1;
        return;
      }
      const nowTime = video.currentTime;
      if (!Number.isFinite(nowTime)) return;
      if (lastWatchdogTime >= 0 && Math.abs(nowTime - lastWatchdogTime) >= 0.05) {
        lastWatchdogTime = nowTime;
        stalledTicks = 0;
        stallNudges = 0;
        if (currentStatus !== 'playing') {
          emitStatus('playing');
        }
        progressTicks += 1;
        if (progressTicks >= 10) {
          progressTicks = 0;
          mediaRecoveryCount = 0;
        }
        return;
      }
      lastWatchdogTime = nowTime;
      stalledTicks += 1;
      progressTicks = 0;
      if (stalledTicks === 2) {
        emitStatus('buffering', '正在缓冲录像…');
        return;
      }
      if (stalledTicks < 3) return;
      if (Number.isFinite(video.duration) && video.duration > 0 && video.duration - nowTime <= 0.6) {
        handleVideoEnded();
        return;
      }
      if (video.buffered && video.buffered.length > 0 && stallNudges < 6) {
        for (let i = 0; i < video.buffered.length; i += 1) {
          const bStart = video.buffered.start(i);
          const bEnd = video.buffered.end(i);
          if (bStart > nowTime + 0.02 && bStart - nowTime <= 3.0 && bEnd - bStart > 0.1) {
            try {
              video.currentTime = bStart + 0.05;
              stalledTicks = 0;
              stallNudges += 1;
              emitStatus('buffering', '已跳过画面空洞，正在继续播放…');
              requestPlay();
              return;
            } catch {
              // Ignore seek failure
            }
          }
        }
      }
      if (stalledTicks === 4 && hlsInstance) {
        emitStatus('reconnecting', '网络波动，正在重新加载缓冲…');
        hlsInstance.startLoad(nowTime);
        return;
      }
      if (stalledTicks === 8 && hlsInstance && mediaRecoveryCount < 2) {
        mediaRecoveryCount += 1;
        if (nowTime > 0) pendingSeekSec = nowTime;
        recoveringMedia = true;
        recoveringUntilMs = Date.now() + 2500;
        emitStatus('reconnecting', '播放停滞，正在恢复媒体解码…');
        hlsInstance.recoverMediaError();
        return;
      }
      if (stalledTicks >= 15) {
        stalledTicks = 0;
        emitStatus('idle');
        (onUnexpectedPause ?? onPlayBlocked)?.();
      }
    }, 1000);
  }

  const cleanupEngine = () => {
    if (hlsInstance) {
      try {
        hlsInstance.destroy();
      } catch {
        // Ignore teardown error
      }
      hlsInstance = null;
    }
    if (flvPlayer) {
      try {
        flvPlayer.pause();
        flvPlayer.unload();
        flvPlayer.detachMediaElement();
        flvPlayer.destroy();
      } catch {
        // Ignore teardown error
      }
      flvPlayer = null;
    }
  };

  const startPlayback = async () => {
    if (destroyed) {
      return;
    }
    playStarted = false;
    endedEmitted = false;
    recoveringMedia = false;
    recoveringUntilMs = 0;
    stalledTicks = 0;
    lastWatchdogTime = -1;
    cleanupEngine();
    emitStatus('connecting', isLive ? undefined : '正在加载录像…');

    if (kind === 'hls') {
      const support = isHlsPlaybackSupported(video);
      if (support.mse || typeof window !== 'undefined') {
        try {
          const HlsCtor = await loadHlsCtor();
          if (destroyed) {
            return;
          }
          if (typeof HlsCtor?.isSupported === 'function' && HlsCtor.isSupported()) {
            const hls = new HlsCtor({
              enableWorker: false,
              lowLatencyMode: false,
              ...(isLive ? { backBufferLength: 15, maxBufferLength: 12, maxMaxBufferLength: 20 }
                : {
                  ...nvrVodBufferPolicy(desiredPlaybackRate),
                  startPosition: pendingSeekSec ?? -1,
                  maxBufferHole: 0.5,
                  nudgeOffset: 0.2,
                  nudgeMaxRetry: 8,
                  maxFragLookUpTolerance: 0.25,
                  fragLoadPolicy: {
                    default: {
                      maxTimeToFirstByteMs: 25_000,
                      maxLoadTimeMs: 120_000,
                      timeoutRetry: { maxNumRetry: 6, retryDelayMs: 600, maxRetryDelayMs: 6000 },
                      errorRetry: { maxNumRetry: 6, retryDelayMs: 800, maxRetryDelayMs: 8000 },
                    },
                  },
                  manifestLoadPolicy: {
                    default: {
                      maxTimeToFirstByteMs: 15_000,
                      maxLoadTimeMs: 25_000,
                      timeoutRetry: { maxNumRetry: 3, retryDelayMs: 500, maxRetryDelayMs: 4000 },
                      errorRetry: { maxNumRetry: 3, retryDelayMs: 600, maxRetryDelayMs: 4000 },
                    },
                  },
                }),
              ...(isLive ? { liveSyncDurationCount: 2, liveMaxLatencyDurationCount: 5 } : {}),
              xhrSetup(xhr) {
                xhr.withCredentials = true;
              },
            });
            hlsInstance = hls;
            hls.on(HlsCtor.Events.MEDIA_ATTACHED, () => {
              if (destroyed) return;
              if (!isLive) {
                video.playbackRate = desiredPlaybackRate;
              }
              if (recoveringMedia && shouldPlay() && video.paused && !video.ended) {
                requestPlay();
              }
            });
            hls.on(HlsCtor.Events.MANIFEST_PARSED, () => {
              if (destroyed) {
                return;
              }
              if (!isLive) {
                video.playbackRate = desiredPlaybackRate;
              }
              if (shouldPlay()) requestPlay();
            });
            hls.on(HlsCtor.Events.FRAG_LOADED, () => {
              authRetried = false;
              authRetryCount = 0;
            });
            hls.on(HlsCtor.Events.ERROR, async (_evt, data) => {
              if (destroyed) {
                return;
              }
              const httpCode = data?.response?.code;
              const retryLoad = () => {
                if (destroyed || hlsInstance !== hls) return;
                if (data.details === HlsCtor.ErrorDetails.MANIFEST_LOAD_ERROR ||
                    data.details === HlsCtor.ErrorDetails.MANIFEST_LOAD_TIMEOUT) {
                  if (!isLive && video.currentTime > 0) pendingSeekSec = video.currentTime;
                  playStarted = false;
                  hls.loadSource(sourceUrl);
                } else {
                  hls.startLoad(startPosition());
                }
              };
              if ((httpCode === 401 || httpCode === 403) && ensureSession) {
                if (!authRefresh) {
                  if (authRetryCount >= 2) {
                    recoveringMedia = false;
                    recoveringUntilMs = 0;
                    emitStatus('error', '媒体访问会话已失效');
                    cleanupEngine();
                    onMediaError?.('未能恢复媒体授权，请重新进入工作台后重试', false);
                    return;
                  }
                  authRetryCount += 1;
                  authRetried = true;
                  emitStatus('reconnecting', '正在续期媒体播放凭据...');
                  authRefresh = ensureSession(true).catch(() => false);
                }
                const pending = authRefresh;
                const ok = pending ? await pending : false;
                if (destroyed || hlsInstance !== hls) return;
                if (ok) {
                  if (authRefresh === pending) {
                    authRefresh = null;
                    const delayMs = authRetryCount === 1 ? 250 : 800;
                    if (authRetryTimer !== null) clearTimeout(authRetryTimer);
                    authRetryTimer = setTimeout(() => {
                      authRetryTimer = null;
                      retryLoad();
                    }, delayMs);
                  }
                  return;
                }
                authRefresh = null;
                recoveringMedia = false;
                recoveringUntilMs = 0;
                emitStatus('error', '媒体访问会话已失效');
                cleanupEngine();
                onMediaError?.('未能恢复媒体授权，请重新进入工作台后重试', false);
                return;
              }
              if (!data.fatal) {
                if (!isLive) {
                  if (
                    data.details === HlsCtor.ErrorDetails.BUFFER_STALLED_ERROR ||
                    data.details === HlsCtor.ErrorDetails.BUFFER_NUDGE_ON_STALL
                  ) {
                    emitStatus('buffering', '正在缓冲录像…');
                  } else if (
                    (data.details === HlsCtor.ErrorDetails.FRAG_LOAD_ERROR ||
                      data.details === HlsCtor.ErrorDetails.FRAG_LOAD_TIMEOUT) &&
                    shouldPlay()
                  ) {
                    emitStatus('reconnecting', '网络波动，正在重试加载…');
                  }
                }
                return;
              }
              const maxNetworkRetries = isLive ? 2 : 4;
              if (data.type === HlsCtor.ErrorTypes.NETWORK_ERROR && reconnectTimer !== null) return;
              if (data.type === HlsCtor.ErrorTypes.NETWORK_ERROR && networkRetries < maxNetworkRetries) {
                networkRetries += 1;
                const delayMs = [600, 1500, 2500, 4000][networkRetries - 1] ?? 4000;
                emitStatus('reconnecting', `网络波动，正在第 ${networkRetries} 次重连...`);
                reconnectTimer = setTimeout(() => { reconnectTimer = null; retryLoad(); }, delayMs);
                return;
              }
              const canRecoverMedia = isLive ? !mediaRecoveryUsed : mediaRecoveryCount < 2;
              if (data.type === HlsCtor.ErrorTypes.MEDIA_ERROR && canRecoverMedia) {
                mediaRecoveryUsed = true;
                mediaRecoveryCount += 1;
                if (!isLive && video.currentTime > 0) pendingSeekSec = video.currentTime;
                recoveringMedia = true;
                recoveringUntilMs = Date.now() + 2500;
                emitStatus('reconnecting', '尝试恢复媒体解码...');
                hls.recoverMediaError();
                return;
              }
              recoveringMedia = false;
              recoveringUntilMs = 0;
              emitStatus('error', '视频流连接或解码失败');
              cleanupEngine();
              onMediaError?.(
                data.type === HlsCtor.ErrorTypes.MEDIA_ERROR
                  ? '当前浏览器无法解码该视频/音频编码（如 HEVC 或转码分段）'
                  : '媒体流请求失败（请检查摄像机推流或存储状态）',
                true,
              );
            });
            hls.loadSource(sourceUrl);
            hls.attachMedia(video);
            return;
          }
        } catch (err) {
          if (destroyed) {
            return;
          }
          if (!support.native) {
            emitStatus('error', '加载 HLS 播放组件失败');
            onMediaError?.(err instanceof Error ? err.message : '加载 HLS 播放组件失败', true);
            return;
          }
        }
      }
      if (support.native) {
        video.src = sourceUrl;
        video.load();
        if (shouldPlay()) requestPlay();
        return;
      }
      emitStatus('error', '当前浏览器不支持 HLS MSE 播放');
      onMediaError?.('当前浏览器不支持 HLS 播放组件', true);
      return;
    }

    if (kind === 'flv') {
      try {
        const mpegtsMod = await loadMpegtsMod();
        if (destroyed) {
          return;
        }
        if (typeof mpegtsMod?.isSupported !== 'function' || !mpegtsMod.isSupported()) {
          emitStatus('error', '当前浏览器不支持 HTTP-FLV 播放');
          onMediaError?.('当前环境不支持 HTTP-FLV MSE，已可切换回标准 HLS', true);
          return;
        }
        const player = mpegtsMod.createPlayer(
          buildFlvMediaDataSource(sourceUrl),
          {
            enableWorker: false,
            enableStashBuffer: false,
            stashInitialSize: 64,
            liveBufferLatencyChasing: true,
            liveBufferLatencyMaxLatency: 2.2,
            liveBufferLatencyMinRemain: 0.5,
            autoCleanupSourceBuffer: true,
            autoCleanupMaxBackwardDuration: 20,
            autoCleanupMinBackwardDuration: 8,
          },
        );
        flvPlayer = player;
        player.on(
          mpegtsMod.Events.ERROR,
          async (errorType: string, errorDetail: string, info?: { code?: number }) => {
            if (destroyed) {
              return;
            }
            const statusCode = info?.code;
            if ((statusCode === 401 || statusCode === 403) && !authRetried && ensureSession) {
              authRetried = true;
              emitStatus('reconnecting', '正在续期媒体播放凭据...');
              const ok = await ensureSession(true).catch(() => false);
              if (ok && !destroyed) {
                void startPlayback();
                return;
              }
            }
            if (errorType === mpegtsMod.ErrorTypes.NETWORK_ERROR && reconnectTimer !== null) return;
            if (errorType === mpegtsMod.ErrorTypes.NETWORK_ERROR && networkRetries < 2) {
              networkRetries += 1;
              const delayMs = networkRetries === 1 ? 600 : 1500;
              emitStatus('reconnecting', `低延迟流正在第 ${networkRetries} 次重连...`);
              reconnectTimer = setTimeout(() => {
                reconnectTimer = null;
                if (!destroyed) {
                  void startPlayback();
                }
              }, delayMs);
              return;
            }
            emitStatus('error', `FLV 播放异常（${errorDetail || errorType}）`);
            cleanupEngine();
            onMediaError?.('低延迟 HTTP-FLV 连接失败，建议切换回标准 HLS 协议', true);
          },
        );
        player.attachMediaElement(video);
        player.load();
        if (!shouldPlay()) return;
        try {
          const res = player.play();
          if (res && typeof (res as Promise<void>).catch === 'function') {
            (res as Promise<void>).catch(() => {});
          }
        } catch {
          // Ignore autoplay rejection
        }
      } catch (err) {
        if (!destroyed) {
          emitStatus('error', '加载 FLV 播放组件失败');
          onMediaError?.(err instanceof Error ? err.message : '加载 HTTP-FLV 组件失败', true);
        }
      }
      return;
    }

    // Standard MP4 Range playback for historical clips
    video.src = sourceUrl;
    video.load();
    if (shouldPlay()) requestPlay();
  };

  const handleOffline = () => {
    if (destroyed) return;
    wentOffline = true;
    emitStatus('reconnecting', '网络已断开，等待恢复…');
  };
  const handleOnline = async () => {
    if (destroyed || !wentOffline) return;
    wentOffline = false;
    const ok = ensureSession ? await ensureSession(false).catch(() => false) : true;
    if (destroyed) return;
    if (!ok) { emitStatus('error'); onMediaError?.('网络已恢复，但媒体授权失败，请重试', false); return; }
    networkRetries = 0;
    authRetried = false;
    authRetryCount = 0;
    if (hlsInstance) {
      hlsInstance.startLoad(startPosition());
      if (shouldPlay()) requestPlay();
    } else {
      if (!isLive && video.currentTime > 0) pendingSeekSec = video.currentTime;
      await startPlayback();
    }
  };
  if (typeof window !== 'undefined') {
    window.addEventListener('offline', handleOffline);
    window.addEventListener('online', handleOnline);
  }
  void startPlayback();

  return {
    destroy() {
      if (destroyed) {
        return;
      }
      destroyed = true;
      clearTimers();
      if (typeof window !== 'undefined') {
        window.removeEventListener('offline', handleOffline);
        window.removeEventListener('online', handleOnline);
      }
      video.removeEventListener('play', handlePlay);
      video.removeEventListener('pause', handlePause);
      video.removeEventListener('playing', handlePlaying);
      video.removeEventListener('waiting', handleWaiting);
      video.removeEventListener('stalled', handleStalled);
      video.removeEventListener('canplay', handleCanPlay);
      video.removeEventListener('loadedmetadata', handleLoadedMetadata);
      video.removeEventListener('ended', handleVideoEnded);
      video.removeEventListener('error', handleNativeMediaError);
      cleanupEngine();
      try {
        video.pause();
        video.removeAttribute('src');
        video.load();
      } catch {
        // Ignore cleanup errors on unmounted element
      }
      onLagUpdate?.(null);
      onStatusChange?.('idle');
    },
    jumpToLiveEdge() {
      if (destroyed || !isLive || !video.buffered || video.buffered.length === 0) {
        return;
      }
      try {
        const edge = video.buffered.end(video.buffered.length - 1);
        if (Number.isFinite(edge) && edge > 0.5) {
          video.currentTime = Math.max(0, edge - 0.4);
          onLagUpdate?.(0.4);
          emitStatus('playing');
          tryPlayVideo(video);
        }
      } catch {
        // Ignore seek error
      }
    },
    seekTo(seconds: number) {
      if (destroyed || isLive) return;
      pendingSeekSec = seconds;
      endedEmitted = false;
      stalledTicks = 0;
      lastWatchdogTime = -1;
      if (video.readyState >= 1) applyInitialSeek();
    },
    setPlaybackRate(rate: number) {
      if (!destroyed && !isLive && Number.isFinite(rate) && rate > 0) {
        desiredPlaybackRate = rate;
        video.playbackRate = rate;
        if (hlsInstance) Object.assign(hlsInstance.config, nvrVodBufferPolicy(rate));
      }
    },
    setMuted(nextMuted: boolean) {
      if (!destroyed) {
        video.muted = nextMuted;
      }
    },
  };
}
