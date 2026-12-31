import type { FrontendHostChannel } from './navigation';
import type { NasDownloadBridgeCapabilities } from './nasDownload';
import { buildEndpointUrl, normalizeSafeAssetBase, type WorkbenchRuntimeContext } from './workbenchClient';

export type NvrEngineStatus = 'stopped' | 'starting' | 'running' | 'failed';
export type NvrWorkbenchTab = 'live' | 'playback' | 'recordings' | 'cameras' | 'storage';
export type NvrLiveAudioMode = 'hls_aac' | 'ws_audio';
export type NvrLiveTransportMode = 'hls' | 'flv';
export type NvrQualityMode = 'auto' | 'main' | 'sub';
export type NvrDownloadMode = 'original' | 'compat_aac';

export const NVR_LIVE_QUALITY_STORAGE_KEY = 'xiaomi_nas_nvr_live_quality';

export function isNvrQualityMode(val: unknown): val is NvrQualityMode {
  return val === 'auto' || val === 'main' || val === 'sub';
}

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

export type NvrDownloadBridgeCapabilities = NasDownloadBridgeCapabilities;

export interface NvrCapabilities {
  hasFfmpeg: boolean;
  ffmpegVersion: string | null;
  mediaBasePath: string;
  downloadBridge: NvrDownloadBridgeCapabilities;
  officialIpcNotice: string;
}

export interface NvrLegacyShmFile {
  name: string;
  sizeBytes: number;
}

export interface NvrLegacyShmState {
  count: number;
  files?: NvrLegacyShmFile[];
}

export interface NvrStatePayload {
  deviceTimeZone?: string | null;
  engine: NvrEngineState;
  storage: NvrStorageState;
  cameras: NvrCameraItem[];
  capabilities: NvrCapabilities;
  legacyShm?: NvrLegacyShmState;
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
  canSelectFlv: boolean;
  hasSubStream: boolean;
  hasSelectedStreamAudio: boolean;
  hasMainAudio: boolean;
  canUseHlsAac: boolean;
  canUseWsAudio: boolean;
  hasAudioTrack: boolean;
  effectiveAudioMode: NvrLiveAudioMode | null;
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

export interface NvrDiscoveredCamera {
  id: string;
  ip: string;
  port: number;
  xaddr: string;
  name: string;
  manufacturer: string;
  model: string;
  hardware: string;
  source: 'ws-discovery' | 'ip-scan' | string;
  alreadyAdded: boolean;
  existingCameraId: string | null;
  existingCameraName: string | null;
}

export interface NvrDiscoverResponse {
  mode: 'lan' | 'range' | 'auto';
  scannedHosts: number;
  devices: NvrDiscoveredCamera[];
}

export interface NvrOnvifProfileSummary {
  token: string;
  name: string;
  videoCodec: string | null;
  width: number | null;
  height: number | null;
  fps: number | null;
  role: 'main' | 'sub' | null;
}

export interface NvrOnvifResolveResponse {
  device: {
    ip: string;
    port: number;
    xaddr: string;
    manufacturer: string;
    model: string;
    firmwareVersion: string;
    serialNumber: string;
    suggestedName: string;
  };
  mainUrl: string;
  subUrl: string;
  profiles: NvrOnvifProfileSummary[];
}

export interface NvrOnvifCredentials {
  username: string;
  password: string;
}

export function applyOnvifResolveToDraft(
  draft: NvrCameraDraft,
  resolved: NvrOnvifResolveResponse,
  credentials: NvrOnvifCredentials,
): NvrCameraDraft {
  const username = credentials.username.trim();
  const password = credentials.password;
  const hasSub = Boolean(resolved.subUrl && resolved.subUrl.trim());
  const nextName = draft.name.trim() || resolved.device.suggestedName || `ONVIF ${resolved.device.ip}`;
  return {
    ...draft,
    name: nextName.slice(0, 60),
    mainUrl: resolved.mainUrl.trim(),
    mainUrlDirty: true,
    mainUsername: username,
    mainPassword: password,
    subUrl: hasSub ? resolved.subUrl.trim() : '',
    subUrlDirty: hasSub,
    subCleared: !hasSub,
    subUsername: hasSub ? username : '',
    subPassword: hasSub ? password : '',
  };
}

export function resolveBatchDeviceCredentials(
  deviceId: string,
  shared: NvrOnvifCredentials,
  overrides: Record<string, NvrOnvifCredentials>,
): NvrOnvifCredentials {
  const custom = overrides[deviceId];
  if (custom && (custom.username.trim() || custom.password)) {
    return {
      username: custom.username.trim(),
      password: custom.password,
    };
  }
  return {
    username: shared.username.trim(),
    password: shared.password,
  };
}

export interface NvrBatchDeviceOutcome {
  status: 'pending' | 'saved' | 'error';
  message?: string;
}

export function selectPendingBatchDevices(
  devices: readonly NvrDiscoveredCamera[],
  selectedIds: readonly string[],
  outcomes: Readonly<Record<string, NvrBatchDeviceOutcome>>,
): NvrDiscoveredCamera[] {
  return devices.filter(
    (dev) => selectedIds.includes(dev.id) && outcomes[dev.id]?.status !== 'saved',
  );
}

export function mergePendingBatchOutcomes(
  prevOutcomes: Readonly<Record<string, NvrBatchDeviceOutcome>>,
  pendingDevices: readonly Pick<NvrDiscoveredCamera, 'id'>[],
): Record<string, NvrBatchDeviceOutcome> {
  const next: Record<string, NvrBatchDeviceOutcome> = { ...prevOutcomes };
  for (const dev of pendingDevices) {
    next[dev.id] = { status: 'pending' };
  }
  return next;
}

export interface NvrOnvifSelectionAction {
  mode: 'single' | 'batch';
  isRetryOnly: boolean;
  count: number;
}

export function resolveOnvifSelectionAction(
  selectedDevices: readonly Pick<NvrDiscoveredCamera, 'id'>[],
  outcomes: Readonly<Record<string, NvrBatchDeviceOutcome>>,
  activeResolveMode: 'single' | 'batch' | null = null,
): NvrOnvifSelectionAction {
  const count = selectedDevices.length;
  const isRetryOnly =
    count > 0 && selectedDevices.every((dev) => outcomes[dev.id]?.status === 'error');
  const mode: 'single' | 'batch' =
    activeResolveMode === 'batch' || count > 1 || isRetryOnly ? 'batch' : 'single';
  return { mode, isRetryOnly, count };
}

export function applyBatchDeviceOutcome(
  selectedIds: readonly string[],
  outcomes: Readonly<Record<string, NvrBatchDeviceOutcome>>,
  deviceId: string,
  outcome: NvrBatchDeviceOutcome,
): {
  selectedIds: string[];
  outcomes: Record<string, NvrBatchDeviceOutcome>;
} {
  return {
    selectedIds:
      outcome.status === 'saved'
        ? selectedIds.filter((id) => id !== deviceId)
        : [...selectedIds],
    outcomes: {
      ...outcomes,
      [deviceId]: outcome,
    },
  };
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

/** Resolve an exact local time, or the first instant of a calendar day for playback. */
function recordingZonedInstant(wallMs: number, timeZone: string, dayBoundary: boolean): number | null {
  const formatter = new Intl.DateTimeFormat('en-GB', { timeZone, year: 'numeric', month: '2-digit',
    day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' });
  const localMs = (instant: number) => {
    const parts = Object.fromEntries(formatter.formatToParts(instant).map((part) => [part.type, part.value]));
    return Date.UTC(+parts.year, +parts.month - 1, +parts.day, +parts.hour, +parts.minute, +parts.second);
  };
  // Sample both offsets around the transition, including non-hour shifts.
  const dayMs = 86400000;
  const offsets = new Set([-dayMs, 0, dayMs].map(delta => localMs(wallMs + delta) - (wallMs + delta)));
  const possible = [...offsets].map(offsetMs => wallMs - offsetMs);
  const exact = possible.filter(ms => localMs(ms) === wallMs);
  if (exact.length) return exact.length === 1 || dayBoundary ? Math.min(...exact) : null;
  if (!dayBoundary) return null;
  // Midnight lies inside a forward jump. The two offsets bracket the transition;
  // the day starts at the jump itself, not necessarily at 01:00.
  let lo = Math.min(...possible), hi = Math.max(...possible);
  while (hi - lo > 1) {
    const mid = lo + Math.floor((hi - lo) / 2);
    if (localMs(mid) < wallMs) lo = mid; else hi = mid;
  }
  return hi;
}

export function recordingDayStartMs(date: string, zone: string | null | undefined, offsetMinutes: number): number {
  const midnight = Date.parse(`${date}T00:00:00Z`);
  if (zone) {
    try { return recordingZonedInstant(midnight, zone, true)!; }
    catch { /* Some firmware exposes only a fixed UTC offset. */ }
  }
  return midnight - offsetMinutes * 60_000;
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
      const ms = recordingZonedInstant(wallMs, timeZone, false);
      return ms === null ? null : new Date(ms).toISOString();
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

export function buildNvrPageNumbers(page: number, total: number, level: number): (number | string)[] {
  const pages = new Set([1, page, total]);
  if (level >= 1) {
    pages.add(page - 1);
    pages.add(page + 1);
  }
  if (level >= 2) {
    pages.add(2);
    pages.add(total - 1);
  }
  if (level >= 3) {
    pages.add(page - 2);
    pages.add(page + 2);
  }
  const result: (string | number)[] = [];
  let last = 0;
  for (const n of [...pages].filter((value) => value > 0 && value <= total).sort((a, b) => a - b)) {
    if (last && n > last + 1) result.push(`gap-${n}`);
    result.push(n);
    last = n;
  }
  return result;
}

export function selectVisibleNvrPageItems(
  page: number,
  totalPages: number,
  availableWidth: number,
): { compact: boolean; items: (number | string)[] } {
  const last = Math.max(1, totalPages);
  const clampedPage = Math.max(1, Math.min(last, page));
  const narrow = availableWidth > 0 && availableWidth < 260;
  const gap = narrow ? 2 : 4;
  const minBtn = narrow ? 28 : 32;
  const ellipsisWidth = narrow ? 12 : 16;
  const measureItems = (items: (number | string)[]): number =>
    items.reduce<number>(
      (sum, item) => sum + (typeof item === 'number' ? Math.max(minBtn, String(item).length * 9 + 14) : ellipsisWidth),
      0,
    ) + Math.max(0, items.length - 1) * gap;

  const level0 = buildNvrPageNumbers(clampedPage, last, 0);
  if (availableWidth > 0 && measureItems(level0) > availableWidth) {
    return { compact: true, items: [] };
  }

  let chosen = level0;
  for (let level = 1; level <= 3; level++) {
    const candidate = buildNvrPageNumbers(clampedPage, last, level);
    if (availableWidth > 0 && measureItems(candidate) > availableWidth) break;
    chosen = candidate;
  }
  return { compact: false, items: chosen };
}

/** Shared Chinese notification stage labels published by NVR tasks. */
export const NVR_NOTIFICATION_STAGES = {
  preparing: '正在准备',
  exporting: '正在导出',
  scanningCleanup: '正在扫描清理',
  completed: '已完成',
  downloadFailed: '下载失败',
  exportFailed: '导出失败',
  cleanupFailed: '清理失败',
} as const;
