import type { FrontendHostChannel } from './navigation';
import { buildEndpointUrl, normalizeSafeAssetBase, type WorkbenchRuntimeContext } from './workbenchClient';

export type NvrEngineStatus = 'stopped' | 'starting' | 'running' | 'failed';
export type NvrWorkbenchTab = 'live' | 'playback' | 'recordings' | 'cameras' | 'storage';
export type NvrLiveAudioMode = 'hls_aac' | 'ws_audio';
export type NvrLiveTransportMode = 'hls' | 'flv';
export type NvrQualityMode = 'auto' | 'main' | 'sub';
export type NvrDownloadMode = 'original' | 'compat_aac';

export interface NvrEngineState {
  status: NvrEngineStatus;
  pid: number | null;
  uptimeSec: number;
  version: string;
  rssBytes: number | null;
  cpuPercent: number | null;
  lastError: string;
  poolReady: boolean;
  storageConfigured: boolean;
  recordingCount: number | null;
  activeCameraCount: number;
}

export interface NvrStorageState {
  recordingDir: string;
  poolRoot: string;
  poolReady: boolean;
  poolTotalBytes: number | null;
  poolFreeBytes: number | null;
  recordingsBytes: number | null;
  retentionDays: number;
  diskThresholdPercent: number;
  diskThresholdNotice: string;
  deviceTimeZone?: string;
  segmentSeconds?: number;
  archiveLayoutAvailable?: boolean;
  updatedAt?: string;
}

export interface NvrStreamProbe {
  available: boolean;
  videoCodec: string | null;
  width: number | null;
  height: number | null;
  fps: number | null;
  audioCodec: string | null;
  audioSampleRate: number | null;
  audioChannels: number | null;
  error: string | null;
}

export interface NvrCameraProbed {
  probedAt: string | null;
  main: NvrStreamProbe;
  sub: NvrStreamProbe;
  error: string | null;
}

export interface NvrRecordingRule {
  id: string;
  name: string;
  weekdays: number[];
  start: string;
  end: string;
}

export type NvrRecordingMode = 'continuous' | 'motion';
export type NvrMotionSensitivity = 'low' | 'medium' | 'high';

export interface NvrCameraItem {
  id: string;
  name: string;
  enabled: boolean;
  recordingEnabled: boolean;
  recordingRules?: NvrRecordingRule[];
  recordingMode?: NvrRecordingMode;
  motionSensitivity?: NvrMotionSensitivity;
  motionListening?: boolean;
  online: boolean;
  recording: boolean;
  archiveChannel?: number;
  archiveDirectory?: string;
  archiveLayoutAvailable?: boolean;
  mainUrlMasked: string;
  subUrlMasked: string;
  hasMainCredentials: boolean;
  hasSubCredentials: boolean;
  audioEnabled: boolean;
  probed: NvrCameraProbed;
}

export interface NvrDownloadBridgeCapabilities {
  androidNormalDownload: boolean;
  windowsMicroApp: boolean;
  browserHttp: boolean;
}

export interface NvrCapabilities {
  hasFfmpeg: boolean;
  ffmpegVersion: string | null;
  mediaBasePath: string;
  downloadBridge: NvrDownloadBridgeCapabilities;
  officialIpcNotice: string;
}

export interface NvrStatePayload {
  deviceTimeZone?: string | null;
  engine: NvrEngineState;
  storage: NvrStorageState;
  cameras: NvrCameraItem[];
  capabilities: NvrCapabilities;
}

export interface NvrTimelineSegment {
  id: string;
  cameraId: string;
  startTime: string;
  endTime: string;
  durationSec: number;
  fileSize: number;
  videoCodec: string;
  audioCodec: string | null;
  audioSampleRate: number | null;
  audioChannels: number | null;
  finalized: boolean;
  audioKnown?: boolean;
  displayName?: string;
  playUrl: string;
  aacHlsUrl: string;
  downloadUrl: string;
}

export interface NvrTimelineGap {
  startTime: string;
  endTime: string;
}

export interface NvrTimelinePayload {
  cameraId: string;
  from: string;
  to: string;
  segments: NvrTimelineSegment[];
  gaps: NvrTimelineGap[];
  coverage?: NvrTimelineGap[];
  nextCursor?: string | null;
  hasMore?: boolean;
  totalRecordings?: number;
  deviceTimeZone?: string | null;
  deviceUtcOffsetMinutes?: number;
}

export interface NvrDaysPayload {
  cameraId: string;
  month: string;
  days: string[];
  deviceToday?: string;
  deviceTimeZone?: string | null;
  deviceUtcOffsetMinutes?: number;
}

export interface NvrPrepareDownloadResponse {
  fileServicePath: string;
  filename: string;
  size: number;
  mtime: number;
  mimeType: string;
  browserDownloadUrl: string;
}

export interface NvrPlaybackEntry {
  recordingId: string;
  startTime: string;
  endTime: string;
  mediaStartSec: number;
  mediaEndSec: number;
}

export interface NvrPreparation {
  jobId: string;
  state: 'queued' | 'running' | 'ready' | 'failed' | 'cancelled';
  requestedRange?: { from: string; to: string };
  actualRange?: { from: string; to: string };
  durationSeconds?: number;
  mediaUrl?: string;
  entries?: NvrPlaybackEntry[];
  resumeFrom?: string;
  gaps?: NvrTimelineGap[];
  overlaps?: NvrTimelineGap[];
  download?: NvrPrepareDownloadResponse;
  error?: { code: string; message: string } | null;
}

export function wallTimeToPlaybackSeconds(entries: readonly NvrPlaybackEntry[], timeMs: number): number | null {
  for (const entry of entries) {
    const start = Date.parse(entry.startTime);
    const end = Date.parse(entry.endTime);
    if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) continue;
    if (timeMs < start) return entry.mediaStartSec;
    if (timeMs < end) {
      return Math.min(entry.mediaEndSec, entry.mediaStartSec + (timeMs - start) / 1000);
    }
  }
  return null;
}

export function playbackSecondsToWallTime(entries: readonly NvrPlaybackEntry[], seconds: number): {
  timeMs: number;
  recordingId: string;
} | null {
  if (!Number.isFinite(seconds)) return null;
  for (const entry of entries) {
    if (seconds >= entry.mediaStartSec && seconds < entry.mediaEndSec) {
      const start = Date.parse(entry.startTime);
      if (!Number.isFinite(start)) return null;
      return { timeMs: Math.min(Date.parse(entry.endTime), start + (seconds - entry.mediaStartSec) * 1000), recordingId: entry.recordingId };
    }
  }
  return null;
}

export interface NvrMediaSessionState {
  expiresAt: number;
  ttlSec: number;
  mediaBasePath: string;
  issuedAtMs: number;
}

export interface NvrLiveStreamPlan {
  effectiveQuality: 'main' | 'sub';
  hevcFallbackToSub: boolean;
  transport: NvrLiveTransportMode;
  canUseFlv: boolean;
  hasSubStream: boolean;
  hasAudioTrack: boolean;
  audioChannel: 'none' | 'hls_aac' | 'ws_audio';
  videoMediaPath: string;
  audioWsMediaPath: string | null;
  fallbackNotice: string | null;
}

export interface NvrPlaybackSourcePlan {
  kind: 'hls' | 'mp4';
  relativeUrl: string;
  fallbackRelativeUrl: string | null;
  isTranscodedAudio: boolean;
  hasAudio: boolean;
}

export interface NvrCameraDraft {
  id?: string;
  name: string;
  mainUrl: string;
  mainUrlDirty: boolean;
  mainUsername: string;
  mainPassword: string;
  subUrl: string;
  subUrlDirty: boolean;
  subCleared: boolean;
  subUsername: string;
  subPassword: string;
  enabled: boolean;
  recordingEnabled: boolean;
  audioEnabled: boolean;
}

export interface NvrRtspPasswordPolicy {
  urlHostChanged: boolean;
  usernameChanged: boolean;
  requiresPasswordReentry: boolean;
  canKeepExistingPassword: boolean;
  hintText: string;
}

function cleanSafeRelativeMediaPath(rawPath: string): string {
  const trimmed = String(rawPath || '').trim();
  if (
    !trimmed ||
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

export function isH264VideoCodec(codec: string | null | undefined): boolean {
  const norm = String(codec ?? '').trim().toLowerCase();
  return norm === 'h264' || norm === 'avc' || norm === 'h.264';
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
  const hasAudioTrack = hasSelectedStreamAudio || hasMainAudio;

  let transport: NvrLiveTransportMode =
    preferredTransport === 'flv' && canUseFlv ? 'flv' : 'hls';

  let audioChannel: 'none' | 'hls_aac' | 'ws_audio' = 'none';
  if (audioWanted && hasAudioTrack) {
    if (preferredAudioMode === 'ws_audio') {
      audioChannel = 'ws_audio';
    } else if (hasSelectedStreamAudio && hasFfmpeg) {
      // Container-synced HLS+AAC is the default unmuted live path.
      transport = 'hls';
      audioChannel = 'hls_aac';
    } else if (hasMainAudio) {
      audioChannel = 'ws_audio';
      fallbackNotice =
        fallbackNotice ??
        (!hasSelectedStreamAudio
          ? '流畅子码流未携带音轨，已自动改用主码流 WebSocket 音频通道'
          : 'NAS 暂未检测到 FFmpeg 音频转码支持，已自动改用 WebSocket 音频通道');
    }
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
    hasSubStream,
    hasAudioTrack,
    audioChannel,
    videoMediaPath,
    audioWsMediaPath,
    fallbackNotice,
  };
}

export function resolvePlaybackSegmentSource(
  segment: NvrTimelineSegment,
  preferAudio: boolean = true,
): NvrPlaybackSourcePlan {
  const hasAudio = Boolean(segment.audioCodec);
  if (preferAudio && hasAudio && isG711AudioCodec(segment.audioCodec) && segment.aacHlsUrl) {
    return {
      kind: 'hls',
      relativeUrl: segment.aacHlsUrl,
      fallbackRelativeUrl: segment.playUrl || null,
      isTranscodedAudio: true,
      hasAudio: true,
    };
  }
  return {
    kind: 'mp4',
    relativeUrl: segment.playUrl,
    fallbackRelativeUrl: null,
    isTranscodedAudio: false,
    hasAudio,
  };
}

export function findSegmentAtDaySeconds(
  segments: readonly NvrTimelineSegment[],
  dayStartMs: number,
  targetSec: number,
): { segment: NvrTimelineSegment; offsetSec: number } | null {
  if (!segments.length || !Number.isFinite(dayStartMs) || !Number.isFinite(targetSec)) {
    return null;
  }
  const targetMs = dayStartMs + Math.max(0, Math.min(86400, targetSec)) * 1000;
  for (const seg of segments) {
    const startMs = Date.parse(seg.startTime);
    const endMs = Date.parse(seg.endTime);
    if (!Number.isFinite(startMs) || !Number.isFinite(endMs)) {
      continue;
    }
    if (targetMs >= startMs && targetMs <= endMs) {
      return {
        segment: seg,
        offsetSec: Math.max(0, (targetMs - startMs) / 1000),
      };
    }
  }
  // If landed in a gap, advance to the nearest segment starting after targetMs.
  for (const seg of segments) {
    const startMs = Date.parse(seg.startTime);
    if (Number.isFinite(startMs) && startMs >= targetMs) {
      return { segment: seg, offsetSec: 0 };
    }
  }
  return null;
}

export function findNextSegmentAfter(
  segments: readonly NvrTimelineSegment[],
  currentSegmentId: string,
): NvrTimelineSegment | null {
  const idx = segments.findIndex((seg) => seg.id === currentSegmentId);
  if (idx < 0 || idx + 1 >= segments.length) {
    return null;
  }
  return segments[idx + 1] ?? null;
}

export function formatDurationHms(rawSec: number): string {
  const sec = Math.max(0, Math.floor(Number.isFinite(rawSec) ? rawSec : 0));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  const pad = (n: number) => String(n).padStart(2, '0');
  return h > 0 ? `${pad(h)}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
}

export function formatStorageCapacity(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined || !Number.isFinite(bytes) || bytes < 0) {
    return '—';
  }
  if (bytes < 1024) {
    return `${bytes} B`;
  }
  const units = ['KiB', 'MiB', 'GiB', 'TiB'];
  let val = bytes / 1024;
  let idx = 0;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx += 1;
  }
  return `${val >= 100 ? val.toFixed(0) : val.toFixed(val >= 10 ? 1 : 2)} ${units[idx]}`;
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

function extractRtspHostPortScheme(rawUrl: string): string | null {
  const trimmed = rawUrl.trim();
  if (!trimmed) {
    return null;
  }
  try {
    const parsed = new URL(trimmed);
    const scheme = parsed.protocol.replace(/:$/, '').toLowerCase();
    if (scheme !== 'rtsp' && scheme !== 'rtsps') {
      return null;
    }
    const port = parsed.port || (scheme === 'rtsps' ? '322' : '554');
    return `${scheme}://${parsed.hostname.toLowerCase()}:${port}`;
  } catch {
    return null;
  }
}

export function resolveRtspEditPasswordPolicy(options: {
  isEditing: boolean;
  originalMaskedUrl: string;
  draftUrl: string;
  urlDirty: boolean;
  hasExistingCredentials: boolean;
  draftUsername: string;
}): NvrRtspPasswordPolicy {
  if (!options.isEditing) {
    return {
      urlHostChanged: false,
      usernameChanged: false,
      requiresPasswordReentry: false,
      canKeepExistingPassword: false,
      hintText: '如摄像机未启用 RTSP 鉴权可留空；凭据仅以 0600 存储在 NAS 私有目录。',
    };
  }
  const origOrigin = extractRtspHostPortScheme(options.originalMaskedUrl);
  const nextOrigin = options.urlDirty ? extractRtspHostPortScheme(options.draftUrl) : origOrigin;
  const urlHostChanged = Boolean(
    options.urlDirty && options.draftUrl.trim() && origOrigin && nextOrigin && origOrigin !== nextOrigin,
  );
  const usernameChanged = Boolean(options.draftUsername.trim());
  const requiresPasswordReentry = urlHostChanged && options.hasExistingCredentials;
  const canKeepExistingPassword = !urlHostChanged && options.hasExistingCredentials;

  let hintText = '如摄像机无密码可留空。';
  if (requiresPasswordReentry) {
    hintText = '变更 RTSP 主机、端口或协议后，请重新输入密码（禁止跨地址复用已保存凭据）。';
  } else if (canKeepExistingPassword) {
    hintText = usernameChanged
      ? '已填写新用户名；若需同步更换密码请输入新密码，留空则沿用已保存密码。'
      : '地址与用户名保留原值；密码留空即沿用已保存凭据，填写则更新。';
  }
  return {
    urlHostChanged,
    usernameChanged,
    requiresPasswordReentry,
    canKeepExistingPassword,
    hintText,
  };
}

export function extractLocalCalendarDate(dateObj: Date = new Date()): string {
  const y = dateObj.getFullYear();
  const m = String(dateObj.getMonth() + 1).padStart(2, '0');
  const d = String(dateObj.getDate()).padStart(2, '0');
  return `${y}-${m}-${d}`;
}

export function extractLocalCalendarMonth(dateStr: string): string {
  return /^\d{4}-\d{2}/.test(dateStr) ? dateStr.slice(0, 7) : extractLocalCalendarDate().slice(0, 7);
}

/** Resolve a NAS-local wall clock without interpreting it in the phone's timezone. */
export function recordingLocalTimeToIso(date: string, time: string, timeZone?: string | null, offset = 'Z'): string | null {
  const dateParts = /^(\d{4})-(\d{2})-(\d{2})$/.exec(date);
  const timeParts = /^(\d{2}):(\d{2})(?::(\d{2}))?$/.exec(time);
  if (!dateParts || !timeParts) return null;
  const [year, month, day] = dateParts.slice(1).map(Number);
  const [hour, minute, second] = [Number(timeParts[1]), Number(timeParts[2]), Number(timeParts[3] || 0)];
  if (hour > 23 || minute > 59 || second > 59) return null;
  const wallMs = Date.UTC(year, month - 1, day, hour, minute, second);
  if (new Date(wallMs).toISOString().slice(0, 10) !== date) return null;
  if (timeZone) {
    try {
      const formatter = new Intl.DateTimeFormat('en-GB', { timeZone, year: 'numeric', month: '2-digit',
        day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' });
      let instant = wallMs;
      for (let attempt = 0; attempt < 4; attempt += 1) {
        const parts = Object.fromEntries(formatter.formatToParts(new Date(instant)).map((part) => [part.type, part.value]));
        const observed = Date.UTC(+parts.year, +parts.month - 1, +parts.day, +parts.hour, +parts.minute, +parts.second);
        if (observed === wallMs) return new Date(instant).toISOString();
        instant += wallMs - observed;
      }
      return null; // A missing local time during a clock jump must not silently shift the export.
    } catch { /* Firmware labels may not be IANA names; use the day boundary's explicit offset. */ }
  }
  if (!/^(Z|[+-]\d{2}:\d{2})$/.test(offset)) return null;
  const parsed = Date.parse(`${date}T${timeParts[1]}:${timeParts[2]}:${String(second).padStart(2, '0')}${offset}`);
  return Number.isFinite(parsed) ? new Date(parsed).toISOString() : null;
}

let recordingClockZone: string | undefined;
let recordingClock: Intl.DateTimeFormat | undefined;

export function formatClockTime(iso: string, timeZone?: string | null): string {
  const ms = Date.parse(iso);
  if (!Number.isFinite(ms)) return '--:--:--';
  if (timeZone) {
    if (timeZone !== recordingClockZone) {
      recordingClockZone = timeZone;
      try {
        recordingClock = new Intl.DateTimeFormat('en-GB', {
          timeZone, hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
        });
      } catch {
        recordingClock = undefined; // An unknown firmware zone falls back to the recorded offset.
      }
    }
    if (recordingClock) return recordingClock.format(ms);
  }
  const clock = iso.match(/T(\d{2}:\d{2}:\d{2})(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})$/);
  return clock?.[1] ?? new Date(ms).toLocaleTimeString('en-GB', { hour12: false });
}

export function buildSaveCameraRequestBody(
  draft: NvrCameraDraft,
  editingCamera: NvrCameraItem | null,
): Record<string, unknown> {
  const body: Record<string, unknown> = {
    name: draft.name.trim(),
    enabled: draft.enabled,
    recordingEnabled: draft.recordingEnabled,
    audioEnabled: draft.audioEnabled,
  };
  if (editingCamera) {
    body.id = editingCamera.id;
  }

  const mainUrlTrimmed = draft.mainUrl.trim();
  if (!editingCamera || (draft.mainUrlDirty && mainUrlTrimmed)) {
    body.mainUrl = mainUrlTrimmed;
  }

  const mainPolicy = resolveRtspEditPasswordPolicy({
    isEditing: Boolean(editingCamera),
    originalMaskedUrl: editingCamera?.mainUrlMasked ?? '',
    draftUrl: mainUrlTrimmed,
    urlDirty: draft.mainUrlDirty,
    hasExistingCredentials: editingCamera?.hasMainCredentials ?? false,
    draftUsername: draft.mainUsername,
  });

  if (draft.mainUsername.trim()) {
    body.mainUsername = draft.mainUsername.trim();
  }
  if (draft.mainPassword) {
    body.mainPassword = draft.mainPassword;
    body.keepMainPassword = false;
  } else if (editingCamera && mainPolicy.canKeepExistingPassword) {
    body.keepMainPassword = true;
  }

  const subUrlTrimmed = draft.subUrl.trim();
  if (draft.subCleared) {
    body.subUrl = '';
  } else if (subUrlTrimmed && (!editingCamera || draft.subUrlDirty)) {
    body.subUrl = subUrlTrimmed;
  }
  if (!draft.subCleared) {
    const subPolicy = resolveRtspEditPasswordPolicy({
      isEditing: Boolean(editingCamera),
      originalMaskedUrl: editingCamera?.subUrlMasked ?? '',
      draftUrl: subUrlTrimmed,
      urlDirty: draft.subUrlDirty,
      hasExistingCredentials: editingCamera?.hasSubCredentials ?? false,
      draftUsername: draft.subUsername,
    });
    if (draft.subUsername.trim()) {
      body.subUsername = draft.subUsername.trim();
    }
    if (draft.subPassword) {
      body.subPassword = draft.subPassword;
      body.keepSubPassword = false;
    } else if (editingCamera && subPolicy.canKeepExistingPassword) {
      body.keepSubPassword = true;
    }
  }

  return body;
}

export function buildProbeCameraRequestBody(
  draft: NvrCameraDraft,
  editingCamera: NvrCameraItem | null,
): Record<string, unknown> {
  const body: Record<string, unknown> = {};
  if (editingCamera) {
    body.cameraId = editingCamera.id;
  }
  const mainUrlTrimmed = draft.mainUrl.trim();
  if (!editingCamera || (draft.mainUrlDirty && mainUrlTrimmed)) {
    body.mainUrl = mainUrlTrimmed;
  }
  if (draft.mainUsername.trim()) {
    body.mainUsername = draft.mainUsername.trim();
  }
  if (draft.mainPassword) {
    body.mainPassword = draft.mainPassword;
  }
  const subUrlTrimmed = draft.subUrl.trim();
  if (draft.subCleared) {
    body.subUrl = '';
  } else if (subUrlTrimmed && (!editingCamera || draft.subUrlDirty)) {
    body.subUrl = subUrlTrimmed;
  }
  if (!draft.subCleared) {
    if (draft.subUsername.trim()) {
      body.subUsername = draft.subUsername.trim();
    }
    if (draft.subPassword) {
      body.subPassword = draft.subPassword;
    }
  }
  return body;
}

export function createDemoNvrState(): NvrStatePayload {
  return {
    deviceTimeZone: 'Asia/Shanghai',
    engine: {
      status: 'running',
      pid: 24810,
      uptimeSec: 18420,
      version: 'v0.15.0',
      rssBytes: 51 * 1024 * 1024,
      cpuPercent: 2.8,
      lastError: '',
      poolReady: true,
      storageConfigured: true,
      recordingCount: 142,
      activeCameraCount: 2,
    },
    storage: {
      recordingDir: '/nas/pool0/u10001/data/CameraRecordings',
      deviceTimeZone: 'Asia/Shanghai',
      segmentSeconds: 30,
      poolRoot: '/nas/pool0/u10001/data',
      poolReady: true,
      poolTotalBytes: 15 * 1024 * 1024 * 1024 * 1024,
      poolFreeBytes: 14.2 * 1024 * 1024 * 1024 * 1024,
      recordingsBytes: 18.6 * 1024 * 1024 * 1024,
      retentionDays: 30,
      diskThresholdPercent: 85,
      diskThresholdNotice: '录像超过保留天数或数据池达到使用阈值时，引擎会清理专用录像库内的录像。',
    },
    cameras: [
      {
        id: 'cam-demo-entrance',
        name: '客厅玄关 (TP-LINK TL-IPC43CL)',
        enabled: true,
        recordingEnabled: true,
        online: true,
        recording: true,
        mainUrlMasked: 'rtsp://192.168.1.68:554/***',
        subUrlMasked: 'rtsp://192.168.1.68:554/***',
        hasMainCredentials: true,
        hasSubCredentials: true,
        audioEnabled: true,
        probed: {
          probedAt: '2026-11-30T07:10:00Z',
          main: {
            available: true,
            videoCodec: 'hevc',
            width: 2304,
            height: 1296,
            fps: 15,
            audioCodec: 'pcm_alaw',
            audioSampleRate: 8000,
            audioChannels: 1,
            error: null,
          },
          sub: {
            available: true,
            videoCodec: 'h264',
            width: 640,
            height: 480,
            fps: 15,
            audioCodec: 'pcm_alaw',
            audioSampleRate: 8000,
            audioChannels: 1,
            error: null,
          },
          error: null,
        },
      },
      {
        id: 'cam-demo-balcony',
        name: '南阳台走廊 (H.264 + AAC)',
        enabled: true,
        recordingEnabled: true,
        online: true,
        recording: true,
        mainUrlMasked: 'rtsp://192.168.1.69:554/***',
        subUrlMasked: '',
        hasMainCredentials: true,
        hasSubCredentials: false,
        audioEnabled: true,
        probed: {
          probedAt: '2026-11-30T07:10:02Z',
          main: {
            available: true,
            videoCodec: 'h264',
            width: 1920,
            height: 1080,
            fps: 20,
            audioCodec: 'aac',
            audioSampleRate: 16000,
            audioChannels: 1,
            error: null,
          },
          sub: {
            available: false,
            videoCodec: null,
            width: null,
            height: null,
            fps: null,
            audioCodec: null,
            audioSampleRate: null,
            audioChannels: null,
            error: null,
          },
          error: null,
        },
      },
    ],
    capabilities: {
      hasFfmpeg: true,
      ffmpegVersion: 'ffmpeg version 6.1.1',
      mediaBasePath: '/apps/nvr/media/',
      downloadBridge: {
        androidNormalDownload: true,
        windowsMicroApp: true,
        browserHttp: true,
      },
      officialIpcNotice: '仅管理机主添加的 RTSP 摄像机，米家摄像机由原厂应用管理。',
    },
  };
}

export function createDemoTimeline(cameraId: string, dateStr: string): NvrTimelinePayload {
  const parts = dateStr.split('-').map(Number);
  const day =
    parts.length === 3 && parts.every(Number.isFinite)
      ? new Date(parts[0], parts[1] - 1, parts[2], 0, 0, 0, 0)
      : new Date();
  const baseMs = day.getTime();
  const iso = (offsetMin: number) => new Date(baseMs + offsetMin * 60_000).toISOString();
  const isAlaw = cameraId === 'cam-demo-entrance';
  const segments: NvrTimelineSegment[] = [
    {
      id: `${cameraId}-seg-1`,
      cameraId,
      startTime: iso(480),
      endTime: iso(510),
      durationSec: 1800,
      fileSize: 342 * 1024 * 1024,
      videoCodec: isAlaw ? 'hevc' : 'h264',
      audioCodec: isAlaw ? 'pcm_alaw' : 'aac',
      audioSampleRate: isAlaw ? 8000 : 16000,
      audioChannels: 1,
      finalized: true,
      playUrl: `media/recordings/${cameraId}-seg-1/file?download=0`,
      aacHlsUrl: `media/vod/${cameraId}/playlist.m3u8?from=${encodeURIComponent(iso(480))}&to=${encodeURIComponent(iso(510))}&audio=aac`,
      downloadUrl: `media/recordings/${cameraId}-seg-1/file?download=1`,
    },
    {
      id: `${cameraId}-seg-2`,
      cameraId,
      startTime: iso(510),
      endTime: iso(540),
      durationSec: 1800,
      fileSize: 356 * 1024 * 1024,
      videoCodec: isAlaw ? 'hevc' : 'h264',
      audioCodec: isAlaw ? 'pcm_alaw' : 'aac',
      audioSampleRate: isAlaw ? 8000 : 16000,
      audioChannels: 1,
      finalized: true,
      playUrl: `media/recordings/${cameraId}-seg-2/file?download=0`,
      aacHlsUrl: `media/vod/${cameraId}/playlist.m3u8?from=${encodeURIComponent(iso(510))}&to=${encodeURIComponent(iso(540))}&audio=aac`,
      downloadUrl: `media/recordings/${cameraId}-seg-2/file?download=1`,
    },
    {
      id: `${cameraId}-seg-3`,
      cameraId,
      startTime: iso(780),
      endTime: iso(810),
      durationSec: 1800,
      fileSize: 318 * 1024 * 1024,
      videoCodec: isAlaw ? 'hevc' : 'h264',
      audioCodec: isAlaw ? 'pcm_alaw' : 'aac',
      audioSampleRate: isAlaw ? 8000 : 16000,
      audioChannels: 1,
      finalized: true,
      playUrl: `media/recordings/${cameraId}-seg-3/file?download=0`,
      aacHlsUrl: `media/vod/${cameraId}/playlist.m3u8?from=${encodeURIComponent(iso(780))}&to=${encodeURIComponent(iso(810))}&audio=aac`,
      downloadUrl: `media/recordings/${cameraId}-seg-3/file?download=1`,
    },
  ];
  return {
    cameraId,
    from: iso(0),
    to: iso(1440),
    segments,
    gaps: [
      { startTime: iso(0), endTime: iso(480) },
      { startTime: iso(540), endTime: iso(780) },
      { startTime: iso(810), endTime: iso(1440) },
    ],
  };
}
