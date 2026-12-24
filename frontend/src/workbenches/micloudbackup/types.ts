export interface MiCloudAccountSummary {
  accountId: string;
  maskedUserId: string;
  nickname: string;
  status: 'ok' | 'auth_expired' | 'error' | string;
  loginMethod: 'qr' | 'password' | 'import' | string;
  quotaUsedBytes: number | null;
  quotaTotalBytes: number | null;
  quotaLevel: string;
  quotaStatus: string;
  e2eeStatus: 'open' | 'close' | 'closed' | 'unknown' | string;
  e2eeUnlocked: boolean;
  maxAppKeyVersion: string | null;
  localMaxAppKeyVersion: string | null;
  lastCheckAt: number | null;
  lastError: string;
}

export interface MiCloudAlbumItem {
  albumId: string;
  name: string;
  count: number;
  isShared: boolean;
  isSystem: boolean;
}

export interface MiCloudPrivateAlbumSummary {
  present: boolean;
  albumId: string;
  name: string;
  count: number;
}

export interface MiCloudTaskProgress {
  phase: string;
  currentFile: string;
  downloaded: number;
  skipped: number;
  failed: number;
  bytes: number;
  processed?: number;
  totalItems?: number | null;
  percent?: number | null;
}

export type MiCloudSchedule = 'manual' | '1h' | '6h' | '12h' | '24h' | 'daily';
export type MiCloudDirPreset = 'album_flat' | 'album_ym';

export interface MiCloudTaskSummary {
  id: string;
  name: string;
  accountId: string;
  accountLabel: string;
  taskType: 'gallery';
  targetDir: string;
  selectedAlbumIds: string[];
  selectedSharedAlbumIds: string[];
  includePrivateAlbum: boolean;
  privateParentPath: string;
  privateFolderName: string;
  privateHideDot: boolean;
  privateEffectivePath: string;
  dirPreset: MiCloudDirPreset;
  schedule: MiCloudSchedule;
  dailyTime: string;
  speedLimitKBps: number;
  exifBackfillJpeg: boolean;
  enabled: boolean;
  syncedCount: number;
  failedCount: number;
  lastRunAt: number | null;
  lastRunStatus: string;
  lastRunMessage: string;
  runtimeState: 'idle' | 'queued' | 'running';
  progress: MiCloudTaskProgress | null;
}

export interface MiCloudRunRecord {
  runId: string;
  taskId: string;
  accountId: string;
  taskName: string;
  triggerType: string;
  status: string;
  startedAt: number;
  finishedAt: number | null;
  downloadedCount: number;
  skippedCount: number;
  failedCount: number;
  bytesTransferred: number;
  message: string;
}

export interface MiCloudFailedItem {
  itemId: string;
  albumId: string;
  isShared: boolean;
  fileName: string;
  errorCode: string;
  errorMessage: string;
  attempts: number;
  updatedAt: number;
}

export interface MiCloudStateResponse {
  ok: boolean;
  defaultDataRoot: string;
  queue: {
    activeTaskId: string | null;
    queuedTaskIds: string[];
  };
  accounts: MiCloudAccountSummary[];
  tasks: MiCloudTaskSummary[];
  recentRuns: MiCloudRunRecord[];
}

export function formatBytes(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined || !Number.isFinite(bytes) || bytes < 0) {
    return '—';
  }
  if (bytes === 0) return '0 B';
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`;
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GiB`;
}

export function formatTimestamp(ts: number | null | undefined): string {
  if (!ts || !Number.isFinite(ts)) return '从未';
  try {
    return new Date(ts * 1000).toLocaleString('zh-CN', { hour12: false });
  } catch {
    return '—';
  }
}

export function scheduleLabel(schedule: MiCloudSchedule, dailyTime?: string): string {
  switch (schedule) {
    case 'manual':
      return '仅手动';
    case '1h':
      return '每 1 小时';
    case '6h':
      return '每 6 小时';
    case '12h':
      return '每 12 小时';
    case '24h':
      return '每 24 小时';
    case 'daily':
      return `每日 ${dailyTime || '03:00'}`;
    default:
      return schedule;
  }
}

export function runStatusMeta(status: string): { label: string; tone: 'success' | 'primary' | 'warning' | 'danger' | 'neutral' } {
  switch (status) {
    case 'succeeded':
      return { label: '成功', tone: 'success' };
    case 'running':
      return { label: '运行中', tone: 'primary' };
    case 'queued':
      return { label: '排队中', tone: 'primary' };
    case 'partial':
      return { label: '部分失败', tone: 'warning' };
    case 'e2ee_required':
      return { label: '需解锁 E2EE', tone: 'warning' };
    case 'auth_expired':
      return { label: '登录已过期', tone: 'danger' };
    case 'cancelled':
      return { label: '已停止', tone: 'neutral' };
    case 'failed':
      return { label: '失败', tone: 'danger' };
    default:
      return { label: status || '空闲', tone: 'neutral' };
  }
}
