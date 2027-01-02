import type {
  AttachNvrVideoPlayerOptions,
  NvrVideoPlayerHandle,
  NvrVideoPlayerStatus,
} from '../../../adapters/nvr/frontend/lib/nvrPlayer';

export { NvrMediaSessionManager, type NvrMediaSessionManagerOptions } from '../../../adapters/nvr/frontend/lib/nvrSession';
export type {
  AttachNvrVideoPlayerOptions,
  NvrVideoEngineKind,
  NvrVideoPlayerHandle,
  NvrVideoPlayerStatus,
} from '../../../adapters/nvr/frontend/lib/nvrPlayer';

const ACTIVE_CANVAS_BY_VIDEO = new WeakMap<HTMLVideoElement, HTMLCanvasElement>();

export function nvrVodBufferPolicy(rate: number) {
  const speed = Math.max(0.5, Math.min(4, rate));
  return {
    backBufferLength: 10,
    maxBufferLength: Math.min(60, Math.ceil(30 * Math.max(1, speed))),
    maxMaxBufferLength: Math.min(90, Math.ceil(60 * Math.max(1, speed))),
  };
}

export function isHlsPlaybackSupported(): { mse: boolean; native: boolean } {
  return { mse: true, native: true };
}

export function isFlvPlaybackSupported(): boolean {
  return true;
}

function resolveCameraLabel(sourceUrl: string, isLive: boolean): { title: string; quality: string } {
  try {
    const parsed = new URL(sourceUrl, 'https://demo.local');
    const path = decodeURIComponent(parsed.pathname);
    const quality = parsed.searchParams.get('quality') === 'sub' ? '子码流 640×360' : '主码流 2560×1440';
    if (path.includes('cam-entrance')) return { title: '玄关门口 · RTSP 通道 01', quality };
    if (path.includes('cam-living')) return { title: '客厅全景 · RTSP 通道 02', quality };
    if (path.includes('cam-yard')) return { title: '车库北院 · RTSP 通道 03', quality };
    const camParam = parsed.searchParams.get('cameraId');
    if (camParam) return { title: `${camParam} · 模拟通道`, quality };
  } catch {
    // Ignore malformed URLs in synthetic fallback
  }
  return {
    title: isLive ? 'MiBeeNvr 实时演示画面' : 'MiBeeNvr 历史录像回放',
    quality: isLive ? '主码流 2560×1440' : 'H.264 + AAC',
  };
}

function drawNvrFrame(
  ctx: CanvasRenderingContext2D,
  w: number,
  h: number,
  frameIndex: number,
  info: { title: string; quality: string },
  isLive: boolean,
  vodSec: number,
): void {
  const grad = ctx.createLinearGradient(0, 0, w, h);
  grad.addColorStop(0, '#0b1424');
  grad.addColorStop(0.55, '#111e33');
  grad.addColorStop(1, '#09111d');
  ctx.fillStyle = grad;
  ctx.fillRect(0, 0, w, h);

  // Subtle architectural surveillance grid
  ctx.strokeStyle = 'rgba(148, 184, 232, 0.08)';
  ctx.lineWidth = 1;
  for (let x = 48; x < w; x += 48) {
    ctx.beginPath();
    ctx.moveTo(x, 0);
    ctx.lineTo(x, h);
    ctx.stroke();
  }
  for (let y = 48; y < h; y += 48) {
    ctx.beginPath();
    ctx.moveTo(0, y);
    ctx.lineTo(w, y);
    ctx.stroke();
  }

  // Simulated yard / entryway perspective floor & moving detection pulse
  ctx.fillStyle = 'rgba(30, 58, 95, 0.24)';
  ctx.beginPath();
  ctx.moveTo(0, h * 0.72);
  ctx.lineTo(w, h * 0.62);
  ctx.lineTo(w, h);
  ctx.lineTo(0, h);
  ctx.closePath();
  ctx.fill();

  const phase = (frameIndex * 0.045) % (Math.PI * 2);
  const sweepX = w * (0.2 + 0.6 * ((Math.sin(phase) + 1) / 2));
  const sweepY = h * (0.48 + 0.08 * Math.cos(phase * 1.5));
  const radial = ctx.createRadialGradient(sweepX, sweepY, 8, sweepX, sweepY, 120);
  radial.addColorStop(0, isLive ? 'rgba(56, 189, 248, 0.36)' : 'rgba(99, 102, 241, 0.36)');
  radial.addColorStop(1, 'rgba(56, 189, 248, 0)');
  ctx.fillStyle = radial;
  ctx.fillRect(0, 0, w, h);

  // Tracking target reticle
  ctx.strokeStyle = isLive ? 'rgba(56, 189, 248, 0.7)' : 'rgba(129, 140, 248, 0.75)';
  ctx.lineWidth = 1.5;
  ctx.strokeRect(sweepX - 36, sweepY - 24, 72, 48);
  ctx.fillStyle = 'rgba(255, 255, 255, 0.75)';
  ctx.font = '12px ui-monospace, SFMono-Regular, Menlo, monospace';
  ctx.fillText(isLive ? 'MOTION MONITOR' : 'VOD PLAYBACK', sweepX - 36, sweepY - 30);

  // Top OSD bar
  ctx.fillStyle = 'rgba(6, 11, 20, 0.72)';
  ctx.fillRect(16, 14, w - 32, 34);
  ctx.fillStyle = isLive ? '#ef4444' : '#38bdf8';
  ctx.beginPath();
  ctx.arc(32, 31, 5, 0, Math.PI * 2);
  ctx.fill();

  const now = new Date();
  const stamp = isLive
    ? `${now.toISOString().slice(0, 10)} ${now.toTimeString().slice(0, 8)}`
    : `${now.toISOString().slice(0, 10)} +${Math.floor(vodSec / 60)
        .toString()
        .padStart(2, '0')}:${Math.floor(vodSec % 60)
        .toString()
        .padStart(2, '0')}`;

  ctx.fillStyle = '#e2e8f0';
  ctx.font = '600 13px system-ui, -apple-system, sans-serif';
  ctx.fillText(`${isLive ? 'REC · LIVE' : 'VOD · HIST'}   ${info.title}`, 46, 35);
  ctx.textAlign = 'right';
  ctx.font = '12px ui-monospace, SFMono-Regular, Menlo, monospace';
  ctx.fillText(`${info.quality} · ${stamp}`, w - 26, 35);
  ctx.textAlign = 'left';

  // Bottom demo watermark
  ctx.fillStyle = 'rgba(226, 232, 240, 0.5)';
  ctx.font = '12px system-ui, -apple-system, sans-serif';
  ctx.fillText('小米 NAS MiBeeNvr 模拟视频流（浏览器本地生成）', 20, h - 18);
}

export function attachNvrVideoPlayer(options: AttachNvrVideoPlayerOptions): NvrVideoPlayerHandle {
  const {
    video,
    sourceUrl,
    isLive,
    autoPlay = true,
    shouldResume,
    muted,
    playbackRate = 1,
    initialSeekSec = 0,
    onStatusChange,
    onLagUpdate,
    onEnded,
  } = options;

  let destroyed = false;
  let frame = 0;
  let rate = Number.isFinite(playbackRate) && playbackRate > 0 ? playbackRate : 1;
  let vodTimeSec = Math.max(0, initialSeekSec);
  const vodDurationSec = 1800;
  const labelInfo = resolveCameraLabel(sourceUrl, isLive);

  const canvas = document.createElement('canvas');
  canvas.width = 640;
  canvas.height = 360;
  ACTIVE_CANVAS_BY_VIDEO.set(video, canvas);
  const canvasCtx = canvas.getContext('2d');
  if (canvasCtx) {
    drawNvrFrame(canvasCtx, canvas.width, canvas.height, frame, labelInfo, isLive, vodTimeSec);
  }

  let stream: MediaStream | null = null;
  let ownsVirtualProps = false;

  const restoreVirtualProps = () => {
    if (!ownsVirtualProps) return;
    ownsVirtualProps = false;
    try {
      delete (video as unknown as { currentTime?: number }).currentTime;
      delete (video as unknown as { duration?: number }).duration;
    } catch {
      // Ignore cleanup failures
    }
  };

  if (!isLive) {
    try {
      Object.defineProperty(video, 'duration', {
        configurable: true,
        get: () => vodDurationSec,
      });
      Object.defineProperty(video, 'currentTime', {
        configurable: true,
        get: () => vodTimeSec,
        set: (next: number) => {
          if (Number.isFinite(next)) {
            vodTimeSec = Math.max(0, Math.min(vodDurationSec, next));
          }
        },
      });
      ownsVirtualProps = true;
    } catch {
      ownsVirtualProps = false;
    }
  }

  video.muted = muted;
  onStatusChange?.('connecting');

  try {
    const capture = (canvas as HTMLCanvasElement & { captureStream?: (fps?: number) => MediaStream }).captureStream;
    if (typeof capture === 'function') {
      stream = capture.call(canvas, 10);
      video.srcObject = stream;
    } else {
      video.poster = canvas.toDataURL('image/png');
    }
  } catch {
    try {
      video.poster = canvas.toDataURL('image/png');
    } catch {
      // Ignore canvas export failures
    }
  }

  const readyTimer = window.setTimeout(() => {
    if (destroyed) return;
    video.dispatchEvent(new Event('loadedmetadata'));
    video.dispatchEvent(new Event('loadeddata'));
    video.dispatchEvent(new Event('canplay'));
    const status: NvrVideoPlayerStatus = 'playing';
    onStatusChange?.(status);
    onLagUpdate?.(isLive ? 0.3 : null);
    if (shouldResume?.() ?? autoPlay) {
      void video.play().catch(() => {
        // Ignore headless autoplay policies
      });
    }
  }, 40);

  const tickTimer = window.setInterval(() => {
    if (destroyed) return;
    frame += 1;
    if (!isLive && !video.paused) {
      vodTimeSec += 0.25 * rate;
      if (vodTimeSec >= vodDurationSec) {
        vodTimeSec = vodDurationSec;
        video.pause();
        onEnded?.();
      } else {
        video.dispatchEvent(new Event('timeupdate'));
      }
    }
    if (canvasCtx) {
      drawNvrFrame(canvasCtx, canvas.width, canvas.height, frame, labelInfo, isLive, vodTimeSec);
    }
  }, 250);

  return {
    destroy() {
      if (destroyed) return;
      destroyed = true;
      window.clearTimeout(readyTimer);
      window.clearInterval(tickTimer);
      ACTIVE_CANVAS_BY_VIDEO.delete(video);
      restoreVirtualProps();
      if (stream) {
        for (const track of stream.getTracks()) {
          track.stop();
        }
        stream = null;
      }
      try {
        video.pause();
        video.srcObject = null;
        video.removeAttribute('src');
        video.removeAttribute('poster');
      } catch {
        // Ignore DOM cleanup errors
      }
      onLagUpdate?.(null);
      onStatusChange?.('idle');
    },
    jumpToLiveEdge() {
      if (!destroyed && isLive) {
        onLagUpdate?.(0.3);
        onStatusChange?.('playing');
        void video.play().catch(() => undefined);
      }
    },
    seekTo(seconds: number) {
      if (!destroyed && !isLive && Number.isFinite(seconds)) {
        vodTimeSec = Math.max(0, Math.min(vodDurationSec, seconds));
        video.dispatchEvent(new Event('timeupdate'));
      }
    },
    setPlaybackRate(nextRate: number) {
      if (!destroyed && !isLive && Number.isFinite(nextRate) && nextRate > 0) {
        rate = nextRate;
      }
    },
    setMuted(nextMuted: boolean) {
      if (!destroyed) {
        video.muted = nextMuted;
      }
    },
  };
}

function renderDemoSnapshotCanvas(
  video: HTMLVideoElement | null,
  filenameBase: string,
  docOverride?: Document | null,
): { canvas: HTMLCanvasElement; filename: string } | { error: string } {
  const attachedCanvas = video ? ACTIVE_CANVAS_BY_VIDEO.get(video) : undefined;
  const doc = docOverride ?? (typeof document !== 'undefined' ? document : null);
  if (!doc || typeof doc.createElement !== 'function') {
    return { error: '当前环境不支持画布抓拍' };
  }
  const hasVideoPixels = Boolean(video && video.videoWidth > 0 && video.videoHeight > 0);
  const sourceWidth = hasVideoPixels ? video!.videoWidth : attachedCanvas?.width ?? 640;
  const sourceHeight = hasVideoPixels ? video!.videoHeight : attachedCanvas?.height ?? 360;
  const canvas = doc.createElement('canvas');
  canvas.width = sourceWidth;
  canvas.height = sourceHeight;
  const ctx = canvas.getContext('2d');
  if (!ctx) {
    return { error: '无法创建抓拍画布上下文' };
  }
  if (hasVideoPixels) {
    ctx.drawImage(video!, 0, 0, canvas.width, canvas.height);
  } else if (attachedCanvas) {
    ctx.drawImage(attachedCanvas, 0, 0, canvas.width, canvas.height);
  } else {
    drawNvrFrame(
      ctx,
      canvas.width,
      canvas.height,
      0,
      { title: 'MiBeeNvr Snapshot', quality: '640×360' },
      true,
      0,
    );
  }
  const safeName = `${String(filenameBase || 'snapshot').replace(/[^A-Za-z0-9_.-]+/g, '_')}-${Date.now()}.png`;
  return { canvas, filename: safeName };
}

export async function captureVideoFramePngBlob(
  video: HTMLVideoElement | null,
  filenameBase: string,
  docOverride?: Document | null,
): Promise<{ ok: boolean; error: string | null; filename: string; blob: Blob | null }> {
  const rendered = renderDemoSnapshotCanvas(video, filenameBase, docOverride);
  if ('error' in rendered) {
    return { ok: false, error: rendered.error, filename: '', blob: null };
  }
  try {
    let blob: Blob | null = null;
    if (typeof rendered.canvas.toBlob === 'function') {
      blob = await new Promise<Blob | null>((resolve) => {
        rendered.canvas.toBlob((res) => resolve(res), 'image/png');
      });
    }
    if (!blob) {
      const dataUrl = rendered.canvas.toDataURL('image/png');
      const base64 = dataUrl.split(',')[1] ?? '';
      const bin = atob(base64);
      const bytes = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i += 1) {
        bytes[i] = bin.charCodeAt(i);
      }
      blob = new Blob([bytes], { type: 'image/png' });
    }
    return { ok: true, error: null, filename: rendered.filename, blob };
  } catch {
    return { ok: false, error: '抓拍失败', filename: '', blob: null };
  }
}

export function captureVideoFramePng(
  video: HTMLVideoElement | null,
  filenameBase: string,
  docOverride?: Document | null,
): { ok: boolean; error: string | null; filename: string } {
  const rendered = renderDemoSnapshotCanvas(video, filenameBase, docOverride);
  if ('error' in rendered) {
    return { ok: false, error: rendered.error, filename: '' };
  }
  const doc = docOverride ?? (typeof document !== 'undefined' ? document : null);
  try {
    const dataUrl = rendered.canvas.toDataURL('image/png');
    if (doc) {
      const anchor = doc.createElement('a');
      anchor.href = dataUrl;
      anchor.download = rendered.filename;
      anchor.style.display = 'none';
      const host = doc.body ?? doc.documentElement;
      if (host && typeof host.appendChild === 'function') {
        host.appendChild(anchor);
        try {
          anchor.click();
        } finally {
          anchor.remove();
        }
      }
    }
    return { ok: true, error: null, filename: rendered.filename };
  } catch {
    return { ok: false, error: '抓拍失败', filename: '' };
  }
}
