import { formatByteSize } from '../../../../frontend/src/lib/byteFormat';
import { formatClockDuration } from '../../../../frontend/src/lib/timeFormat';
import type { FrontendHostChannel } from '../../../../frontend/src/lib/navigation';
import { buildEndpointUrl, normalizeSafeAssetBase, type WorkbenchRuntimeContext } from '../../../../frontend/src/lib/workbenchClient';

import type {
  NvrCameraItem,
  NvrLiveAudioMode,
  NvrLiveStreamPlan,
  NvrLiveTransportMode,
  NvrQualityMode,
  NvrStreamProbe,
} from './nvrTypes';

export const NVR_LIVE_QUALITY_STORAGE_KEY = 'xiaomi_nas_nvr_live_quality';

export function readStoredNvrLiveQuality(
  storage?: Pick<Storage, 'getItem'> | null,
): NvrQualityMode {
  try {
    const target = storage ?? (typeof window !== 'undefined' ? window.localStorage : null);
    const saved = target?.getItem(NVR_LIVE_QUALITY_STORAGE_KEY);
    if (saved === 'main' || saved === 'sub') {
      return saved;
    }
  } catch {
    // Ignore storage errors in restricted WebViews.
  }
  return 'auto';
}

export function writeStoredNvrLiveQuality(
  mode: NvrQualityMode,
  storage?: Pick<Storage, 'setItem' | 'removeItem'> | null,
): void {
  try {
    const target = storage ?? (typeof window !== 'undefined' ? window.localStorage : null);
    if (!target) {
      return;
    }
    if (mode === 'auto') {
      target.removeItem(NVR_LIVE_QUALITY_STORAGE_KEY);
    } else {
      target.setItem(NVR_LIVE_QUALITY_STORAGE_KEY, mode);
    }
  } catch {
    // Ignore storage quota or access errors in restricted WebViews.
  }
}


function cleanSafeRelativeMediaPath(rawPath: string): string {
  const trimmed = String(rawPath || '').trim();
  if (
    !trimmed ||
    // eslint-disable-next-line no-control-regex -- reject ASCII control characters in media paths
    /[\x00-\x1f\x7f\\]/.test(trimmed) ||
    /^\/\//.test(trimmed) ||
    /^[A-Za-z][A-Za-z0-9+.-]*:/.test(trimmed)
  ) {
    return '';
  }
  const pathOnly = trimmed.split(/[?#]/)[0];
  let decoded = pathOnly;
  try {
    decoded = decodeURIComponent(pathOnly);
  } catch {
    return '';
  }
  if (
    decoded.includes('\\') ||
    /(?:^|\/)\.\.(?:\/|$)/.test(pathOnly) ||
    /(?:^|\/)\.\.(?:\/|$)/.test(decoded)
  ) {
    return '';
  }
  return trimmed.replace(/^\/+/, '');
}

/**
 * Resolve a workbench-relative (`media/...`) or media-relative (`live/...`) NVR path
 * against the active entry base path and desktop micro-app `assetBase`.
 */
export function resolveNvrMediaUrl(
  ctx: Pick<WorkbenchRuntimeContext, 'basePath' | 'assetBase'>,
  relativePath: string,
  mediaBasePath?: string | null,
): string {
  const cleanRel = cleanSafeRelativeMediaPath(relativePath);
  if (!cleanRel) {
    return '';
  }
  const cleanMediaBase = String(mediaBasePath ?? '').trim().replace(/^\/[A-Za-z]:(?=\/|$)/, '');
  const workbenchBase =
    cleanMediaBase && cleanMediaBase.endsWith('/media/')
      ? cleanMediaBase.slice(0, -'media/'.length)
      : ctx.basePath.replace(/\/+$/, '');

  const normalizedRel = cleanRel.startsWith('media/') ? `/${cleanRel}` : `/media/${cleanRel}`;
  const fullPath = `${workbenchBase.replace(/\/+$/, '')}${normalizedRel}`;
  const safeAssetBase = normalizeSafeAssetBase(ctx.assetBase);
  if (safeAssetBase && typeof URL === 'function') {
    try {
      return new URL(fullPath, safeAssetBase).href;
    } catch {
      return fullPath;
    }
  }
  return buildEndpointUrl(workbenchBase, normalizedRel, ctx.assetBase);
}

/**
 * Convert an NVR media subpath into a `ws:` / `wss:` URL anchored on `assetBase` or `locationHref`.
 */
export function buildNvrWebSocketUrl(
  ctx: Pick<WorkbenchRuntimeContext, 'basePath' | 'assetBase'>,
  mediaRelativePath: string,
  mediaBasePath?: string | null,
  locationHref?: string,
): string {
  const httpOrRel = resolveNvrMediaUrl(ctx, mediaRelativePath, mediaBasePath);
  if (!httpOrRel) {
    return '';
  }
  let absoluteHttp = httpOrRel;
  if (!/^https?:\/\//i.test(absoluteHttp)) {
    const baseHref =
      normalizeSafeAssetBase(ctx.assetBase) ||
      normalizeSafeAssetBase(
        locationHref ?? (typeof window !== 'undefined' ? window.location?.href : ''),
      );
    if (!baseHref || typeof URL !== 'function') {
      return '';
    }
    try {
      absoluteHttp = new URL(httpOrRel, baseHref).href;
    } catch {
      return '';
    }
  }
  return absoluteHttp.replace(/^https:/i, 'wss:').replace(/^http:/i, 'ws:');
}

export function isG711AudioCodec(codec: string | null | undefined): boolean {
  const norm = String(codec ?? '').trim().toLowerCase();
  return (
    norm === 'pcm_alaw' ||
    norm === 'pcm_mulaw' ||
    norm === 'pcma' ||
    norm === 'pcmu' ||
    norm === 'g711' ||
    norm === 'alaw' ||
    norm === 'ulaw'
  );
}

export function isHevcVideoCodec(codec: string | null | undefined): boolean {
  const norm = String(codec ?? '').trim().toLowerCase();
  return norm === 'hevc' || norm === 'h265' || norm === 'h.265';
}

export function detectBrowserHevcSupport(): boolean {
  if (typeof window === 'undefined') {
    return true;
  }
  try {
    if (typeof MediaSource !== 'undefined' && typeof MediaSource.isTypeSupported === 'function') {
      if (
        MediaSource.isTypeSupported('video/mp4; codecs="hvc1.1.6.L93.B0"') ||
        MediaSource.isTypeSupported('video/mp4; codecs="hev1.1.6.L93.B0"')
      ) {
        return true;
      }
    }
    if (typeof document !== 'undefined' && typeof document.createElement === 'function') {
      const video = document.createElement('video');
      if (typeof video.canPlayType === 'function') {
        const nativeHls = video.canPlayType('application/vnd.apple.mpegurl; codecs="hvc1.1.6.L93.B0"');
        const mp4Hevc = video.canPlayType('video/mp4; codecs="hvc1.1.6.L93.B0"');
        if (nativeHls === 'probably' || nativeHls === 'maybe' || mp4Hevc === 'probably') {
          return true;
        }
      }
    }
  } catch {
    return false;
  }
  return false;
}

export function hasConfiguredSubStream(camera: NvrCameraItem): boolean {
  if (!camera.subUrlMasked.trim()) {
    return false;
  }
  if (camera.probed?.probedAt) {
    return camera.probed.sub.available;
  }
  return true;
}

export function isStreamAudioAvailable(
  camera: NvrCameraItem,
  quality: 'main' | 'sub',
): boolean {
  if (!camera.audioEnabled) {
    return false;
  }
  if (!camera.probed?.probedAt) {
    return true;
  }
  const probe = quality === 'sub' ? camera.probed.sub : camera.probed.main;
  if (!probe.available) {
    return true;
  }
  return Boolean(probe.audioCodec);
}

export function resolveInitialLiveQuality(
  camera: NvrCameraItem,
  hostChannel: FrontendHostChannel,
  viewportWidth: number,
  canPlayHevc: boolean,
): 'main' | 'sub' {
  const subReady = hasConfiguredSubStream(camera);
  const isMobile = hostChannel === 'mobile_app_webview' || viewportWidth < 640;
  if (isMobile && subReady) {
    return 'sub';
  }
  const mainCodec = camera.probed?.main?.videoCodec;
  if (isHevcVideoCodec(mainCodec) && !canPlayHevc && subReady) {
    return 'sub';
  }
  return 'main';
}

export function resolveLiveStreamPlan(options: {
  camera: NvrCameraItem;
  qualityPref: NvrQualityMode;
  hostChannel: FrontendHostChannel;
  viewportWidth: number;
  canPlayHevc: boolean;
  audioWanted: boolean;
  preferredAudioMode: NvrLiveAudioMode;
  preferredTransport: NvrLiveTransportMode;
  hasFfmpeg: boolean;
}): NvrLiveStreamPlan {
  const {
    camera,
    qualityPref,
    hostChannel,
    viewportWidth,
    canPlayHevc,
    audioWanted,
    preferredAudioMode,
    preferredTransport,
    hasFfmpeg,
  } = options;

  const hasSubStream = hasConfiguredSubStream(camera);
  let effectiveQuality: 'main' | 'sub';
  let hevcFallbackToSub = false;
  let fallbackNotice: string | null = null;

  if (qualityPref === 'sub') {
    effectiveQuality = hasSubStream ? 'sub' : 'main';
  } else if (qualityPref === 'main') {
    effectiveQuality = 'main';
    if (isHevcVideoCodec(camera.probed?.main?.videoCodec) && !canPlayHevc && hasSubStream) {
      effectiveQuality = 'sub';
      hevcFallbackToSub = true;
      fallbackNotice = '当前浏览器不支持 HEVC 硬解，已自动切换至流畅子码流预览（后台仍保持高清主码流录像）';
    }
  } else {
    effectiveQuality = resolveInitialLiveQuality(camera, hostChannel, viewportWidth, canPlayHevc);
    if (
      effectiveQuality === 'sub' &&
      !(hostChannel === 'mobile_app_webview' || viewportWidth < 640) &&
      isHevcVideoCodec(camera.probed?.main?.videoCodec) &&
      !canPlayHevc
    ) {
      hevcFallbackToSub = true;
      fallbackNotice = '当前浏览器不支持 HEVC 硬解，已自动切换至流畅子码流预览（后台仍保持高清主码流录像）';
    }
  }

  const activeProbe = effectiveQuality === 'sub' ? camera.probed?.sub : camera.probed?.main;
  const videoCodec = activeProbe?.videoCodec ?? null;
  const canUseFlv = !isHevcVideoCodec(videoCodec);
  const hasSelectedStreamAudio = isStreamAudioAvailable(camera, effectiveQuality);
  const hasMainAudio = isStreamAudioAvailable(camera, 'main');
  const canUseHlsAac = hasSelectedStreamAudio && hasFfmpeg;
  const canUseWsAudio = hasMainAudio;
  const hasAudioTrack = canUseHlsAac || canUseWsAudio;
  const canSelectFlv = canUseFlv && (!hasAudioTrack || canUseWsAudio);

  let effectiveAudioMode: NvrLiveAudioMode | null = null;
  if (hasAudioTrack) {
    if (preferredAudioMode === 'ws_audio' && canUseWsAudio) {
      effectiveAudioMode = 'ws_audio';
    } else if (canUseHlsAac) {
      effectiveAudioMode = 'hls_aac';
    } else if (canUseWsAudio) {
      effectiveAudioMode = 'ws_audio';
    }
  }

  // Compute transport from the same rules regardless of mute state so unmuting never surprises the user.
  const transport: NvrLiveTransportMode =
    preferredTransport === 'flv' && canSelectFlv && effectiveAudioMode !== 'hls_aac'
      ? 'flv'
      : 'hls';

  const audioChannel: 'none' | 'hls_aac' | 'ws_audio' =
    audioWanted && effectiveAudioMode ? effectiveAudioMode : 'none';
  if (audioChannel === 'ws_audio' && preferredAudioMode !== 'ws_audio') {
    fallbackNotice =
      fallbackNotice ??
      (!hasSelectedStreamAudio
        ? '流畅子码流未携带音轨，已自动改用主码流 WebSocket 音频通道'
        : 'NAS 暂未检测到 FFmpeg 音频转码支持，已自动改用 WebSocket 音频通道');
  }

  const videoMediaPath =
    transport === 'flv'
      ? `live/${encodeURIComponent(camera.id)}/flv?quality=${effectiveQuality}`
      : `live/${encodeURIComponent(camera.id)}/hls/index.m3u8?quality=${effectiveQuality}&audio=${
          audioChannel === 'hls_aac' ? 'aac' : 'none'
        }`;

  // Note: upstream MiBeeNvr audio_only=1 WS subscribes audio from the camera's main recorder hub.
  const audioWsMediaPath =
    audioChannel === 'ws_audio'
      ? `live/${encodeURIComponent(camera.id)}/ws?quality=main&audio_only=1`
      : null;

  return {
    effectiveQuality,
    hevcFallbackToSub,
    transport,
    canUseFlv,
    canSelectFlv,
    hasSubStream,
    hasSelectedStreamAudio,
    hasMainAudio,
    canUseHlsAac,
    canUseWsAudio,
    hasAudioTrack,
    effectiveAudioMode,
    audioChannel,
    videoMediaPath,
    audioWsMediaPath,
    fallbackNotice,
  };
}

export function applyLiveAudioModeSelection(
  nextAudio: NvrLiveAudioMode,
  currentTransport: NvrLiveTransportMode,
  plan: Pick<NvrLiveStreamPlan, 'canUseHlsAac' | 'canUseWsAudio'>,
): { audioMode: NvrLiveAudioMode; transportMode: NvrLiveTransportMode } | null {
  if (nextAudio === 'hls_aac') {
    if (!plan.canUseHlsAac) {
      return null;
    }
    return {
      audioMode: 'hls_aac',
      transportMode: currentTransport === 'flv' ? 'hls' : currentTransport,
    };
  }
  if (!plan.canUseWsAudio) {
    return null;
  }
  return {
    audioMode: 'ws_audio',
    transportMode: currentTransport,
  };
}

export function applyLiveTransportModeSelection(
  nextTransport: NvrLiveTransportMode,
  currentAudio: NvrLiveAudioMode,
  plan: Pick<NvrLiveStreamPlan, 'canSelectFlv'>,
): { audioMode: NvrLiveAudioMode; transportMode: NvrLiveTransportMode } | null {
  if (nextTransport === 'flv') {
    if (!plan.canSelectFlv) {
      return null;
    }
    return {
      audioMode: currentAudio === 'hls_aac' ? 'ws_audio' : currentAudio,
      transportMode: 'flv',
    };
  }
  return {
    audioMode: currentAudio,
    transportMode: 'hls',
  };
}

export function resolveLiveSettingsHints(options: {
  camera: NvrCameraItem;
  plan: NvrLiveStreamPlan;
  hasFfmpeg: boolean;
  qualityPref?: NvrQualityMode;
}): { qualityHint: string | null; audioHint: string | null; transportHint: string | null } {
  const { camera, plan, hasFfmpeg, qualityPref } = options;

  let qualityHint: string | null;
  if (!plan.hasSubStream) {
    qualityHint =
      qualityPref === 'sub'
        ? '该摄像机未配置子码流，已自动使用高清主码流（不影响其他摄像机的客户端偏好）'
        : '该摄像机未配置子码流，当前仅可使用高清主码流';
  } else if (plan.hevcFallbackToSub) {
    qualityHint = '当前浏览器不支持 HEVC 硬解，已自动切换至流畅子码流预览';
  } else if (qualityPref === 'main') {
    qualityHint = '已在本客户端记住主码流偏好，下次打开自动应用';
  } else if (qualityPref === 'sub') {
    qualityHint = '已在本客户端记住子码流偏好，下次打开自动应用';
  } else {
    qualityHint = '当前策略：移动端流畅开播，电脑端/局域网高清开播';
  }

  let audioHint: string | null = null;
  if (!plan.hasAudioTrack) {
    if (!camera.audioEnabled) {
      audioHint = '该摄像机未启用声音，可在「摄像机」页开启';
    } else if (plan.hasSelectedStreamAudio && !hasFfmpeg) {
      audioHint = '未检测到 FFmpeg 且主码流无音轨，暂无法开启声音';
    } else {
      audioHint = '当前码流未检测到可用音轨';
    }
  } else if (!plan.canUseHlsAac) {
    audioHint = !hasFfmpeg
      ? '未检测到 FFmpeg，暂不支持 HLS + AAC，开声将使用 WS G.711'
      : '当前码流未携带音轨，暂不支持 HLS + AAC，开声将使用主码流 WS G.711';
  } else if (!plan.canUseWsAudio) {
    audioHint = '主码流未携带音轨，暂不支持 WS G.711';
  } else if (plan.transport === 'flv') {
    audioHint = '当前为低延迟 HTTP-FLV；切换为 HLS + AAC 将自动切回标准 HLS';
  }

  let transportHint: string | null = null;
  if (!plan.canUseFlv) {
    transportHint = '当前码流为 HEVC 编码，浏览器暂不支持 HTTP-FLV';
  } else if (!plan.canSelectFlv) {
    transportHint = '主码流未携带音轨，当前仅支持 HLS + AAC，暂无法切至 HTTP-FLV';
  } else if (plan.effectiveAudioMode === 'hls_aac' && plan.canUseWsAudio) {
    transportHint = '切换为低延迟 HTTP-FLV 将自动联动使用 WS G.711 低开销音频';
  }

  return { qualityHint, audioHint, transportHint };
}

export function formatDurationHms(rawSec: number): string {
  return formatClockDuration(rawSec);
}

export function formatStorageCapacity(bytes: number | null | undefined): string {
  return formatByteSize(bytes, {
    units: ['B', 'KiB', 'MiB', 'GiB', 'TiB'],
    invalidFallback: '—',
    roundBytes: false,
    decimals: (value) => (value >= 100 ? 0 : value >= 10 ? 1 : 2),
  });
}

export function formatAudioCodecLabel(codec: string | null | undefined): string {
  const norm = String(codec ?? '').trim().toLowerCase();
  if (!norm) return '无音轨';
  if (norm === 'pcm_alaw' || norm === 'pcma' || norm === 'alaw') return 'G.711 A-law';
  if (norm === 'pcm_mulaw' || norm === 'pcmu' || norm === 'ulaw') return 'G.711 μ-law';
  if (norm === 'aac' || norm === 'mp4a') return 'AAC';
  if (norm === 'opus') return 'Opus';
  return codec ?? '未知';
}

export function formatStreamProbeSummary(probe: NvrStreamProbe | null | undefined): string {
  if (!probe || !probe.available) {
    return probe?.error ? `不可用（${probe.error}）` : '未探测';
  }
  const video = [
    probe.videoCodec ? probe.videoCodec.toUpperCase() : '',
    probe.width && probe.height ? `${probe.width}×${probe.height}` : '',
    probe.fps ? `${probe.fps} fps` : '',
  ]
    .filter(Boolean)
    .join(' · ');
  const audio = probe.audioCodec
    ? [
        formatAudioCodecLabel(probe.audioCodec),
        probe.audioSampleRate ? `${(probe.audioSampleRate / 1000).toFixed(1).replace(/\.0$/, '')} kHz` : '',
        probe.audioChannels === 1 ? '单声道' : probe.audioChannels === 2 ? '双声道' : '',
      ]
        .filter(Boolean)
        .join(' ')
    : '无音轨';
  return `${video} / ${audio}`;
}
