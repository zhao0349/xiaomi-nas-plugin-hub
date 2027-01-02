import { formatByteSize } from '../../lib/byteFormat';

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
  if (!ts || !Number.isFinite(ts)) return '从未';
  try {
    const d = new Date(ts * 1000);
    if (Number.isNaN(d.getTime())) return '—';
    return d.toLocaleString('zh-CN', { hour12: false });
  } catch {
    return '—';
  }
}

export function formatIsoTimestamp(ts: number | null | undefined): string | null {
  if (!ts || !Number.isFinite(ts)) return null;
  const d = new Date(ts * 1000);
  if (Number.isNaN(d.getTime())) return null;
  const iso = d.toISOString();
  return /^\d{4,}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$/.test(iso) ? iso : null;
}

export function formatCompactTimestamp(ts: number | null | undefined, nowMs: number = Date.now()): string {
  if (!ts || !Number.isFinite(ts)) return '从未';
  const d = new Date(ts * 1000);
  if (Number.isNaN(d.getTime())) return '—';
  const pad = (n: number) => String(n).padStart(2, '0');
  const mm = pad(d.getMonth() + 1);
  const dd = pad(d.getDate());
  const hh = pad(d.getHours());
  const min = pad(d.getMinutes());
  const ref = new Date(nowMs);
  if (d.getFullYear() === ref.getFullYear()) {
    return `${mm}-${dd} ${hh}:${min}`;
  }
  return `${d.getFullYear()}-${mm}-${dd} ${hh}:${min}`;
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

export interface MiCloudFailedRecoveryGuidance {
  reason: string;
  action: string;
}

const FAILED_ITEM_RECOVERY_MAP: Record<string, MiCloudFailedRecoveryGuidance> = {
  BLOCK_DOWNLOAD_FAILED: {
    reason: '分块下载未完成',
    action: '请按上方错误详情排查后重试。',
  },
  BLOCK_HTTP_ERROR: {
    reason: '分块下载返回 HTTP 异常',
    action: '云端链路波动或临时限流可能导致失败，建议稍后点击“重试全部失败项”。',
  },
  BLOCK_SHA1_MISMATCH: {
    reason: '分块内容校验不一致',
    action: '传输过程中可能出现数据损坏，建议点击“重试全部失败项”重新下载。',
  },
  FILE_SHA1_MISMATCH: {
    reason: '完整文件校验不一致',
    action: '下载后的文件与云端摘要不符，建议点击“重试全部失败项”重新拉取。',
  },
  NETWORK_ERROR: {
    reason: '网络连接异常或请求超时',
    action: '请确认 NAS 网络连通后点击“重试全部失败项”。',
  },
  STORAGE_META_FAILED: {
    reason: '读取云端存储元数据失败',
    action: '可能是云端接口临时波动或登录态失效，建议稍后重试或刷新账号状态。',
  },
  DOWNLOAD_FAILED: {
    reason: '文件下载失败',
    action: '建议检查网络与目标磁盘空间后点击“重试全部失败项”。',
  },
  TARGET_NAME_CONFLICT: {
    reason: '目标目录存在同名文件冲突',
    action: '请检查 NAS 目标目录中的同名文件后，再点击“重试全部失败项”。',
  },
  NOTE_NAME_CONFLICT: {
    reason: '云笔记导出文件名冲突',
    action: '请检查目标目录中的同名笔记文件，确认无需保留冲突后重试。',
  },
  TODO_WRITE_FAILED: {
    reason: '待办事项写入 NAS 失败',
    action: '请检查目标目录权限与剩余空间后点击“重试全部失败项”。',
  },
  CONTACT_AVATAR_FAILED: {
    reason: '联系人头像下载或保存失败',
    action: '联系人主体信息不受影响，可稍后点击“重试全部失败项”补拉头像。',
  },
};

const DEFAULT_FAILED_ITEM_RECOVERY: MiCloudFailedRecoveryGuidance = {
  reason: '本次同步处理未成功',
  action: '建议先点击“重试全部失败项”；若持续失败，请结合上方错误详情排查网络、账号状态或目标目录权限。',
};

export function failedItemRecoveryGuidance(errorCode?: string | null): MiCloudFailedRecoveryGuidance {
  const key = (errorCode || '').trim().toUpperCase();
  return FAILED_ITEM_RECOVERY_MAP[key] ?? DEFAULT_FAILED_ITEM_RECOVERY;
}

export function formatFailedItemRecoveryHint(errorCode?: string | null): string {
  const { reason, action } = failedItemRecoveryGuidance(errorCode);
  return `建议操作：${reason}，${action}`;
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
    case 'interrupted':
      return { label: '运行中断', tone: 'warning' };
    case 'failed':
      return { label: '失败', tone: 'danger' };
    default:
      return { label: status || '空闲', tone: 'neutral' };
  }
}

export interface MiCloudAccountFilterOption {
  value: string;
  label: string;
  description?: string;
}

export interface MiCloudAccountFilterState {
  showPicker: boolean;
  effectiveAccountId: string;
  isFilteredToSingleOfMany: boolean;
  triggerText: string;
  options: MiCloudAccountFilterOption[];
}

export function deriveAccountFilterState(
  accounts: readonly MiCloudAccountSummary[],
  rawAccountFilter: string,
): MiCloudAccountFilterState {
  if (accounts.length === 0) {
    return {
      showPicker: false,
      effectiveAccountId: 'all',
      isFilteredToSingleOfMany: false,
      triggerText: '全部账号',
      options: [],
    };
  }
  if (accounts.length === 1) {
    const acct = accounts[0];
    const displayName = acct.nickname || acct.maskedUserId;
    return {
      showPicker: true,
      effectiveAccountId: acct.accountId,
      isFilteredToSingleOfMany: false,
      triggerText: displayName,
      options: [
        {
          value: acct.accountId,
          label: acct.nickname,
          description: `ID：${acct.maskedUserId}`,
        },
      ],
    };
  }
  const matched =
    rawAccountFilter !== 'all'
      ? accounts.find((a) => a.accountId === rawAccountFilter) ?? null
      : null;
  const effectiveAccountId = matched ? matched.accountId : 'all';
  return {
    showPicker: true,
    effectiveAccountId,
    isFilteredToSingleOfMany: matched !== null,
    triggerText: matched ? matched.nickname || matched.maskedUserId : '全部账号',
    options: [
      {
        value: 'all',
        label: '全部小米账号',
        description: `共 ${accounts.length} 个账号`,
      },
      ...accounts.map((a) => ({
        value: a.accountId,
        label: a.nickname,
        description: `ID：${a.maskedUserId}`,
      })),
    ],
  };
}

export function filterTasksByAccount(
  tasks: readonly MiCloudTaskSummary[],
  accounts: readonly MiCloudAccountSummary[],
  effectiveAccountId: string,
): MiCloudTaskSummary[] {
  if (effectiveAccountId === 'all') {
    return [...tasks];
  }
  if (accounts.length === 1) {
    const knownAccountId = accounts[0].accountId;
    return tasks.filter((t) => t.accountId === effectiveAccountId || t.accountId !== knownAccountId);
  }
  return tasks.filter((t) => t.accountId === effectiveAccountId);
}

export function filterRunsByAccount(
  runs: readonly MiCloudRunRecord[],
  accounts: readonly MiCloudAccountSummary[],
  effectiveAccountId: string,
): MiCloudRunRecord[] {
  if (effectiveAccountId === 'all') {
    return [...runs];
  }
  if (accounts.length === 1) {
    const knownAccountId = accounts[0].accountId;
    return runs.filter((r) => r.accountId === effectiveAccountId || r.accountId !== knownAccountId);
  }
  return runs.filter((r) => r.accountId === effectiveAccountId);
}

export type MiCloudRunStatusFilter = 'all' | 'completed' | 'error';
export type MiCloudRunHistoryLimit = 30 | 50 | 100;
export const MICLOUD_RUN_HISTORY_LIMITS = [30, 50, 100] as const;

export function normalizeRunHistoryLimit(raw: unknown): MiCloudRunHistoryLimit {
  if (raw === 50) return 50;
  if (raw === 100) return 100;
  return 30;
}

export function classifyRunStatusBucket(
  run: Pick<MiCloudRunRecord, 'status' | 'failedCount'>,
): 'completed' | 'error' | 'other' {
  const failedCount = typeof run.failedCount === 'number' && Number.isFinite(run.failedCount) ? run.failedCount : 0;
  if (
    run.status === 'failed' ||
    run.status === 'interrupted' ||
    run.status === 'partial' ||
    run.status === 'auth_expired' ||
    run.status === 'e2ee_required' ||
    failedCount > 0
  ) {
    return 'error';
  }
  if (run.status === 'succeeded') {
    return 'completed';
  }
  return 'other';
}

export function filterRunsByStatus(
  runs: readonly MiCloudRunRecord[],
  statusFilter: MiCloudRunStatusFilter,
): MiCloudRunRecord[] {
  if (statusFilter === 'all') {
    return [...runs];
  }
  return runs.filter((r) => classifyRunStatusBucket(r) === statusFilter);
}

export function shouldAllowRunMessageExpand(message: string | null | undefined): boolean {
  const trimmed = (message || '').trim();
  return trimmed.length > 0 && (trimmed.includes('\n') || trimmed.length > 36);
}

export type MiCloudBatchTaskAction = 'run' | 'retry_failed' | 'verify_quick' | 'verify_deep' | 'delete';

export interface MiCloudRetryFailedResponse {
  queued?: boolean;
  alreadyRunning?: boolean;
  alreadyQueued?: boolean;
  rebuildPending?: boolean;
  skipped?: boolean;
  reason?: string;
  mode?: string;
}

export type MiCloudBatchRetryFailedOutcome =
  | { outcome: 'queued' }
  | { outcome: 'skipped_rebuild_pending' }
  | { outcome: 'skipped_active' }
  | { outcome: 'failed'; message: string };

export function classifyBatchRetryFailedResponse(
  resp: MiCloudRetryFailedResponse | null | undefined,
): MiCloudBatchRetryFailedOutcome {
  if (resp?.queued === true && resp.mode === 'retry_failed') {
    return { outcome: 'queued' };
  }
  if (resp?.queued === false && (resp.rebuildPending || resp.reason === 'rebuild_pending')) {
    return { outcome: 'skipped_rebuild_pending' };
  }
  if (resp?.queued === false && (resp.alreadyRunning || resp.alreadyQueued)) {
    return { outcome: 'skipped_active' };
  }
  if (resp?.queued === true) {
    return {
      outcome: 'failed',
      message: '后端未按普通失败项重试入队，请刷新任务状态后检查是否已转为待重建',
    };
  }
  return {
    outcome: 'failed',
    message: '未能加入失败项重试队列',
  };
}

export function resolveBatchTaskStatusMeta(
  task: Pick<MiCloudTaskSummary, 'runtimeState' | 'lastRunStatus' | 'failedCount'>,
): { label: string; tone: 'success' | 'primary' | 'warning' | 'danger' | 'neutral' } {
  const idle = task.runtimeState === 'idle';
  if (idle && task.lastRunStatus === 'succeeded' && task.failedCount > 0) {
    return { label: '上次运行成功', tone: 'warning' };
  }
  return runStatusMeta(idle ? task.lastRunStatus : task.runtimeState);
}

export function toggleTaskSelection(selectedIds: readonly string[], taskId: string): string[] {
  if (selectedIds.includes(taskId)) {
    return selectedIds.filter((id) => id !== taskId);
  }
  return [...selectedIds, taskId];
}

export function invertTaskSelection(
  allTaskIds: readonly string[],
  selectedIds: readonly string[],
): string[] {
  const selectedSet = new Set(selectedIds);
  return allTaskIds.filter((id) => !selectedSet.has(id));
}

export function pruneTaskSelection(
  allTaskIds: readonly string[],
  selectedIds: readonly string[],
): string[] {
  const validSet = new Set(allTaskIds);
  return selectedIds.filter((id) => validSet.has(id));
}

export function formatBatchTaskActionToast(
  action: MiCloudBatchTaskAction,
  summary: {
    succeeded: number;
    skippedActive: number;
    failed: number;
    skippedNoFailed?: number;
    skippedRebuildPending?: number;
  },
): string {
  const {
    succeeded,
    skippedActive,
    failed,
    skippedNoFailed = 0,
    skippedRebuildPending = 0,
  } = summary;
  if (action === 'delete') {
    if (succeeded > 0 && failed === 0) {
      return `已删除 ${succeeded} 个备份任务（NAS 已备份文件保持不变）`;
    }
    if (succeeded > 0 && failed > 0) {
      return `已删除 ${succeeded} 个备份任务，${failed} 个删除失败`;
    }
    return `删除失败（${failed} 个任务未能删除）`;
  }
  const label =
    action === 'retry_failed'
      ? '失败项重试队列'
      : action === 'verify_deep'
        ? '深度校验队列'
        : action === 'verify_quick'
          ? '快速校验队列'
          : '备份队列';
  const parts: string[] = [];
  if (succeeded > 0) {
    parts.push(`已将 ${succeeded} 个任务加入${label}`);
  }
  if (skippedActive > 0) {
    parts.push(`${skippedActive} 个已在运行或排队中`);
  }
  if (skippedNoFailed > 0) {
    parts.push(`${skippedNoFailed} 个无失败项已跳过`);
  }
  if (skippedRebuildPending > 0) {
    parts.push(`${skippedRebuildPending} 个待完成重建已跳过`);
  }
  if (failed > 0) {
    parts.push(`${failed} 个失败`);
  }
  return parts.length > 0 ? parts.join('，') : '未执行任何任务操作';
}

export type MiCloudBatchToolbarMode = 'full' | 'collapse-left' | 'collapse-both' | 'stack-compact';

export interface MiCloudBatchToolbarMetrics {
  fullLeftWidth: number;
  compactLeftWidth: number;
  fullRightWidth: number;
  compactRightWidth?: number;
  minGap: number;
}

export function resolveBatchToolbarMode(
  availableWidth: number,
  metrics: MiCloudBatchToolbarMetrics,
): MiCloudBatchToolbarMode {
  if (!Number.isFinite(availableWidth) || availableWidth <= 0) {
    return 'full';
  }
  if (availableWidth >= metrics.fullLeftWidth + metrics.fullRightWidth + metrics.minGap) {
    return 'full';
  }
  if (availableWidth >= metrics.compactLeftWidth + metrics.fullRightWidth + metrics.minGap) {
    return 'collapse-left';
  }
  if (
    typeof metrics.compactRightWidth === 'number' &&
    Number.isFinite(metrics.compactRightWidth) &&
    availableWidth < metrics.compactLeftWidth + metrics.compactRightWidth + metrics.minGap
  ) {
    return 'stack-compact';
  }
  return 'collapse-both';
}

export type MiCloudTaskPrimaryCtaMode = 'create_task' | 'add_account_first';

export interface MiCloudToolbarState {
  showTabCounts: boolean;
  canManageTasks: boolean;
  canCreateTask: boolean;
  canAddAccount: boolean;
  taskPrimaryCtaMode: MiCloudTaskPrimaryCtaMode;
  taskPrimaryCtaLabel: '新建备份任务' | '先添加小米账号';
}

export function deriveMiCloudToolbarState(
  state: Pick<MiCloudStateResponse, 'accounts' | 'tasks' | 'recentRuns'> | null,
): MiCloudToolbarState {
  if (!state) {
    return {
      showTabCounts: false,
      canManageTasks: false,
      canCreateTask: false,
      canAddAccount: false,
      taskPrimaryCtaMode: 'create_task',
      taskPrimaryCtaLabel: '新建备份任务',
    };
  }

  const needsAccountFirst = state.accounts.length === 0;
  return {
    showTabCounts: true,
    canManageTasks: state.tasks.length > 0,
    canCreateTask: true,
    canAddAccount: true,
    taskPrimaryCtaMode: needsAccountFirst ? 'add_account_first' : 'create_task',
    taskPrimaryCtaLabel: needsAccountFirst ? '先添加小米账号' : '新建备份任务',
  };
}

export type MiCloudReadErrorScope = 'state' | 'tasks' | 'accounts';

export interface MiCloudReadErrorState {
  state: string;
  tasks: string;
  accounts: string;
  lastScope: MiCloudReadErrorScope | null;
}

export interface MiCloudActiveReadError {
  scope: MiCloudReadErrorScope;
  message: string;
}

export function createEmptyMiCloudReadErrors(): MiCloudReadErrorState {
  return {
    state: '',
    tasks: '',
    accounts: '',
    lastScope: null,
  };
}

export function applyMiCloudReadFailure(
  prev: MiCloudReadErrorState,
  scope: MiCloudReadErrorScope,
  message: string,
): MiCloudReadErrorState {
  const normalized = message.trim() || '无法读取小米云备份状态';
  return {
    ...prev,
    [scope]: normalized,
    lastScope: scope,
  };
}

export function applyMiCloudReadSuccess(
  prev: MiCloudReadErrorState,
  scope: MiCloudReadErrorScope,
): MiCloudReadErrorState {
  if (scope === 'state') {
    return createEmptyMiCloudReadErrors();
  }
  const next: MiCloudReadErrorState = {
    ...prev,
    [scope]: '',
  };
  if (next.lastScope === scope) {
    next.lastScope = next.state
      ? 'state'
      : next.tasks
        ? 'tasks'
        : next.accounts
          ? 'accounts'
          : null;
  }
  return next;
}

export function getActiveMiCloudReadError(
  errors: MiCloudReadErrorState,
): MiCloudActiveReadError | null {
  if (errors.lastScope) {
    const lastMsg = errors[errors.lastScope].trim();
    if (lastMsg.length > 0) {
      return { scope: errors.lastScope, message: lastMsg };
    }
  }
  for (const scope of ['state', 'tasks', 'accounts'] as const) {
    const msg = errors[scope].trim();
    if (msg.length > 0) {
      return { scope, message: msg };
    }
  }
  return null;
}

export function resolveMiCloudRetryScope(
  activeError: MiCloudActiveReadError | null,
  currentTab: 'tasks' | 'accounts' | 'runs',
  hasState: boolean,
): MiCloudReadErrorScope {
  if (!hasState || !activeError) return 'state';
  if (activeError.scope === 'state') return 'state';
  if (activeError.scope === currentTab) return activeError.scope;
  return 'state';
}
