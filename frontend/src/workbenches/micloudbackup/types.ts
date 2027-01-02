import { formatByteSize } from '../../lib/byteFormat';
import { formatUnixTimestamp } from '../../lib/timeFormat';
import type { MiCloudRunHistoryLimit } from './filters';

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
  realtimeStatus?: MiCloudRealtimeStatus;
  realtimeLastEventAt?: number | null;
}

export type MiCloudRealtimeStatus =
  | 'disabled'
  | 'connecting'
  | 'connected'
  | 'reconnecting'
  | 'auth_expired';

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
  mode?: string;
  reused?: number;
  conflicts?: number;
}

export type MiCloudTaskType =
  | 'gallery'
  | 'recorder'
  | 'drive'
  | 'note'
  | 'contact'
  | 'sms'
  | 'calllog';
export type MiCloudDriveScope = 'all' | 'selected';
export type MiCloudDriveSyncMode = 'smart' | 'append_only' | 'strict';
export type MiCloudRecorderCategory = 'recorder' | 'phonecall' | 'fm' | 'app';
export type MiCloudSchedule = 'manual' | '1h' | '6h' | '12h' | '24h' | 'daily';
export type MiCloudGalleryDirPreset = 'album_flat' | 'album_ym' | 'ym_flat' | 'ym_album' | 'album_ym_dash';
export type MiCloudRecorderDirPreset = 'category_ym' | 'category_flat' | 'ym_category' | 'ym_flat' | 'flat';
export type MiCloudDirPreset = MiCloudGalleryDirPreset | MiCloudRecorderDirPreset;
export type MiCloudMediaFilter = 'all' | 'image' | 'video';

export interface MiCloudDriveFolderItem {
  folderId: string;
  name: string;
  modifyTime: number;
}

export interface MiCloudDriveFoldersResp {
  folders: MiCloudDriveFolderItem[];
  rootFileCount: number;
  totalRootCount: number;
}

export interface MiCloudRecorderCategoryItem {
  category: MiCloudRecorderCategory;
  label: string;
  count: number;
}

export interface MiCloudRecorderSummaryResp {
  totalCount: number;
  categories: MiCloudRecorderCategoryItem[];
}

export interface MiCloudNoteFolderItem {
  folderId: string;
  name: string;
  count: number;
}

export interface MiCloudNoteSummaryResp {
  noteCount: number;
  folderCount: number;
  privateNoteCount: number;
  todoCount: number;
  folders: MiCloudNoteFolderItem[];
}
export type MiCloudVerifyMode = 'quick' | 'deep';
export type MiCloudVerifyStatus = 'missing' | 'size_mismatch' | 'sha1_mismatch' | 'unreadable';
export type MiCloudRepairAction = 'redownload' | 'overwrite' | 'copy' | 'forget';

export interface MiCloudVerifySummary {
  taskId: string;
  mode: MiCloudVerifyMode;
  status: string;
  checkedAt: number;
  totalChecked: number;
  okCount: number;
  missingCount: number;
  mismatchCount: number;
  suspectedCorruptedCount: number;
  unreadableCount: number;
  prunedDeletedCount?: number;
  truncated: boolean;
}

export interface MiCloudVerifyItem {
  itemId: string;
  albumId: string;
  isShared: boolean;
  fileName: string;
  relPath: string;
  logicalPath: string;
  status: MiCloudVerifyStatus;
  expectedSize: number;
  actualSize: number | null;
  suspectedCorrupted: boolean;
  defaultAction: MiCloudRepairAction | 'skip';
  cloudDeleted?: boolean;
  error?: string;
}

export interface MiCloudVerifyReport extends MiCloudVerifySummary {
  items: MiCloudVerifyItem[];
}

export interface MiCloudTaskSummary {
  id: string;
  name: string;
  accountId: string;
  accountLabel: string;
  taskType: MiCloudTaskType;
  targetDir: string;
  selectedAlbumIds: string[];
  selectedSharedAlbumIds: string[];
  selectedCategories?: MiCloudRecorderCategory[];
  includePrivateAlbum: boolean;
  privateParentPath: string;
  privateFolderName: string;
  privateHideDot: boolean;
  privateEffectivePath: string;
  dirPreset: MiCloudDirPreset;
  mediaFilter?: MiCloudMediaFilter;
  xmpSidecar?: boolean;
  metadataSidecar?: boolean;
  audioTagBackfillMp3?: boolean;
  schedule: MiCloudSchedule;
  dailyTime: string;
  speedLimitKBps: number;
  exifBackfillJpeg: boolean;
  realtimeEnabled?: boolean;
  driveScope?: MiCloudDriveScope;
  selectedDriveFolderIds?: string[];
  includeDriveRootFiles?: boolean;
  driveSyncMode?: MiCloudDriveSyncMode;
  includeTodo?: boolean;
  noteArchiveHistory?: boolean;
  includePrivateNotes?: boolean;
  contactSnapshotRetention?: number;
  smsIncludeLocked?: boolean;
  smsExportMarkdown?: boolean;
  smsExportCsv?: boolean;
  smsLookupContacts?: boolean;
  calllogExportCsv?: boolean;
  calllogLookupContacts?: boolean;
  enabled: boolean;
  syncedCount: number;
  failedCount: number;
  lastVerifySummary?: MiCloudVerifySummary | null;
  lastRunAt: number | null;
  lastRunStatus: string;
  lastRunMessage: string;
  blockedCode?: string;
  blockedReason?: string;
  rebuildPending?: boolean;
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
  localOnlyReportPath?: string | null;
}

export type MiCloudRebuildDecision = 'keep_cloud' | 'keep_local' | 'keep_both';

export interface MiCloudFailedItem {
  itemId: string;
  albumId: string;
  isShared: boolean;
  fileName: string;
  errorCode: string;
  errorMessage: string;
  isRebuildConflict?: boolean;
  relPath?: string;
  allowedDecisions?: MiCloudRebuildDecision[];
  anchorItemId?: string;
  dependsOnItemIds?: string[];
  attempts: number;
  updatedAt: number;
}

export interface MiCloudStateResponse {
  ok: boolean;
  inPlaceRebuildAvailable?: boolean;
  defaultDataRoot: string;
  runHistoryLimit?: MiCloudRunHistoryLimit;
  queue: {
    activeTaskId: string | null;
    queuedTaskIds: string[];
  };
  accounts: MiCloudAccountSummary[];
  tasks: MiCloudTaskSummary[];
  recentRuns: MiCloudRunRecord[];
}

export function formatBytes(bytes: number | null | undefined): string {
  return formatByteSize(bytes, {
    units: ['B', 'KiB', 'MiB', 'GiB'],
    invalidFallback: '—',
    decimals: (_value, unitIndex) => (unitIndex >= 3 ? 2 : 1),
  });
}

export function formatTimestamp(ts: number | null | undefined): string {
  return formatUnixTimestamp(ts, { allowNegative: true, invalidFallback: '从未', nanFallback: '—' });
}

export function formatIsoTimestamp(ts: number | null | undefined): string | null {
  if (!ts || !Number.isFinite(ts)) return null;
  const d = new Date(ts * 1000);
  if (Number.isNaN(d.getTime())) return null;
  const iso = d.toISOString();
  return /^\d{4,}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$/.test(iso) ? iso : null;
}

export function formatCompactTimestamp(ts: number | null | undefined, nowMs: number = Date.now()): string {
  return formatUnixTimestamp(ts, {
    style: 'compact',
    allowNegative: true,
    invalidFallback: '从未',
    nanFallback: '—',
    nowMs,
  });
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

/** Preserve exact integer settings: zero means unlimited for both limits. */
export function parseTaskLimit(raw: unknown, maximum: number): number | null {
  if (typeof raw !== 'number' && !(typeof raw === 'string' && /^[+-]?\d+$/.test(raw.trim()))) return null;
  const value = Number(raw);
  return Number.isInteger(value) && value >= 0 && value <= maximum ? value : null;
}

export function taskTypeLabel(taskType?: MiCloudTaskType | string): string {
  switch (taskType) {
    case 'recorder':
      return '云录音';
    case 'drive':
      return '云盘';
    case 'note':
      return '云笔记';
    case 'contact':
      return '通讯录';
    case 'sms':
      return '短信';
    case 'calllog':
      return '通话记录';
    case 'gallery':
    default:
      return '云相册';
  }
}

export function isRealtimeSupportedTaskType(taskType?: MiCloudTaskType | string): boolean {
  return (
    taskType === 'gallery' ||
    taskType === 'drive' ||
    taskType === 'note' ||
    taskType === 'contact' ||
    taskType === 'sms' ||
    !taskType
  );
}

export function driveSyncModeLabel(mode?: MiCloudDriveSyncMode | string): string {
  switch (mode) {
    case 'append_only':
      return '只增不减';
    case 'strict':
      return '严格同步';
    case 'smart':
    default:
      return '智能备份';
  }
}

export function driveSyncModeDesc(mode: MiCloudDriveSyncMode): string {
  switch (mode) {
    case 'append_only':
      return '云端重命名或移动时，保留原位置旧文件并在新位置再存一份副本；文件内容修改时，旧版归档至 _history/ 后写入新版；云端删除绝不删本地。';
    case 'strict':
      return '云端重命名或移动时，若本地旧文件未被修改则直接迁移到新路径；文件内容修改时直接覆盖为最新云端版本（不保留 _history/ 旧版）；云端删除仍绝不删本地。';
    case 'smart':
    default:
      return '云端重命名或移动时，若本地旧文件未被修改则原子迁移至新路径（避免双份冗余）；文件内容修改时，将旧版归档至 _history/ 后写入新版；云端删除绝不删本地。';
  }
}

export function formatDriveScopeSummary(task: Pick<MiCloudTaskSummary, 'driveScope' | 'selectedDriveFolderIds' | 'includeDriveRootFiles'>): string {
  if ((task.driveScope || 'all') !== 'selected') {
    return '全盘备份（不含私密文件夹）';
  }
  const count = (task.selectedDriveFolderIds || []).length;
  const withRoot = Boolean(task.includeDriveRootFiles);
  if (count > 0 && withRoot) {
    return `已选 ${count} 个顶层文件夹 + 根目录文件`;
  }
  if (count > 0) {
    return `已选 ${count} 个顶层文件夹`;
  }
  if (withRoot) {
    return '仅根目录散落文件';
  }
  return '未选择范围';
}

export function recorderCategoryLabel(category: MiCloudRecorderCategory | string): string {
  switch (category) {
    case 'recorder':
      return '普通录音';
    case 'phonecall':
      return '通话录音';
    case 'fm':
      return 'FM 录音';
    case 'app':
      return '应用录音';
    default:
      return String(category || '普通录音');
  }
}

export function formatRecorderCategoriesSummary(categories?: MiCloudRecorderCategory[]): string {
  const list = categories && categories.length > 0 ? categories : (['recorder', 'phonecall', 'fm', 'app'] as MiCloudRecorderCategory[]);
  if (list.length === 4) {
    return '全部 4 类（普通 / 通话 / FM / 应用）';
  }
  return list.map((c) => recorderCategoryLabel(c)).join('、');
}

export function dirPresetLabel(preset: MiCloudDirPreset | string | undefined, taskType?: MiCloudTaskType): string {
  switch (preset) {
    case 'album_ym':
      return '相册名 / 年 / 月 / 文件名';
    case 'ym_flat':
      return taskType === 'recorder' ? '年-月 / 文件名' : '年 / 月 / 文件名';
    case 'ym_album':
      return '年 / 月 / 相册名 / 文件名';
    case 'album_ym_dash':
      return '相册名 / 年-月 / 文件名';
    case 'category_ym':
      return '分类 / 年-月 / 文件名';
    case 'category_flat':
      return '分类 / 文件名';
    case 'ym_category':
      return '年-月 / 分类 / 文件名';
    case 'flat':
      return '平铺目录';
    case 'album_flat':
    default:
      return '相册名 / 文件名';
  }
}

export function mediaFilterLabel(filter: MiCloudMediaFilter | string | undefined): string {
  switch (filter) {
    case 'image':
      return '仅图片';
    case 'video':
      return '仅视频';
    case 'all':
    default:
      return '图片和视频';
  }
}

export function triggerLabel(triggerType: string): string {
  switch (triggerType) {
    case 'schedule':
      return '定时';
    case 'realtime':
      return '实时';
    case 'retry':
      return '重试';
    case 'rebuild':
    case 'rebuild_sync':
      return '重建';
    case 'resolve_conflicts':
      return '处理冲突';
    case 'verify':
      return '校验';
    case 'repair':
      return '补拉';
    case 'manual':
    default:
      return '手动';
  }
}

export function realtimeStatusMeta(
  status?: string,
): { label: string; tone: 'success' | 'primary' | 'warning' | 'danger' | 'neutral' } | null {
  switch (status) {
    case 'connected':
      return { label: '实时监听中', tone: 'success' };
    case 'connecting':
      return { label: '实时连接中', tone: 'primary' };
    case 'reconnecting':
      return { label: '实时重连中', tone: 'warning' };
    case 'auth_expired':
      return { label: '实时需重登', tone: 'danger' };
    case 'disabled':
    default:
      return null;
  }
}


export * from './recoveryGuidance';
export * from './filters';
