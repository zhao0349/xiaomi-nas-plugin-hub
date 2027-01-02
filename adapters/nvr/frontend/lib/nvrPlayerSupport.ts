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

export type HlsCtor = typeof Hls;
export type MpegtsMod = typeof mpegts;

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

export async function loadHlsCtor(): Promise<HlsCtor> {
  if (!cachedHlsCtor) {
    const mod = await import('hls.js');
    cachedHlsCtor = (mod.default ?? mod) as HlsCtor;
  }
  return cachedHlsCtor;
}

export async function loadMpegtsMod(): Promise<MpegtsMod> {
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

export function tryPlayVideo(video: HTMLVideoElement): void {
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
