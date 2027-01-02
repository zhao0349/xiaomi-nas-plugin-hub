import type {
  MiCloudAccountSummary,
  MiCloudAlbumItem,
  MiCloudDirPreset,
  MiCloudDriveSyncMode,
  MiCloudMediaFilter,
  MiCloudPrivateAlbumSummary,
  MiCloudRecorderCategory,
  MiCloudRecorderCategoryItem,
  MiCloudRecorderDirPreset,
  MiCloudSchedule,
  MiCloudTaskSummary,
  MiCloudTaskType,
} from './types';

export interface AlbumsResp {
  albums: MiCloudAlbumItem[];
  privateAlbum: MiCloudPrivateAlbumSummary;
}

export interface StorageDirsResp {
  root: string;
  parent: string;
  directories: string[];
}

export const SCHEDULE_OPTIONS = [
  { value: 'manual' as MiCloudSchedule, label: '仅手动执行' },
  { value: '1h' as MiCloudSchedule, label: '每 1 小时' },
  { value: '6h' as MiCloudSchedule, label: '每 6 小时' },
  { value: '12h' as MiCloudSchedule, label: '每 12 小时' },
  { value: '24h' as MiCloudSchedule, label: '每 24 小时' },
  { value: 'daily' as MiCloudSchedule, label: '每日定时' },
];

export const DIR_PRESET_OPTIONS = [
  { value: 'album_flat' as MiCloudDirPreset, label: '相册名 / 文件名' },
  { value: 'album_ym' as MiCloudDirPreset, label: '相册名 / 年 / 月 / 文件名' },
  { value: 'album_ym_dash' as MiCloudDirPreset, label: '相册名 / 年-月 / 文件名' },
  { value: 'ym_flat' as MiCloudDirPreset, label: '年 / 月 / 文件名' },
  { value: 'ym_album' as MiCloudDirPreset, label: '年 / 月 / 相册名 / 文件名' },
];

export const RECORDER_DIR_PRESET_OPTIONS = [
  { value: 'category_ym' as MiCloudRecorderDirPreset, label: '分类 / 年-月 / 文件名' },
  { value: 'category_flat' as MiCloudRecorderDirPreset, label: '分类 / 文件名' },
  { value: 'ym_category' as MiCloudRecorderDirPreset, label: '年-月 / 分类 / 文件名' },
  { value: 'ym_flat' as MiCloudRecorderDirPreset, label: '年-月 / 文件名' },
  { value: 'flat' as MiCloudRecorderDirPreset, label: '平铺目录' },
];

export const DEFAULT_RECORDER_CATEGORIES: MiCloudRecorderCategory[] = ['recorder', 'phonecall', 'fm', 'app'];

export const FALLBACK_RECORDER_CATEGORY_ITEMS: MiCloudRecorderCategoryItem[] = [
  { category: 'recorder', label: '普通录音', count: 0 },
  { category: 'phonecall', label: '通话录音', count: 0 },
  { category: 'fm', label: 'FM 录音', count: 0 },
  { category: 'app', label: '应用录音', count: 0 },
];

export const MEDIA_FILTER_OPTIONS = [
  { value: 'all' as MiCloudMediaFilter, label: '图片和视频' },
  { value: 'image' as MiCloudMediaFilter, label: '仅图片' },
  { value: 'video' as MiCloudMediaFilter, label: '仅视频' },
];

export const DRIVE_SYNC_MODE_OPTIONS: Array<{ value: MiCloudDriveSyncMode; recommended?: boolean }> = [
  { value: 'smart', recommended: true },
  { value: 'append_only' },
  { value: 'strict' },
];

export const TASK_TYPE_CARD_OPTIONS: Array<{ id: MiCloudTaskType; label: string; desc: string }> = [
  { id: 'gallery', label: '云相册', desc: '照片、视频与可选私密相册隔离备份' },
  { id: 'recorder', label: '云录音', desc: '普通、通话、FM 与应用录音归档' },
  { id: 'drive', label: '云盘', desc: '按原目录树无损备份，支持三种同步模式' },
  { id: 'note', label: '云笔记', desc: 'Markdown + JSON + 附件，可选待办与私密笔记' },
  { id: 'contact', label: '通讯录', desc: '标准 vCard 3.0 + JSON + 头像与历史快照' },
  { id: 'sms', label: '短信', desc: '无损 JSON、CSV 与按联系人对话 Markdown' },
  { id: 'calllog', label: '通话记录', desc: '独立拉取并输出无损 JSON 与 CSV 表格' },
];

export const DEFAULT_TASK_META: Record<MiCloudTaskType, { name: string; dirName: string; placeholder: string }> = {
  gallery: { name: '小米云相册备份', dirName: '小米云相册', placeholder: '例如：主力手机相册备份' },
  recorder: { name: '小米云录音备份', dirName: '小米云录音', placeholder: '例如：主力手机云录音备份' },
  drive: { name: '小米云盘备份', dirName: '小米云盘', placeholder: '例如：小米云盘智能备份' },
  note: { name: '小米云笔记备份', dirName: '小米云笔记', placeholder: '例如：云笔记与待办归档' },
  contact: { name: '小米云通讯录备份', dirName: '小米云通讯录', placeholder: '例如：通讯录快照备份' },
  sms: { name: '小米云短信备份', dirName: '小米云短信', placeholder: '例如：短信对话归档' },
  calllog: { name: '小米云通话记录备份', dirName: '小米云通话记录', placeholder: '例如：通话记录归档' },
};

export function expandsMediaFilter(prev: MiCloudMediaFilter | undefined, next: MiCloudMediaFilter): boolean {
  const from = prev || 'all';
  if (from === 'all') return false;
  return from !== next;
}

export interface TaskModalProps {
  isOpen: boolean;
  editingTask: MiCloudTaskSummary | null;
  accounts: MiCloudAccountSummary[];
  defaultDataRoot: string;
  existingTasks?: MiCloudTaskSummary[];
  inPlaceRebuildAvailable?: boolean;
  onSwitchToEditTask?: (task: MiCloudTaskSummary) => void;
  onClose: () => void;
  onSaved: (cursorReset?: boolean) => void;
  onRebuildSubmitted?: (created: boolean) => void;
}

// The backend appends the chosen directory path to this error. Only its
// leading label is authoritative; a path component may itself say 私密目录.
export function isPrivateDirectoryNotEmptyMessage(message: string): boolean {
  return /^私密(?:相册|笔记)?目录非空/.test(message);
}

export type TaskErrorField = 'name' | 'account' | 'main' | 'private' | 'retention' | 'speed' | 'preset' | 'media' | 'schedule';

export const SAVE_ERROR_FIELDS: Readonly<Record<string, TaskErrorField>> = {
  TASK_INVALID_NAME: 'name',
  ACCOUNT_NOT_FOUND: 'account',
  TASK_INVALID_TARGET: 'main',
  TASK_INVALID_RETENTION: 'retention',
  TASK_INVALID_SPEED: 'speed',
  TASK_INVALID_PRESET: 'preset',
  TASK_INVALID_MEDIA_FILTER: 'media',
  TASK_INVALID_SCHEDULE: 'schedule',
};

