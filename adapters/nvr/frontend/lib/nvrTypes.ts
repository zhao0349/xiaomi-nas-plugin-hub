import type { NasDownloadBridgeCapabilities } from '../../../../frontend/src/lib/nasDownload';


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
  maxArchiveGb?: number | null;
  diskThresholdPercent: number;
  diskThresholdNotice: string;
  deviceTimeZone?: string;
  segmentSeconds?: number;
  archiveLayoutAvailable?: boolean;
  updatedAt?: string;
}

export interface NvrAlertsConfig {
  enabled: boolean;
  engineExit: boolean;
  cameraOffline: boolean;
  motionDetected: boolean;
  storageQuota: boolean;
  cooldownMinutes: number;
  webhookUrl: string;
}

export const DEFAULT_NVR_ALERTS_CONFIG: NvrAlertsConfig = {
  enabled: true,
  engineExit: true,
  cameraOffline: true,
  motionDetected: false,
  storageQuota: false,
  cooldownMinutes: 5,
  webhookUrl: '',
};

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
  retentionDays?: number | null;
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
  alerts?: NvrAlertsConfig;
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
  retentionDays?: string;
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



export interface NvrBatchDeviceOutcome {
  status: 'pending' | 'saved' | 'error';
  message?: string;
}



export interface NvrOnvifSelectionAction {
  mode: 'single' | 'batch';
  isRetryOnly: boolean;
  count: number;
}


export const NVR_LIVE_GRID_PAGE_SIZE = 4;

export interface NvrLiveGridPage<T> {
  items: T[];
  page: number;
  totalPages: number;
  totalEnabled: number;
  startIndex: number;
  endIndex: number;
}


export const NVR_NOTIFICATION_STAGES = {
  preparing: '正在准备',
  exporting: '正在导出',
  scanningCleanup: '正在扫描清理',
  completed: '已完成',
  downloadFailed: '下载失败',
  exportFailed: '导出失败',
  cleanupFailed: '清理失败',
} as const;
