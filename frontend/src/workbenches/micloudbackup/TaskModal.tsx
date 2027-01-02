import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent } from 'react';
import { AdaptivePicker } from '../../components/AdaptivePicker';
import { FolderBrowserModal } from '../../components/FolderBrowserModal';
import { HyperGlassCheckbox } from '../../components/HyperGlassCheckbox';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import { focusIfLost } from '../../components/useModalKeyboardFocus';
import { focusFirstInvalidField } from '../../lib/useFormValidation';
import { HyperGlassNumberInput } from '../../components/HyperGlassNumberInput';
import { ScrollableRegion } from '../../components/ScrollableRegion';
import { SegmentedControl } from '../../components/SegmentedControl';
import { TimePicker } from '../../components/TimePicker';
import {
  MAX_SUBFOLDER_NAME_CHARS,
  MAX_SUBFOLDER_NAME_UTF8_BYTES,
  validateCreateSubfolderInput,
} from '../../lib/pluginWorkbenches';
import { mcbGet, mcbPost, MiCloudApiError } from './client';
import { RebuildModal } from './RebuildModal';
import {
  computeDirectoryConflicts,
  computeIntraTaskPrivateConflict,
  computeTaskOverlaps,
  formatOverlapLabelPreview,
  pathsOverlap,
} from './overlap';
import {
  driveSyncModeDesc,
  driveSyncModeLabel,
  parseTaskLimit,
  taskTypeLabel,
  type MiCloudAccountSummary,
  type MiCloudAlbumItem,
  type MiCloudDirPreset,
  type MiCloudDriveFolderItem,
  type MiCloudDriveFoldersResp,
  type MiCloudDriveScope,
  type MiCloudDriveSyncMode,
  type MiCloudMediaFilter,
  type MiCloudNoteSummaryResp,
  type MiCloudPrivateAlbumSummary,
  type MiCloudRecorderCategory,
  type MiCloudRecorderCategoryItem,
  type MiCloudRecorderDirPreset,
  type MiCloudRecorderSummaryResp,
  type MiCloudSchedule,
  type MiCloudTaskSummary,
  type MiCloudTaskType,
} from './types';

interface AlbumsResp {
  albums: MiCloudAlbumItem[];
  privateAlbum: MiCloudPrivateAlbumSummary;
}

interface StorageDirsResp {
  root: string;
  parent: string;
  directories: string[];
}

const SCHEDULE_OPTIONS = [
  { value: 'manual' as MiCloudSchedule, label: '仅手动执行' },
  { value: '1h' as MiCloudSchedule, label: '每 1 小时' },
  { value: '6h' as MiCloudSchedule, label: '每 6 小时' },
  { value: '12h' as MiCloudSchedule, label: '每 12 小时' },
  { value: '24h' as MiCloudSchedule, label: '每 24 小时' },
  { value: 'daily' as MiCloudSchedule, label: '每日定时' },
];

const DIR_PRESET_OPTIONS = [
  { value: 'album_flat' as MiCloudDirPreset, label: '相册名 / 文件名' },
  { value: 'album_ym' as MiCloudDirPreset, label: '相册名 / 年 / 月 / 文件名' },
  { value: 'album_ym_dash' as MiCloudDirPreset, label: '相册名 / 年-月 / 文件名' },
  { value: 'ym_flat' as MiCloudDirPreset, label: '年 / 月 / 文件名' },
  { value: 'ym_album' as MiCloudDirPreset, label: '年 / 月 / 相册名 / 文件名' },
];

const RECORDER_DIR_PRESET_OPTIONS = [
  { value: 'category_ym' as MiCloudRecorderDirPreset, label: '分类 / 年-月 / 文件名' },
  { value: 'category_flat' as MiCloudRecorderDirPreset, label: '分类 / 文件名' },
  { value: 'ym_category' as MiCloudRecorderDirPreset, label: '年-月 / 分类 / 文件名' },
  { value: 'ym_flat' as MiCloudRecorderDirPreset, label: '年-月 / 文件名' },
  { value: 'flat' as MiCloudRecorderDirPreset, label: '平铺目录' },
];

const DEFAULT_RECORDER_CATEGORIES: MiCloudRecorderCategory[] = ['recorder', 'phonecall', 'fm', 'app'];

const FALLBACK_RECORDER_CATEGORY_ITEMS: MiCloudRecorderCategoryItem[] = [
  { category: 'recorder', label: '普通录音', count: 0 },
  { category: 'phonecall', label: '通话录音', count: 0 },
  { category: 'fm', label: 'FM 录音', count: 0 },
  { category: 'app', label: '应用录音', count: 0 },
];

const MEDIA_FILTER_OPTIONS = [
  { value: 'all' as MiCloudMediaFilter, label: '图片和视频' },
  { value: 'image' as MiCloudMediaFilter, label: '仅图片' },
  { value: 'video' as MiCloudMediaFilter, label: '仅视频' },
];

const DRIVE_SYNC_MODE_OPTIONS: Array<{ value: MiCloudDriveSyncMode; recommended?: boolean }> = [
  { value: 'smart', recommended: true },
  { value: 'append_only' },
  { value: 'strict' },
];

const TASK_TYPE_CARD_OPTIONS: Array<{ id: MiCloudTaskType; label: string; desc: string }> = [
  { id: 'gallery', label: '云相册', desc: '照片、视频与可选私密相册隔离备份' },
  { id: 'recorder', label: '云录音', desc: '普通、通话、FM 与应用录音归档' },
  { id: 'drive', label: '云盘', desc: '按原目录树无损备份，支持三种同步模式' },
  { id: 'note', label: '云笔记', desc: 'Markdown + JSON + 附件，可选待办与私密笔记' },
  { id: 'contact', label: '通讯录', desc: '标准 vCard 3.0 + JSON + 头像与历史快照' },
  { id: 'sms', label: '短信', desc: '无损 JSON、CSV 与按联系人对话 Markdown' },
  { id: 'calllog', label: '通话记录', desc: '独立拉取并输出无损 JSON 与 CSV 表格' },
];

const DEFAULT_TASK_META: Record<MiCloudTaskType, { name: string; dirName: string; placeholder: string }> = {
  gallery: { name: '小米云相册备份', dirName: '小米云相册', placeholder: '例如：主力手机相册备份' },
  recorder: { name: '小米云录音备份', dirName: '小米云录音', placeholder: '例如：主力手机云录音备份' },
  drive: { name: '小米云盘备份', dirName: '小米云盘', placeholder: '例如：小米云盘智能备份' },
  note: { name: '小米云笔记备份', dirName: '小米云笔记', placeholder: '例如：云笔记与待办归档' },
  contact: { name: '小米云通讯录备份', dirName: '小米云通讯录', placeholder: '例如：通讯录快照备份' },
  sms: { name: '小米云短信备份', dirName: '小米云短信', placeholder: '例如：短信对话归档' },
  calllog: { name: '小米云通话记录备份', dirName: '小米云通话记录', placeholder: '例如：通话记录归档' },
};

function expandsMediaFilter(prev: MiCloudMediaFilter | undefined, next: MiCloudMediaFilter): boolean {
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

type TaskErrorField = 'name' | 'account' | 'main' | 'private' | 'retention' | 'speed' | 'preset' | 'media' | 'schedule';

const SAVE_ERROR_FIELDS: Readonly<Record<string, TaskErrorField>> = {
  TASK_INVALID_NAME: 'name',
  ACCOUNT_NOT_FOUND: 'account',
  TASK_INVALID_TARGET: 'main',
  TASK_INVALID_RETENTION: 'retention',
  TASK_INVALID_SPEED: 'speed',
  TASK_INVALID_PRESET: 'preset',
  TASK_INVALID_MEDIA_FILTER: 'media',
  TASK_INVALID_SCHEDULE: 'schedule',
};

function navigateRadioCards(event: KeyboardEvent<HTMLDivElement>) {
  if (event.altKey || event.ctrlKey || event.metaKey) return;
  const cards = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>('button[role="radio"]:not(:disabled)'));
  const current = cards.indexOf(event.target as HTMLButtonElement);
  if (current < 0) return;
  const next = event.key === 'Home' ? 0
    : event.key === 'End' ? cards.length - 1
    : event.key === 'ArrowRight' || event.key === 'ArrowDown' ? (current + 1) % cards.length
    : event.key === 'ArrowLeft' || event.key === 'ArrowUp' ? (current - 1 + cards.length) % cards.length
    : -1;
  if (next < 0) return;
  event.preventDefault();
  cards[next].focus();
  cards[next].click();
}

export function TaskModal({
  isOpen,
  editingTask,
  accounts,
  defaultDataRoot,
  existingTasks,
  inPlaceRebuildAvailable = false,
  onSwitchToEditTask,
  onClose,
  onSaved,
  onRebuildSubmitted,
}: TaskModalProps) {
  const formId = useId();
  const fieldId = (key: string) => formId + '-' + key;
  const saveErrorId = fieldId('save-error');
  const privateErrorId = fieldId('private-error');
  const conflictErrorId = fieldId('directory-conflict');
  const [taskType, setTaskType] = useState<MiCloudTaskType>('gallery');
  const [name, setName] = useState('');
  const [accountId, setAccountId] = useState('');
  const [targetDir, setTargetDir] = useState('');
  const [selectedAlbums, setSelectedAlbums] = useState<string[]>([]);
  const [selectedShared, setSelectedShared] = useState<string[]>([]);
  const [selectedCategories, setSelectedCategories] = useState<MiCloudRecorderCategory[]>(DEFAULT_RECORDER_CATEGORIES);
  const [driveScope, setDriveScope] = useState<MiCloudDriveScope>('all');
  const [selectedDriveFolderIds, setSelectedDriveFolderIds] = useState<string[]>([]);
  const [includeDriveRootFiles, setIncludeDriveRootFiles] = useState(true);
  const [driveSyncMode, setDriveSyncMode] = useState<MiCloudDriveSyncMode>('smart');
  const [includeTodo, setIncludeTodo] = useState(true);
  const [noteArchiveHistory, setNoteArchiveHistory] = useState(true);
  const [includePrivateNotes, setIncludePrivateNotes] = useState(false);
  const [privateNotesConfirmed, setPrivateNotesConfirmed] = useState(false);
  const [contactSnapshotRetention, setContactSnapshotRetention] = useState('0');
  const [smsIncludeLocked, setSmsIncludeLocked] = useState(true);
  const [smsExportMarkdown, setSmsExportMarkdown] = useState(true);
  const [smsExportCsv, setSmsExportCsv] = useState(true);
  const [smsLookupContacts, setSmsLookupContacts] = useState(true);
  const [calllogExportCsv, setCalllogExportCsv] = useState(true);
  const [calllogLookupContacts, setCalllogLookupContacts] = useState(true);
  const [dirPreset, setDirPreset] = useState<MiCloudDirPreset>('album_flat');
  const [mediaFilter, setMediaFilter] = useState<MiCloudMediaFilter>('all');
  const [xmpSidecar, setXmpSidecar] = useState(false);
  const [metadataSidecar, setMetadataSidecar] = useState(false);
  const [audioTagBackfillMp3, setAudioTagBackfillMp3] = useState(false);
  const [schedule, setSchedule] = useState<MiCloudSchedule>('manual');
  const [dailyTime, setDailyTime] = useState('03:00');
  const [speedLimitKBps, setSpeedLimitKBps] = useState('0');
  const [exifBackfillJpeg, setExifBackfillJpeg] = useState(false);
  const [realtimeEnabled, setRealtimeEnabled] = useState(false);
  const [enabled, setEnabled] = useState(true);

  // Private Album (1000) state
  const [includePrivate, setIncludePrivate] = useState(false);
  const [privateConfirmed, setPrivateConfirmed] = useState(false);
  const [privateConfirmOpen, setPrivateConfirmOpen] = useState(false);
  const [privateParentPath, setPrivateParentPath] = useState('');
  const [privateFolderName, setPrivateFolderName] = useState('私密相册');
  const [privateHideDot, setPrivateHideDot] = useState(true);

  // Albums & recorder summary loading
  const [albums, setAlbums] = useState<MiCloudAlbumItem[]>([]);
  const [privateAlbumInfo, setPrivateAlbumInfo] = useState<MiCloudPrivateAlbumSummary | null>(null);
  const [albumsLoading, setAlbumsLoading] = useState(false);
  const [albumsError, setAlbumsError] = useState('');
  const [hideEmpty, setHideEmpty] = useState(true);
  const [albumSearch, setAlbumSearch] = useState('');
  const [recorderCategories, setRecorderCategories] = useState<MiCloudRecorderCategoryItem[]>(FALLBACK_RECORDER_CATEGORY_ITEMS);
  const [recorderTotalCount, setRecorderTotalCount] = useState<number | null>(null);
  const [recorderLoading, setRecorderLoading] = useState(false);
  const [recorderError, setRecorderError] = useState('');
  const [driveFolders, setDriveFolders] = useState<MiCloudDriveFolderItem[]>([]);
  const [driveRootFileCount, setDriveRootFileCount] = useState<number | null>(null);
  const [driveFoldersLoading, setDriveFoldersLoading] = useState(false);
  const [driveFoldersError, setDriveFoldersError] = useState('');
  const [driveFolderSearch, setDriveFolderSearch] = useState('');
  const [noteSummary, setNoteSummary] = useState<MiCloudNoteSummaryResp | null>(null);
  const [noteSummaryLoading, setNoteSummaryLoading] = useState(false);
  const [noteSummaryError, setNoteSummaryError] = useState('');

  // Nested folder browser state
  const [browseTarget, setBrowseTarget] = useState<'main' | 'private' | null>(null);
  const [browseDirs, setBrowseDirs] = useState<string[]>([]);
  const [browseLoading, setBrowseLoading] = useState(false);
  const [browseError, setBrowseError] = useState<string | null>(null);

  const [saving, setSaving] = useState(false);
  const [rebuildDraft, setRebuildDraft] = useState<Readonly<Record<string, unknown>> | null>(null);
  const [error, setError] = useState('');
  const [errorSeq, setErrorSeq] = useState(0);
  const [errorDirTarget, setErrorDirTarget] = useState<'main' | 'private' | null>(null);
  const [errorField, setErrorField] = useState<TaskErrorField | null>(null);

  const formStackRef = useRef<HTMLDivElement>(null);
  const saveErrorBox = useRef<HTMLDivElement>(null);
  const saveHadFocus = useRef(false);
  useLayoutEffect(() => {
    if (error && !saving && saveHadFocus.current) {
      saveHadFocus.current = false;
      if (errorDirTarget !== null || !focusFirstInvalidField(formStackRef.current)) {
        focusIfLost(saveErrorBox.current);
      }
    }
  }, [error, errorDirTarget, errorSeq, saving]);

  const clearSaveError = useCallback(() => {
    setError('');
    setErrorDirTarget(null);
    setErrorField(null);
  }, []);

  const showValidationError = useCallback((msg: string, field: TaskErrorField | null = null) => {
    setError(msg);
    setErrorDirTarget(null);
    setErrorField(field);
    setErrorSeq((s) => s + 1);
  }, []);

  const reportSaveError = useCallback(
    (e: unknown) => {
      const msg = e instanceof Error ? e.message : '保存任务失败，请检查配置';
      const isNotEmpty = e instanceof MiCloudApiError && e.code === 'TASK_DIR_NOT_EMPTY';
      const privActive = taskType === 'note' ? includePrivateNotes : taskType === 'gallery' && includePrivate;
      const isPrivateNotEmpty =
        isNotEmpty &&
        privActive &&
        isPrivateDirectoryNotEmptyMessage(msg);
      setError(msg);
      setErrorDirTarget(isNotEmpty ? (isPrivateNotEmpty ? 'private' : 'main') : null);
      // Match explicit backend field codes; generic/network errors remain a global alert.
      const code = e instanceof MiCloudApiError ? e.code ?? '' : '';
      setErrorField(isNotEmpty ? (isPrivateNotEmpty ? 'private' : 'main')
        : code === 'TASK_DIR_CONFLICT' && !privActive ? 'main' : SAVE_ERROR_FIELDS[code] ?? null);
      setErrorSeq((s) => s + 1);
    },
    [taskType, includePrivateNotes, includePrivate],
  );

  const accountsRef = useRef(accounts);
  accountsRef.current = accounts;
  const wasOpenRef = useRef(false);
  const initializedTaskIdRef = useRef<string | null>(null);
  const albumsReqSeqRef = useRef(0);
  const recorderReqSeqRef = useRef(0);
  const driveReqSeqRef = useRef(0);
  const noteReqSeqRef = useRef(0);
  const nameTouchedRef = useRef(false);
  const dirTouchedRef = useRef(false);
  const privateParentTouchedRef = useRef(false);
  const privateFolderTouchedRef = useRef(false);

  const editingHasLiveAccount = Boolean(
    editingTask && accounts.some((a) => a.accountId === editingTask.accountId),
  );

  useEffect(() => {
    if (!isOpen) {
      wasOpenRef.current = false;
      initializedTaskIdRef.current = null;
      albumsReqSeqRef.current += 1;
      recorderReqSeqRef.current += 1;
      driveReqSeqRef.current += 1;
      noteReqSeqRef.current += 1;
      setBrowseTarget(null);
      setRebuildDraft(null);
      setPrivateConfirmOpen(false);
      clearSaveError();
      return;
    }
    const nextTaskId = editingTask?.id ?? null;
    if (wasOpenRef.current && initializedTaskIdRef.current === nextTaskId) {
      return;
    }
    wasOpenRef.current = true;
    initializedTaskIdRef.current = nextTaskId;

    clearSaveError();
    setAlbumsError('');
    setRecorderError('');
    setRecorderCategories(FALLBACK_RECORDER_CATEGORY_ITEMS);
    setRecorderTotalCount(null);
    setDriveFolders([]);
    setDriveRootFileCount(null);
    setDriveFoldersError('');
    setDriveFolderSearch('');
    setNoteSummary(null);
    setNoteSummaryError('');
    setAlbumSearch('');
    nameTouchedRef.current = false;
    dirTouchedRef.current = false;
    privateParentTouchedRef.current = false;
    privateFolderTouchedRef.current = false;
    if (editingTask) {
      privateParentTouchedRef.current = Boolean(
        editingTask.privateParentPath && editingTask.privateParentPath !== editingTask.targetDir,
      );
      const live = accountsRef.current.some((a) => a.accountId === editingTask.accountId);
      const tType: MiCloudTaskType = editingTask.taskType || 'gallery';
      setTaskType(tType);
      setName(editingTask.name);
      setAccountId(live ? editingTask.accountId : accountsRef.current[0]?.accountId || '');
      setTargetDir(editingTask.targetDir);
      setSelectedAlbums(editingTask.selectedAlbumIds.filter((id) => id !== '1000'));
      setSelectedShared(editingTask.selectedSharedAlbumIds);
      setSelectedCategories(
        editingTask.selectedCategories && editingTask.selectedCategories.length > 0
          ? editingTask.selectedCategories
          : DEFAULT_RECORDER_CATEGORIES,
      );
      setDriveScope(editingTask.driveScope === 'selected' ? 'selected' : 'all');
      setSelectedDriveFolderIds(editingTask.selectedDriveFolderIds || []);
      setIncludeDriveRootFiles(editingTask.includeDriveRootFiles ?? true);
      setDriveSyncMode(editingTask.driveSyncMode || 'smart');
      setIncludeTodo(editingTask.includeTodo ?? true);
      setNoteArchiveHistory(editingTask.noteArchiveHistory ?? true);
      setIncludePrivateNotes(Boolean(editingTask.includePrivateNotes));
      setPrivateNotesConfirmed(Boolean(editingTask.includePrivateNotes));
      setContactSnapshotRetention(String(editingTask.contactSnapshotRetention ?? 0));
      setSmsIncludeLocked(editingTask.smsIncludeLocked ?? true);
      setSmsExportMarkdown(editingTask.smsExportMarkdown ?? true);
      setSmsExportCsv(editingTask.smsExportCsv ?? true);
      setSmsLookupContacts(editingTask.smsLookupContacts ?? true);
      setCalllogExportCsv(editingTask.calllogExportCsv ?? true);
      setCalllogLookupContacts(editingTask.calllogLookupContacts ?? true);
      setDirPreset(editingTask.dirPreset || (tType === 'recorder' ? 'category_ym' : 'album_flat'));
      setMediaFilter(editingTask.mediaFilter || 'all');
      setXmpSidecar(Boolean(editingTask.xmpSidecar));
      setMetadataSidecar(Boolean(editingTask.metadataSidecar));
      setAudioTagBackfillMp3(Boolean(editingTask.audioTagBackfillMp3));
      setSchedule(editingTask.schedule);
      setDailyTime(editingTask.dailyTime || '03:00');
      setSpeedLimitKBps(String(editingTask.speedLimitKBps || 0));
      setExifBackfillJpeg(Boolean(editingTask.exifBackfillJpeg));
      setRealtimeEnabled(Boolean(editingTask.realtimeEnabled));
      setEnabled(Boolean(editingTask.enabled));
      setIncludePrivate(Boolean(editingTask.includePrivateAlbum));
      setPrivateConfirmed(Boolean(editingTask.includePrivateAlbum));
      setPrivateParentPath(editingTask.privateParentPath || editingTask.targetDir);
      setPrivateFolderName(
        editingTask.privateFolderName || (tType === 'note' ? '私密笔记' : '私密相册'),
      );
      setPrivateHideDot(Boolean(editingTask.privateHideDot));
    } else {
      const firstAcct = accountsRef.current[0]?.accountId || '';
      const defaultDir = `${defaultDataRoot.replace(/\/+$/, '')}/小米云相册`;
      setTaskType('gallery');
      setName('小米云相册备份');
      setAccountId(firstAcct);
      setTargetDir(defaultDir);
      setSelectedAlbums([]);
      setSelectedShared([]);
      setSelectedCategories(DEFAULT_RECORDER_CATEGORIES);
      setDriveScope('all');
      setSelectedDriveFolderIds([]);
      setIncludeDriveRootFiles(true);
      setDriveSyncMode('smart');
      setIncludeTodo(true);
      setNoteArchiveHistory(true);
      setIncludePrivateNotes(false);
      setPrivateNotesConfirmed(false);
      setContactSnapshotRetention('0');
      setSmsIncludeLocked(true);
      setSmsExportMarkdown(true);
      setSmsExportCsv(true);
      setSmsLookupContacts(true);
      setCalllogExportCsv(true);
      setCalllogLookupContacts(true);
      setDirPreset('album_flat');
      setMediaFilter('all');
      setXmpSidecar(false);
      setMetadataSidecar(false);
      setAudioTagBackfillMp3(false);
      setSchedule('daily');
      setDailyTime('03:00');
      setSpeedLimitKBps('0');
      setExifBackfillJpeg(false);
      setRealtimeEnabled(false);
      setEnabled(true);
      setIncludePrivate(false);
      setPrivateConfirmed(false);
      setPrivateParentPath(defaultDir);
      setPrivateFolderName('私密相册');
      setPrivateHideDot(true);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing form reset effect deps; defer semantic review to dedicated follow-up.
  }, [isOpen, editingTask, defaultDataRoot]);

  useEffect(() => {
    if (isOpen && (!editingTask || !editingHasLiveAccount) && !accountId && accounts.length > 0) {
      setAccountId(accounts[0].accountId);
    }
  }, [isOpen, editingTask, editingHasLiveAccount, accountId, accounts]);

  const loadAlbums = useCallback(async (aid: string, refresh: boolean) => {
    const seq = ++albumsReqSeqRef.current;
    if (!aid) {
      setAlbums([]);
      setPrivateAlbumInfo(null);
      setAlbumsLoading(false);
      return;
    }
    setAlbumsLoading(true);
    setAlbumsError('');
    try {
      const resp = await mcbGet<AlbumsResp>(
        `accounts/albums?accountId=${encodeURIComponent(aid)}&refresh=${refresh ? '1' : '0'}`,
      );
      if (albumsReqSeqRef.current !== seq) return;
      setAlbums((resp.albums || []).filter((a) => a.albumId !== '1000'));
      setPrivateAlbumInfo(resp.privateAlbum || null);
    } catch (e) {
      if (albumsReqSeqRef.current !== seq) return;
      setAlbumsError(e instanceof Error ? e.message : '读取云相册列表失败');
    } finally {
      if (albumsReqSeqRef.current === seq) {
        setAlbumsLoading(false);
      }
    }
  }, []);

  const loadRecorderSummary = useCallback(async (aid: string, refresh: boolean) => {
    const seq = ++recorderReqSeqRef.current;
    if (!aid) {
      setRecorderCategories(FALLBACK_RECORDER_CATEGORY_ITEMS);
      setRecorderTotalCount(null);
      setRecorderLoading(false);
      return;
    }
    if (!refresh) {
      setRecorderCategories(FALLBACK_RECORDER_CATEGORY_ITEMS);
      setRecorderTotalCount(null);
    }
    setRecorderLoading(true);
    setRecorderError('');
    try {
      const resp = await mcbGet<MiCloudRecorderSummaryResp>(
        `accounts/recorder-summary?accountId=${encodeURIComponent(aid)}&refresh=${refresh ? '1' : '0'}`,
      );
      if (recorderReqSeqRef.current !== seq) return;
      setRecorderCategories(
        resp.categories && resp.categories.length > 0 ? resp.categories : FALLBACK_RECORDER_CATEGORY_ITEMS,
      );
      setRecorderTotalCount(typeof resp.totalCount === 'number' ? resp.totalCount : null);
    } catch (e) {
      if (recorderReqSeqRef.current !== seq) return;
      setRecorderCategories(FALLBACK_RECORDER_CATEGORY_ITEMS);
      setRecorderTotalCount(null);
      setRecorderError(e instanceof Error ? e.message : '读取云录音分类统计失败');
    } finally {
      if (recorderReqSeqRef.current === seq) {
        setRecorderLoading(false);
      }
    }
  }, []);

  const loadDriveFolders = useCallback(async (aid: string, refresh: boolean) => {
    const seq = ++driveReqSeqRef.current;
    if (!aid) {
      setDriveFolders([]);
      setDriveRootFileCount(null);
      setDriveFoldersLoading(false);
      return;
    }
    if (!refresh) {
      setDriveFolders([]);
      setDriveRootFileCount(null);
    }
    setDriveFoldersLoading(true);
    setDriveFoldersError('');
    try {
      const resp = await mcbGet<MiCloudDriveFoldersResp>(
        `accounts/drive-folders?accountId=${encodeURIComponent(aid)}&refresh=${refresh ? '1' : '0'}`,
      );
      if (driveReqSeqRef.current !== seq) return;
      setDriveFolders(resp.folders || []);
      setDriveRootFileCount(typeof resp.rootFileCount === 'number' ? resp.rootFileCount : null);
    } catch (e) {
      if (driveReqSeqRef.current !== seq) return;
      setDriveFolders([]);
      setDriveRootFileCount(null);
      setDriveFoldersError(e instanceof Error ? e.message : '读取云盘顶层文件夹失败');
    } finally {
      if (driveReqSeqRef.current === seq) {
        setDriveFoldersLoading(false);
      }
    }
  }, []);

  const loadNoteSummary = useCallback(async (aid: string, refresh: boolean) => {
    const seq = ++noteReqSeqRef.current;
    if (!aid) {
      setNoteSummary(null);
      setNoteSummaryLoading(false);
      return;
    }
    if (!refresh) setNoteSummary(null);
    setNoteSummaryLoading(true);
    setNoteSummaryError('');
    try {
      const resp = await mcbGet<MiCloudNoteSummaryResp>(
        `accounts/note-summary?accountId=${encodeURIComponent(aid)}&refresh=${refresh ? '1' : '0'}`,
      );
      if (noteReqSeqRef.current !== seq) return;
      setNoteSummary(resp);
    } catch (e) {
      if (noteReqSeqRef.current !== seq) return;
      setNoteSummary(null);
      setNoteSummaryError(e instanceof Error ? e.message : '读取云笔记统计失败');
    } finally {
      if (noteReqSeqRef.current === seq) {
        setNoteSummaryLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    if (!isOpen || !accountId) return;
    if (taskType === 'recorder') {
      void loadRecorderSummary(accountId, false);
    } else if (taskType === 'drive') {
      void loadDriveFolders(accountId, false);
    } else if (taskType === 'note') {
      void loadNoteSummary(accountId, false);
    } else if (taskType === 'gallery') {
      void loadAlbums(accountId, false);
    }
  }, [isOpen, accountId, taskType, loadAlbums, loadRecorderSummary, loadDriveFolders, loadNoteSummary]);

  const handleBrowseDir = useCallback(async (dirPath: string) => {
    setBrowseLoading(true);
    setBrowseError(null);
    try {
      const resp = await mcbGet<StorageDirsResp>(`storage/dirs?parent=${encodeURIComponent(dirPath)}`);
      setBrowseDirs(resp.directories || []);
    } catch (e) {
      setBrowseError(e instanceof Error ? e.message : '读取目录失败');
    } finally {
      setBrowseLoading(false);
    }
  }, []);

  const handleCreateSubfolder = useCallback(async (parentPath: string, folder: string) => {
    try {
      const resp = await mcbPost<{ path: string; directories: string[] }>('storage/mkdir', {
        parent: parentPath,
        name: folder,
      });
      setBrowseDirs(resp.directories || []);
      return { ok: true, path: resp.path, directories: resp.directories };
    } catch (e) {
      return { ok: false, error: e instanceof Error ? e.message : '创建目录失败' };
    }
  }, []);

  const visibleAlbums = useMemo(() => {
    const kw = albumSearch.trim().toLowerCase();
    return albums.filter((a) => {
      if (hideEmpty && a.count === 0) return false;
      if (kw && !a.name.toLowerCase().includes(kw)) return false;
      return true;
    });
  }, [albums, hideEmpty, albumSearch]);

  const toggleAlbum = (album: MiCloudAlbumItem, checked: boolean) => {
    if (album.isShared) {
      setSelectedShared((prev) =>
        checked ? Array.from(new Set([...prev, album.albumId])) : prev.filter((id) => id !== album.albumId),
      );
    } else {
      setSelectedAlbums((prev) =>
        checked ? Array.from(new Set([...prev, album.albumId])) : prev.filter((id) => id !== album.albumId),
      );
    }
  };

  const isRecorder = taskType === 'recorder';
  const isDrive = taskType === 'drive';
  const isNote = taskType === 'note';
  const isContact = taskType === 'contact';
  const isSms = taskType === 'sms';
  const isCalllog = taskType === 'calllog';
  const isStructured = isNote || isContact || isSms || isCalllog;
  const anyPrivateEnabled = isNote ? includePrivateNotes : (!isRecorder && !isDrive && !isStructured && includePrivate);

  const privateValidation = useMemo(() => {
    if (!anyPrivateEnabled) return { message: '', rootConflict: false };
    if (!privateFolderName) return { message: isNote ? '请输入私密笔记子文件夹名称' : '请输入私密相册子文件夹名称', rootConflict: false };
    if (privateFolderName.includes('.')) {
      return { message: '子文件夹名称禁止包含点号（.）；如需隐藏目录，请勾选「存为隐藏目录」由系统自动添加前缀', rootConflict: false };
    }
    const stage1 = validateCreateSubfolderInput(
      privateParentPath || targetDir || defaultDataRoot,
      privateFolderName,
    );
    if (!stage1.valid && stage1.error) {
      return { message: stage1.error, rootConflict: false };
    }
    const eff = privateHideDot ? `.${privateFolderName}` : privateFolderName;
    if (
      Array.from(eff).length > MAX_SUBFOLDER_NAME_CHARS ||
      new TextEncoder().encode(eff).length > MAX_SUBFOLDER_NAME_UTF8_BYTES
    ) {
      return { message: '生效目录名称过长（最多 120 个字符且 UTF-8 不超过 255 字节）', rootConflict: false };
    }
    const effLow = eff.toLowerCase();
    if (effLow.startsWith('.xmhub-') || effLow.startsWith('.xiaomi-')) {
      return { message: '禁止使用受保护的插件内部隐藏目录前缀', rootConflict: false };
    }
    const parent = (privateParentPath || targetDir || defaultDataRoot).replace(/\/+$/, '');
    const intraErr = computeIntraTaskPrivateConflict(taskType, targetDir, `${parent}/${eff}`);
    return { message: intraErr || '', rootConflict: Boolean(intraErr) };
  }, [anyPrivateEnabled, isNote, taskType, privateFolderName, privateHideDot, privateParentPath, targetDir, defaultDataRoot]);
  const privateFolderValidationError = privateValidation.message;

  const effectivePrivatePreview = useMemo(() => {
    const parent = (privateParentPath || targetDir || defaultDataRoot).replace(/\/+$/, '');
    if (!privateFolderName.trim()) return '';
    const eff = privateHideDot ? `.${privateFolderName}` : privateFolderName;
    return `${parent}/${eff}`;
  }, [privateParentPath, targetDir, defaultDataRoot, privateFolderName, privateHideDot]);

  const albumNameMap = useMemo(() => {
    const map: Record<string, string> = {};
    for (const alb of albums) {
      map[alb.albumId] = alb.name;
    }
    if (privateAlbumInfo?.albumId && privateAlbumInfo.name) {
      map[privateAlbumInfo.albumId] = privateAlbumInfo.name;
    }
    return map;
  }, [albums, privateAlbumInfo]);

  const visibleDriveFolders = useMemo(() => {
    const kw = driveFolderSearch.trim().toLowerCase();
    return driveFolders.filter((f) => !kw || f.name.toLowerCase().includes(kw));
  }, [driveFolders, driveFolderSearch]);

  const driveFolderNameMap = useMemo(() => {
    const map: Record<string, string> = {};
    for (const f of driveFolders) {
      map[f.folderId] = f.name;
    }
    return map;
  }, [driveFolders]);

  const handleTaskTypeChange = (nextType: MiCloudTaskType) => {
    if (editingTask || nextType === taskType) return;
    clearSaveError();
    setTaskType(nextType);
    setRealtimeEnabled(false);
    setIncludePrivate(false);
    setPrivateConfirmed(false);
    setIncludePrivateNotes(false);
    setPrivateNotesConfirmed(false);
    const baseRoot = defaultDataRoot.replace(/\/+$/, '');
    const meta = DEFAULT_TASK_META[nextType];
    if (!nameTouchedRef.current) {
      setName(meta.name);
    }
    if (!dirTouchedRef.current) {
      const nextDir = `${baseRoot}/${meta.dirName}`;
      setTargetDir(nextDir);
      if (!privateParentTouchedRef.current) {
        setPrivateParentPath(nextDir);
      }
    } else if (!privateParentTouchedRef.current) {
      setPrivateParentPath(targetDir);
    }
    if (!privateFolderTouchedRef.current) {
      if (nextType === 'note') {
        setPrivateFolderName('私密笔记');
      } else if (nextType === 'gallery') {
        setPrivateFolderName('私密相册');
      }
    }
    setDirPreset(nextType === 'recorder' ? 'category_ym' : 'album_flat');
  };

  const toggleRecorderCategory = (cat: MiCloudRecorderCategory, checked: boolean) => {
    setSelectedCategories((prev) => {
      if (checked) {
        return DEFAULT_RECORDER_CATEGORIES.filter((c) => c === cat || prev.includes(c));
      }
      return prev.filter((c) => c !== cat);
    });
  };

  const overlaps = useMemo(
    () =>
      computeTaskOverlaps(
        {
          id: editingTask?.id,
          taskType,
          accountId,
          targetDir,
          dirPreset,
          mediaFilter,
          selectedAlbumIds: selectedAlbums,
          selectedSharedAlbumIds: selectedShared,
          selectedCategories,
          driveScope,
          selectedDriveFolderIds,
          includeDriveRootFiles,
          includePrivateAlbum: isNote ? includePrivateNotes : includePrivate,
          privateEffectivePath: anyPrivateEnabled ? effectivePrivatePreview : '',
        },
        existingTasks ?? [],
        albumNameMap,
        driveFolderNameMap,
      ),
    [
      editingTask?.id,
      taskType,
      accountId,
      targetDir,
      dirPreset,
      mediaFilter,
      selectedAlbums,
      selectedShared,
      selectedCategories,
      driveScope,
      selectedDriveFolderIds,
      includeDriveRootFiles,
      isNote,
      includePrivateNotes,
      includePrivate,
      anyPrivateEnabled,
      effectivePrivatePreview,
      existingTasks,
      albumNameMap,
      driveFolderNameMap,
    ],
  );
  const diffDestOverlaps = overlaps.filter((o) => o.diffDestLabels.length > 0);
  const directoryConflicts = useMemo(
    () =>
      computeDirectoryConflicts(
        {
          id: editingTask?.id,
          taskType,
          accountId,
          targetDir,
          dirPreset,
          mediaFilter,
          selectedAlbumIds: selectedAlbums,
          selectedSharedAlbumIds: selectedShared,
          selectedCategories,
          driveScope,
          selectedDriveFolderIds,
          includeDriveRootFiles,
          includePrivateAlbum: isNote ? includePrivateNotes : includePrivate,
          privateEffectivePath: anyPrivateEnabled ? effectivePrivatePreview : '',
        },
        existingTasks ?? [],
      ),
    [
      editingTask?.id,
      taskType,
      accountId,
      targetDir,
      dirPreset,
      mediaFilter,
      selectedAlbums,
      selectedShared,
      selectedCategories,
      driveScope,
      selectedDriveFolderIds,
      includeDriveRootFiles,
      isNote,
      includePrivateNotes,
      includePrivate,
      anyPrivateEnabled,
      effectivePrivatePreview,
      existingTasks,
    ],
  );

  const blockingDirectoryConflicts = useMemo(
    () => directoryConflicts.filter((c) => c.blocking),
    [directoryConflicts],
  );
  const warningDirectoryConflicts = useMemo(
    () => directoryConflicts.filter((c) => !c.blocking),
    [directoryConflicts],
  );

  const conflictsAt = (path: string) => blockingDirectoryConflicts.some(({ task }) =>
    pathsOverlap(path, task.targetDir) ||
    Boolean((task.includePrivateAlbum || task.includePrivateNotes) && pathsOverlap(path, task.privateEffectivePath || '')),
  );
  const mainConflict = conflictsAt(targetDir);
  const privateConflict = anyPrivateEnabled && conflictsAt(effectivePrivatePreview);
  function fieldErrors(field: TaskErrorField, ...localIds: Array<string | false>) {
    const ids = localIds.filter((id): id is string => Boolean(id));
    if (error && errorField === field) ids.push(saveErrorId);
    return {
      'aria-invalid': ids.length ? true : undefined,
      'aria-describedby': ids.length ? ids.join(' ') : undefined,
    } as const;
  }
  const mainErrorProps = fieldErrors('main', mainConflict && conflictErrorId, privateValidation.rootConflict && privateErrorId);
  const privateParentErrorProps = fieldErrors('private', privateConflict && conflictErrorId, privateValidation.rootConflict && privateErrorId);
  const privateFolderErrorProps = fieldErrors('private', privateConflict && conflictErrorId, Boolean(privateFolderValidationError) && privateErrorId);
  const numberFieldDescriptions = (field: 'retention' | 'speed') => [
    fieldId(field) + '-unit', fieldErrors(field)['aria-describedby'],
  ].filter(Boolean).join(' ');
  const clearFieldSaveError = (field: TaskErrorField) => {
    if (errorField === field) clearSaveError();
  };

  const submitPayload = async (payload: Record<string, unknown>) => {
    setSaving(true);
    try {
      const resp = await mcbPost<{ cursorReset?: boolean }>('tasks/save', payload);
      onSaved(Boolean(resp.cursorReset));
    } catch (e) {
      reportSaveError(e);
    } finally {
      setSaving(false);
    }
  };

  const canOfferRebuild = inPlaceRebuildAvailable && !editingTask;
  const handleSave = async (rebuild = false) => {
    if (!rebuild) clearSaveError();
    if (rebuild && !canOfferRebuild) {
      showValidationError('当前任务不支持原位重建，请选择空目录');
      return;
    }
    if (!name.trim()) {
      showValidationError('请填写任务名称', 'name');
      return;
    }
    if (!accountId) {
      showValidationError('请选择所属小米账号', 'account');
      return;
    }
    if (!targetDir.trim()) {
      showValidationError('请填写或选择 NAS 备份目标目录', 'main');
      return;
    }
    const retention = parseTaskLimit(contactSnapshotRetention, 365);
    if (isContact && retention === null) {
      showValidationError('历史快照保留数量须为 0 至 365 的整数（0 为无限保留）', 'retention');
      return;
    }
    const speed = parseTaskLimit(speedLimitKBps, 1048576);
    if (!isContact && !isSms && !isCalllog && speed === null) {
      showValidationError('下载限速须为 0 至 1048576 的整数（KB/s，0 为不限速）', 'speed');
      return;
    }
    const submit = async (payload: Record<string, unknown>) => {
      if (rebuild) {
        // Freeze the confirmed draft; the separate rebuild endpoint owns non-empty directories.
        setRebuildDraft(JSON.parse(JSON.stringify(payload)) as Record<string, unknown>);
      } else {
        await submitPayload(payload);
      }
    };
    if (blockingDirectoryConflicts.length > 0) {
      showValidationError('所有备份任务均须使用互不重叠的独立目录，请先调整目标目录后再保存', 'main');
      return;
    }
    if (isRecorder) {
      if (selectedCategories.length === 0) {
        showValidationError('请至少选择一个录音分类');
        return;
      }
      await submit({
        id: editingTask?.id || undefined,
        name: name.trim(),
        accountId,
        taskType: 'recorder',
        targetDir: targetDir.trim(),
        selectedCategories,
        dirPreset,
        metadataSidecar,
        audioTagBackfillMp3,
        schedule,
        dailyTime,
        speedLimitKBps: speed,
        enabled,
      });
      return;
    }
    if (isDrive) {
      if (driveScope === 'selected' && selectedDriveFolderIds.length === 0 && !includeDriveRootFiles) {
        showValidationError('选择「指定顶层文件夹」时，请至少勾选一个文件夹或包含根目录散落文件');
        return;
      }
      await submit({
        id: editingTask?.id || undefined,
        name: name.trim(),
        accountId,
        taskType: 'drive',
        targetDir: targetDir.trim(),
        driveScope,
        selectedDriveFolderIds: driveScope === 'selected' ? selectedDriveFolderIds : [],
        includeDriveRootFiles: driveScope === 'all' ? true : includeDriveRootFiles,
        driveSyncMode,
        schedule,
        dailyTime,
        speedLimitKBps: speed,
        realtimeEnabled,
        enabled,
      });
      return;
    }
    if (isNote) {
      if (includePrivateNotes && privateFolderValidationError) {
        showValidationError(privateFolderValidationError);
        return;
      }
      await submit({
        id: editingTask?.id || undefined,
        name: name.trim(),
        accountId,
        taskType: 'note',
        targetDir: targetDir.trim(),
        includeTodo,
        noteArchiveHistory,
        includePrivateNotes,
        privateNotesConfirmed,
        privateParentPath: (privateParentPath || targetDir).trim(),
        privateFolderName,
        privateHideDot,
        schedule,
        dailyTime,
        speedLimitKBps: speed,
        realtimeEnabled,
        enabled,
      });
      return;
    }
    if (isContact) {
      await submit({
        id: editingTask?.id || undefined,
        name: name.trim(),
        accountId,
        taskType: 'contact',
        targetDir: targetDir.trim(),
        contactSnapshotRetention: retention,
        schedule,
        dailyTime,
        realtimeEnabled,
        enabled,
      });
      return;
    }
    if (isSms) {
      await submit({
        id: editingTask?.id || undefined,
        name: name.trim(),
        accountId,
        taskType: 'sms',
        targetDir: targetDir.trim(),
        smsIncludeLocked,
        smsExportMarkdown,
        smsExportCsv,
        smsLookupContacts,
        schedule,
        dailyTime,
        realtimeEnabled,
        enabled,
      });
      return;
    }
    if (isCalllog) {
      await submit({
        id: editingTask?.id || undefined,
        name: name.trim(),
        accountId,
        taskType: 'calllog',
        targetDir: targetDir.trim(),
        calllogExportCsv,
        calllogLookupContacts,
        schedule,
        dailyTime,
        enabled,
      });
      return;
    }
    if (includePrivate && privateFolderValidationError) {
      showValidationError(privateFolderValidationError);
      return;
    }
    await submit({
      id: editingTask?.id || undefined,
      name: name.trim(),
      accountId,
      taskType: 'gallery',
      targetDir: targetDir.trim(),
      selectedAlbumIds: selectedAlbums,
      selectedSharedAlbumIds: selectedShared,
      includePrivateAlbum: includePrivate,
      privateAlbumConfirmed: privateConfirmed,
      privateParentPath: (privateParentPath || targetDir).trim(),
      privateFolderName,
      privateHideDot,
      dirPreset,
      mediaFilter,
      xmpSidecar,
      schedule,
      dailyTime,
      speedLimitKBps: speed,
      exifBackfillJpeg,
      realtimeEnabled,
      enabled,
    });
  };

  const accountOptions = useMemo(
    () => accounts.map((a) => ({ value: a.accountId, label: `${a.nickname}（${a.maskedUserId}）` })),
    [accounts],
  );

  return (
    <>
      <HyperGlassModal
        isOpen={isOpen}
        modalId="mcb-task-modal"
        size="wide"
        coveredByNestedModal={Boolean(browseTarget || privateConfirmOpen || rebuildDraft)}
        title={
          editingTask
            ? `编辑${taskTypeLabel(taskType)}任务：${editingTask.name}`
            : `新建${taskTypeLabel(taskType)}备份任务`
        }
        subtitle="新建或更改目标目录时须为空目录或尚未创建的目录，且不可与其他任务重叠；保存配置不会自动创建或删除文件。"
        onClose={onClose}
        dialogTestId="mcb-task-dialog"
        footer={
          <div className="mcb-modal-footer-stack">
            {error ? (
              <div
                key={errorSeq}
                ref={saveErrorBox}
                tabIndex={-1}
                id={saveErrorId}
                role="alert"
                className="hg-modal-danger-box mcb-footer-alert is-attention-highlight"
                data-testid="mcb-task-save-error"
              >
                <ScrollableRegion as="p" label="错误详情" className="mcb-footer-alert-text">
                  {error}
                </ScrollableRegion>
                {errorDirTarget ? (
                  <div className="mcb-field-row">
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      onClick={() => setBrowseTarget(errorDirTarget)}
                      data-testid="mcb-task-error-browse-btn"
                    >
                      {errorDirTarget === 'private' ? '重新选择私密父目录' : '重新选择目录'}
                    </button>
                    {canOfferRebuild && (
                      <button type="button" className="hg-btn hg-btn-sm" disabled={saving || blockingDirectoryConflicts.length > 0}
                        onClick={() => void handleSave(true)} id="mcb-task-rebuild-btn" data-testid="mcb-task-rebuild-btn">
                        核对现有文件并重建
                      </button>
                    )}
                  </div>
                ) : null}
              </div>
            ) : null}
            <div className="mcb-modal-footer-actions">
              <button type="button" className="hg-btn" onClick={onClose} disabled={saving}>
                取消
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                onClick={event => {
                  saveHadFocus.current = event.currentTarget.matches(':focus');
                  void handleSave();
                }}
                disabled={saving}
                data-testid="mcb-task-save-btn"
              >
                {saving ? '保存中…' : '保存任务'}
              </button>
            </div>
          </div>
        }
      >
        <div ref={formStackRef} className="mcb-form-stack">

          {editingTask ? (
            <div className="mcb-field-row">
              <span className="mcb-field-label">任务类型：</span>
              <span
                className={`mcb-badge ${
                  isRecorder
                    ? 'mcb-badge-recorder'
                    : isDrive
                      ? 'mcb-badge-drive'
                      : isNote
                        ? 'mcb-badge-note'
                        : isContact
                          ? 'mcb-badge-contact'
                          : isSms
                            ? 'mcb-badge-sms'
                            : isCalllog
                              ? 'mcb-badge-calllog'
                              : 'mcb-badge-primary'
                }`}
              >
                {taskTypeLabel(taskType)}
              </span>
              <span className="mcb-field-hint">编辑已有任务时不支持切换类型。</span>
            </div>
          ) : (
            <div className="mcb-field" data-testid="mcb-task-type-selector">
              <span className="mcb-field-label">备份数据类型</span>
              <div className="mcb-type-cards" role="radiogroup" aria-label="选择备份数据类型" onKeyDown={navigateRadioCards}>
                {TASK_TYPE_CARD_OPTIONS.map((opt) => {
                  const active = taskType === opt.id;
                  return (
                    <button
                      key={opt.id}
                      type="button"
                      role="radio"
                      aria-checked={active}
                      tabIndex={active ? 0 : -1}
                      className={`mcb-type-card${active ? ' is-active' : ''}`}
                      onClick={() => handleTaskTypeChange(opt.id)}
                      data-testid={`mcb-task-type-${opt.id}`}
                    >
                      <span className="mcb-type-card-title">{opt.label}</span>
                      <span className="mcb-type-card-desc">{opt.desc}</span>
                    </button>
                  );
                })}
              </div>
            </div>
          )}

          <div className="mcb-field-row">
            <label className="mcb-field mcb-grow">
              <span className="mcb-field-label">任务名称</span>
              <input
                type="text"
                className="hg-input"
                value={name}
                {...fieldErrors('name')}
                onChange={(e) => {
                  clearFieldSaveError('name');
                  nameTouchedRef.current = true;
                  setName(e.target.value);
                }}
                placeholder={DEFAULT_TASK_META[taskType].placeholder}
                data-testid="mcb-task-name-input"
              />
            </label>
            <div className="mcb-field mcb-grow">
              <label className="mcb-field-label" htmlFor={fieldId('account')}>所属小米账号</label>
              <AdaptivePicker
                id={fieldId('account')}
                {...fieldErrors('account')}
                sheetTitle="选择小米账号"
                variant="wheel"
                options={accountOptions}
                value={accountId}
                onChange={(next) => {
                  clearFieldSaveError('account');
                  setAccountId(next);
                  setSelectedAlbums([]);
                  setSelectedShared([]);
                  setRecorderCategories(FALLBACK_RECORDER_CATEGORY_ITEMS);
                  setRecorderTotalCount(null);
                  setRecorderError('');
                  setDriveFolders([]);
                  setDriveRootFileCount(null);
                  setSelectedDriveFolderIds([]);
                  setDriveFoldersError('');
                  setNoteSummary(null);
                  setNoteSummaryError('');
                }}
                disabled={editingHasLiveAccount}
              />
              {editingTask && !editingHasLiveAccount ? (
                <span className="mcb-field-hint">
                  {isRecorder
                    ? '原所属小米账号已移除，请重新选择账号后保存。'
                    : isDrive
                      ? '原所属小米账号已移除，请重新选择账号并确认范围后保存。'
                      : isStructured
                        ? '原所属小米账号已移除，请重新选择账号后保存。'
                        : '原所属小米账号已移除，请重新选择账号并确认相册后保存。'}
                </span>
              ) : null}
            </div>
          </div>

          <div className="mcb-field">
            <label className="mcb-field-label" htmlFor={fieldId('target-dir')}>NAS 备份目标目录</label>
            <div className="mcb-field-row">
              <input
                type="text"
                className="hg-input mcb-grow"
                id={fieldId('target-dir')}
                {...mainErrorProps}
                value={targetDir}
                onChange={(e) => {
                  const nextVal = e.target.value;
                  dirTouchedRef.current = true;
                  clearSaveError();
                  setTargetDir(nextVal);
                  if (!privateParentTouchedRef.current) {
                    setPrivateParentPath(nextVal);
                  }
                }}
                placeholder={`${defaultDataRoot}/${DEFAULT_TASK_META[taskType].dirName}`}
                data-testid="mcb-task-dir-input"
              />
              <button
                type="button"
                className="hg-btn"
                id="mcb-browse-main"
                onClick={() => setBrowseTarget('main')}
              >
                浏览目录
              </button>
            </div>
            {blockingDirectoryConflicts.length > 0 ? (
              <div className="hg-modal-danger-box mcb-form-stack" role="alert" data-testid="mcb-task-dir-conflict-block">
                <p id={conflictErrorId} style={{ margin: 0 }}>
                  <strong>禁止保存（目录冲突）：</strong>
                  {blockingDirectoryConflicts.map((c) => `「${c.task.name}」（${c.detail}）`).join('；')}
                  。所有备份任务均须使用互不嵌套的独立目录；若只是想在同一目录下追加相册或调整同步范围，请直接编辑原任务，若需不同策略请另选空目录（不会自动移动或删除历史文件）。
                </p>
                {!editingTask &&
                blockingDirectoryConflicts.length === 1 &&
                onSwitchToEditTask &&
                blockingDirectoryConflicts[0].task.accountId === accountId &&
                (blockingDirectoryConflicts[0].task.taskType || 'gallery') === taskType ? (
                  <div>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      onClick={() => onSwitchToEditTask(blockingDirectoryConflicts[0].task)}
                      data-testid="mcb-switch-to-edit-overlap"
                    >
                      改为编辑原任务「{blockingDirectoryConflicts[0].task.name}」
                    </button>
                  </div>
                ) : null}
              </div>
            ) : null}
          </div>

          {isRecorder ? (
            <div className="mcb-album-box" data-testid="mcb-recorder-categories-box">
              <div className="mcb-field-row" style={{ justifyContent: 'space-between' }}>
                <span className="mcb-field-label">
                  选择要备份的录音分类
                  {recorderTotalCount !== null ? `（云端共 ${recorderTotalCount} 条）` : ''}
                </span>
                <div className="mcb-field-row">
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    onClick={() => void loadRecorderSummary(accountId, true)}
                    disabled={recorderLoading || !accountId}
                  >
                    {recorderLoading ? '刷新中…' : '刷新统计'}
                  </button>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    onClick={() => setSelectedCategories(DEFAULT_RECORDER_CATEGORIES)}
                  >
                    全选
                  </button>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    onClick={() => setSelectedCategories([])}
                  >
                    清空
                  </button>
                </div>
              </div>
              {recorderError ? <p className="mcb-field-error" role="alert">{recorderError}</p> : null}
              <div className="mcb-album-list">
                {recorderCategories.map((item) => (
                  <div key={item.category} className="mcb-album-item">
                    <HyperGlassCheckbox
                      checked={selectedCategories.includes(item.category)}
                      onChange={(checked) => toggleRecorderCategory(item.category, checked)}
                      label={item.label}
                      testId={`mcb-rec-cat-${item.category}`}
                    />
                    <span className="mcb-badge">{recorderLoading ? '…' : item.count}</span>
                  </div>
                ))}
              </div>
              <p className="mcb-field-hint">
                云端回收站内的录音无法直接只读下载，因此不会纳入备份；云端删除录音不会影响 NAS 已备份文件。
              </p>
            </div>
          ) : isDrive ? (
            <>
              <div className="mcb-album-box" data-testid="mcb-drive-scope-box">
                <div className="mcb-field-row" style={{ justifyContent: 'space-between' }}>
                  <span className="mcb-field-label">云盘备份范围</span>
                  <SegmentedControl
                    options={[
                      { id: 'all', label: '全盘备份' },
                      { id: 'selected', label: '指定顶层文件夹' },
                    ]}
                    value={driveScope}
                    onChange={(next) => setDriveScope(next as MiCloudDriveScope)}
                    ariaLabel="选择云盘备份范围"
                  />
                </div>
                {driveScope === 'all' ? (
                  <p className="mcb-field-hint">
                    按云盘原始目录树无损备份全部普通文件和文件夹（自动排除私密文件夹与回收站）。
                    {driveRootFileCount !== null ? `当前云盘根目录共有 ${driveFolders.length} 个文件夹、${driveRootFileCount} 个散落文件。` : ''}
                  </p>
                ) : (
                  <div className="mcb-form-stack" style={{ gap: 8 }}>
                    <div className="mcb-field-row" style={{ justifyContent: 'space-between' }}>
                      <input
                        type="text"
                        className="hg-input mcb-grow"
                        value={driveFolderSearch}
                        onChange={(e) => setDriveFolderSearch(e.target.value)}
                        aria-label="筛选顶层文件夹"
                        placeholder="筛选顶层文件夹…"
                      />
                      <div className="mcb-field-row">
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          onClick={() => void loadDriveFolders(accountId, true)}
                          disabled={driveFoldersLoading || !accountId}
                        >
                          {driveFoldersLoading ? '刷新中…' : '刷新目录'}
                        </button>
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          onClick={() => setSelectedDriveFolderIds(visibleDriveFolders.map((f) => f.folderId))}
                        >
                          全选可见
                        </button>
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          onClick={() => setSelectedDriveFolderIds([])}
                        >
                          清空
                        </button>
                      </div>
                    </div>
                    {driveFoldersError ? <p className="mcb-field-error" role="alert">{driveFoldersError}</p> : null}
                    <div className="mcb-album-list">
                      {visibleDriveFolders.length === 0 ? (
                        <p className="mcb-field-hint">
                          {driveFoldersLoading ? '正在读取云盘顶层文件夹…' : '当前云盘暂无匹配的顶层文件夹'}
                        </p>
                      ) : (
                        visibleDriveFolders.map((folder) => {
                          const checked = selectedDriveFolderIds.includes(folder.folderId);
                          return (
                            <div key={folder.folderId} className="mcb-album-item">
                              <HyperGlassCheckbox
                                checked={checked}
                                onChange={(v) =>
                                  setSelectedDriveFolderIds((prev) =>
                                    v
                                      ? Array.from(new Set([...prev, folder.folderId]))
                                      : prev.filter((id) => id !== folder.folderId),
                                  )
                                }
                                label={folder.name}
                                testId={`mcb-drive-folder-${folder.folderId}`}
                              />
                            </div>
                          );
                        })
                      )}
                    </div>
                    <HyperGlassCheckbox
                      checked={includeDriveRootFiles}
                      onChange={setIncludeDriveRootFiles}
                      label={`包含云盘根目录散落文件${driveRootFileCount !== null ? `（当前 ${driveRootFileCount} 个）` : ''}`}
                      testId="mcb-drive-root-files-checkbox"
                    />
                  </div>
                )}
              </div>

              <div className="mcb-field" data-testid="mcb-drive-mode-box">
                <span className="mcb-field-label">同步模式（三种模式均绝不因云端删除而删除 NAS 本地文件）</span>
                <div className="mcb-mode-cards" role="radiogroup" aria-label="选择云盘同步模式" onKeyDown={navigateRadioCards}>
                  {DRIVE_SYNC_MODE_OPTIONS.map((opt) => {
                    const active = driveSyncMode === opt.value;
                    return (
                      <button
                        key={opt.value}
                        type="button"
                        role="radio"
                        aria-checked={active}
                        tabIndex={active ? 0 : -1}
                        className={`mcb-mode-card${active ? ' is-active' : ''}`}
                        onClick={() => setDriveSyncMode(opt.value)}
                        data-testid={`mcb-drive-mode-${opt.value}`}
                      >
                        <span className="mcb-mode-card-head">
                          {driveSyncModeLabel(opt.value)}
                          {opt.recommended ? <span className="mcb-badge mcb-badge-drive">推荐</span> : null}
                        </span>
                        <span className="mcb-mode-card-desc">{driveSyncModeDesc(opt.value)}</span>
                      </button>
                    );
                  })}
                </div>
              </div>
            </>
          ) : isNote ? (
            <>
              <div className="mcb-album-box" data-testid="mcb-note-summary-box">
                <div className="mcb-field-row" style={{ justifyContent: 'space-between' }}>
                  <span className="mcb-field-label">
                    云笔记与待办归档
                    {noteSummary
                      ? `（普通 ${noteSummary.noteCount} 条 · 私密 ${noteSummary.privateNoteCount} 条 · 待办 ${noteSummary.todoCount} 条）`
                      : ''}
                  </span>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    onClick={() => void loadNoteSummary(accountId, true)}
                    disabled={noteSummaryLoading || !accountId}
                  >
                    {noteSummaryLoading ? '刷新中…' : '刷新统计'}
                  </button>
                </div>
                {noteSummaryError ? <p className="mcb-field-error" role="alert">{noteSummaryError}</p> : null}
                <p className="mcb-field-hint">
                  按云端文件夹输出可读 Markdown、原始附件（attachments/）与去密后的无损 JSON（完整保留思维导图结构与元数据）。
                </p>
                <div className="mcb-form-stack" style={{ gap: 8 }}>
                  <HyperGlassCheckbox
                    checked={includeTodo}
                    onChange={setIncludeTodo}
                    label="同时备份待办清单（Todo，输出 todos/todos.md 与 todos.json）"
                    testId="mcb-note-todo-checkbox"
                  />
                  <HyperGlassCheckbox
                    checked={noteArchiveHistory}
                    onChange={setNoteArchiveHistory}
                    label="笔记修改时将旧版本归档至 _history/（默认开启）"
                    testId="mcb-note-history-checkbox"
                  />
                </div>
              </div>

              <div className="mcb-private-card">
                <HyperGlassCheckbox
                  checked={includePrivateNotes}
                  onChange={(checked) => {
                    if (checked && !privateNotesConfirmed) {
                      setPrivateConfirmOpen(true);
                    } else if (!checked) {
                      clearSaveError();
                      setIncludePrivateNotes(false);
                      setPrivateNotesConfirmed(false);
                    } else {
                      setIncludePrivateNotes(true);
                    }
                  }}
                  label={
                    <span>
                      包含私密笔记（folderId: 2
                      {noteSummary ? `，约 ${noteSummary.privateNoteCount} 条` : ''}）
                    </span>
                  }
                  testId="mcb-private-note-checkbox"
                />
                {includePrivateNotes ? (
                  <div className="mcb-form-stack">
                    <div className="mcb-field">
                      <label className="mcb-field-label" htmlFor={fieldId('private-parent')}>私密笔记父目录</label>
                      <div className="mcb-field-row">
                        <input
                          type="text"
                          className="hg-input mcb-grow"
                          id={fieldId('private-parent')}
                          {...privateParentErrorProps}
                          value={privateParentPath}
                          onChange={(e) => {
                            privateParentTouchedRef.current = true;
                            clearSaveError();
                            setPrivateParentPath(e.target.value);
                          }}
                          data-testid="mcb-private-parent-input"
                        />
                        <button
                          type="button"
                          className="hg-btn"
                          id="mcb-browse-private"
                          onClick={() => setBrowseTarget('private')}
                        >
                          选择父目录
                        </button>
                      </div>
                    </div>
                    <div className="mcb-field">
                      <label className="mcb-field-label" htmlFor={fieldId('private-folder')}>
                        子文件夹名称（禁止输入点号 `.`）
                      </label>
                      <div className="mcb-field-row">
                        <input
                          id={fieldId('private-folder')}
                          {...privateFolderErrorProps}
                          type="text"
                          className="hg-input mcb-grow"
                          value={privateFolderName}
                          onChange={(e) => {
                            privateFolderTouchedRef.current = true;
                            clearSaveError();
                            setPrivateFolderName(e.target.value);
                          }}
                          placeholder="例如：私密笔记"
                          data-testid="mcb-private-folder-input"
                        />
                        <HyperGlassCheckbox
                          checked={privateHideDot}
                          onChange={(v) => {
                            clearSaveError();
                            setPrivateHideDot(v);
                          }}
                          label="存为隐藏目录（自动加 . 前缀）"
                          testId="mcb-private-hidedot-checkbox"
                        />
                      </div>
                    </div>
                    {privateFolderValidationError ? (
                      <p className="mcb-field-error" id={privateErrorId} role="alert" data-testid="mcb-private-folder-error">
                        {privateFolderValidationError}
                      </p>
                    ) : effectivePrivatePreview ? (
                      <div className="mcb-preview-path">生效路径预览：{effectivePrivatePreview}</div>
                    ) : null}
                  </div>
                ) : (
                  <p className="mcb-field-hint">
                    私密笔记默认不勾选；启用后须单独指定父目录与隐藏文件夹名，与普通笔记完全隔离。
                  </p>
                )}
              </div>
            </>
          ) : isContact ? (
            <div className="mcb-album-box" data-testid="mcb-contact-box">
              <span className="mcb-field-label">通讯录双轨备份与历史快照</span>
              <p className="mcb-field-hint">
                每次同步输出可直接恢复至小米云/手机/Outlook 的标准 vCard 3.0（contacts_latest.vcf）、完整结构化 JSON（contacts_latest.json）与联系人头像（avatars/）；仅在内容变更时于 snapshots/ 保存时间戳快照。
              </p>
              <div className="mcb-field">
                <label className="mcb-field-label" htmlFor={fieldId('retention')}>历史快照保留上限（0 为无限保留）</label>
                <HyperGlassNumberInput
                  id={fieldId('retention')}
                  {...fieldErrors('retention')}
                  aria-describedby={numberFieldDescriptions('retention')}
                  value={contactSnapshotRetention}
                  onChange={(v) => { clearFieldSaveError('retention'); setContactSnapshotRetention(v); }}
                  min={0}
                  max={365}
                  step={1}
                  unit="份"
                  stepperLabel="历史快照保留数量"
                />
              </div>
            </div>
          ) : isSms ? (
            <div className="mcb-album-box" data-testid="mcb-sms-box">
              <span className="mcb-field-label">短信归档选项（只增不减合并，绝不删除历史短信）</span>
              <div className="mcb-form-stack" style={{ gap: 8 }}>
                <HyperGlassCheckbox
                  checked={smsIncludeLocked}
                  onChange={setSmsIncludeLocked}
                  label="包含收藏/锁定短信（/sms/locked）"
                  testId="mcb-sms-locked-checkbox"
                />
                <HyperGlassCheckbox
                  checked={smsExportMarkdown}
                  onChange={setSmsExportMarkdown}
                  label="导出按联系人归档的可读 Markdown 对话（conversations/*.md）"
                  testId="mcb-sms-md-checkbox"
                />
                <HyperGlassCheckbox
                  checked={smsExportCsv}
                  onChange={setSmsExportCsv}
                  label="导出 Excel 可直接打开的 UTF-8 CSV 表格（sms_archive.csv）"
                  testId="mcb-sms-csv-checkbox"
                />
                <HyperGlassCheckbox
                  checked={smsLookupContacts}
                  onChange={setSmsLookupContacts}
                  label="自动关联云端通讯录，在可读导出中显示「姓名 (号码)」"
                  testId="mcb-sms-contacts-checkbox"
                />
              </div>
            </div>
          ) : isCalllog ? (
            <div className="mcb-album-box" data-testid="mcb-calllog-box">
              <span className="mcb-field-label">通话记录归档选项（与短信接口完全独立，只增不减合并）</span>
              <div className="mcb-form-stack" style={{ gap: 8 }}>
                <HyperGlassCheckbox
                  checked={calllogExportCsv}
                  onChange={setCalllogExportCsv}
                  label="导出 Excel 可直接打开的 UTF-8 CSV 表格（calllog_archive.csv）"
                  testId="mcb-calllog-csv-checkbox"
                />
                <HyperGlassCheckbox
                  checked={calllogLookupContacts}
                  onChange={setCalllogLookupContacts}
                  label="自动关联云端通讯录，在 CSV 与 JSON 中附加联系人姓名"
                  testId="mcb-calllog-contacts-checkbox"
                />
              </div>
              <p className="mcb-field-hint">
                实测小米推送通道不含独立的通话记录水位，因此本模块使用手动触发与定时计划同步。
              </p>
            </div>
          ) : (
            <>
              <div className="mcb-album-box">
            <div className="mcb-field-row" style={{ justifyContent: 'space-between' }}>
              <span className="mcb-field-label">选择要备份的普通/共享相册（已排除私密相册）</span>
              <div className="mcb-field-row">
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  onClick={() => void loadAlbums(accountId, true)}
                  disabled={albumsLoading || !accountId}
                >
                  {albumsLoading ? '刷新中…' : '刷新相册'}
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  onClick={() => {
                    setSelectedAlbums(visibleAlbums.filter((a) => !a.isShared).map((a) => a.albumId));
                    setSelectedShared(visibleAlbums.filter((a) => a.isShared).map((a) => a.albumId));
                  }}
                >
                  全选可见
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  onClick={() => {
                    setSelectedAlbums([]);
                    setSelectedShared([]);
                  }}
                >
                  清空
                </button>
              </div>
            </div>
            <div className="mcb-field-row">
              <input
                type="text"
                className="hg-input mcb-grow"
                value={albumSearch}
                onChange={(e) => setAlbumSearch(e.target.value)}
                aria-label="筛选相册名称"
                placeholder="筛选相册名称…"
              />
              <HyperGlassCheckbox
                checked={hideEmpty}
                onChange={setHideEmpty}
                label="隐藏空相册"
              />
            </div>
            {albumsError ? <p className="mcb-field-error" role="alert">{albumsError}</p> : null}
            <div className="mcb-album-list">
              {visibleAlbums.length === 0 ? (
                <p className="mcb-field-hint">{albumsLoading ? '正在加载云相册列表…' : '暂无匹配相册'}</p>
              ) : (
                visibleAlbums.map((alb) => {
                  const checked = alb.isShared
                    ? selectedShared.includes(alb.albumId)
                    : selectedAlbums.includes(alb.albumId);
                  return (
                    <div key={alb.albumId} className="mcb-album-item">
                      <HyperGlassCheckbox
                        checked={checked}
                        onChange={(v) => toggleAlbum(alb, v)}
                        label={
                          <span>
                            {alb.name}
                            {alb.isShared ? '（共享）' : ''}
                          </span>
                        }
                      />
                      <span className="mcb-badge">{alb.count}</span>
                    </div>
                  );
                })
              )}
            </div>
          </div>

          <div className="mcb-private-card">
            <HyperGlassCheckbox
              checked={includePrivate}
              onChange={(checked) => {
                if (checked && !privateConfirmed) {
                  setPrivateConfirmOpen(true);
                } else if (!checked) {
                  clearSaveError();
                  setIncludePrivate(false);
                  setPrivateConfirmed(false);
                } else {
                  setIncludePrivate(true);
                }
              }}
              label={
                <span>
                  包含私密相册（ID: 1000
                  {privateAlbumInfo?.present ? `，约 ${privateAlbumInfo.count} 项` : ''}）
                </span>
              }
              testId="mcb-private-checkbox"
            />
            {includePrivate ? (
              <div className="mcb-form-stack">
                <div className="mcb-field">
                  <label className="mcb-field-label" htmlFor={fieldId('private-parent')}>私密相册父目录</label>
                  <div className="mcb-field-row">
                    <input
                      type="text"
                      className="hg-input mcb-grow"
                      id={fieldId('private-parent')}
                      {...privateParentErrorProps}
                      value={privateParentPath}
                      onChange={(e) => {
                        privateParentTouchedRef.current = true;
                        clearSaveError();
                        setPrivateParentPath(e.target.value);
                      }}
                      data-testid="mcb-private-parent-input"
                    />
                    <button
                      type="button"
                      className="hg-btn"
                      id="mcb-browse-private"
                      onClick={() => setBrowseTarget('private')}
                    >
                      选择父目录
                    </button>
                  </div>
                </div>
                <div className="mcb-field">
                  <label className="mcb-field-label" htmlFor={fieldId('private-folder')}>
                    子文件夹名称（禁止输入点号 `.`）
                  </label>
                  <div className="mcb-field-row">
                    <input
                      id={fieldId('private-folder')}
                      {...privateFolderErrorProps}
                      type="text"
                      className="hg-input mcb-grow"
                      value={privateFolderName}
                      onChange={(e) => {
                        privateFolderTouchedRef.current = true;
                        clearSaveError();
                        setPrivateFolderName(e.target.value);
                      }}
                      placeholder="例如：私密相册"
                      data-testid="mcb-private-folder-input"
                    />
                    <HyperGlassCheckbox
                      checked={privateHideDot}
                      onChange={(v) => {
                        clearSaveError();
                        setPrivateHideDot(v);
                      }}
                      label="存为隐藏目录（自动加 . 前缀）"
                      testId="mcb-private-hidedot-checkbox"
                    />
                  </div>
                </div>
                {privateFolderValidationError ? (
                  <p className="mcb-field-error" id={privateErrorId} role="alert" data-testid="mcb-private-folder-error">
                    {privateFolderValidationError}
                  </p>
                ) : effectivePrivatePreview ? (
                  <div className="mcb-preview-path">生效路径预览：{effectivePrivatePreview}</div>
                ) : null}
              </div>
            ) : (
              <p className="mcb-field-hint">
                私密相册默认不勾选，且已从「全选普通相册」中隔离；启用后可单独指定父目录与隐藏文件夹名。
              </p>
            )}
          </div>
            </>
          )}

          {warningDirectoryConflicts.length > 0 ? (
            <div className="hg-modal-warn-box mcb-form-stack" role="status" data-testid="mcb-task-dir-conflict-warn">
              <p style={{ margin: 0 }}>
                <strong>检测到目录路径冲突：</strong>
                {warningDirectoryConflicts.map((c) => `「${c.task.name}」（${c.detail}）`).join('；')}
                。为避免不同任务或私密目录互相干扰，建议为各任务指定互不嵌套的独立目录。
              </p>
            </div>
          ) : null}

          {blockingDirectoryConflicts.length === 0 && diffDestOverlaps.length > 0 ? (
            <div className="hg-modal-warn-box mcb-form-stack" role="status" data-testid="mcb-task-overlap-warn">
              {diffDestOverlaps.length > 0 ? (
                <p style={{ margin: 0 }}>
                  <strong>
                    {isRecorder
                      ? '检测到重叠分类（落盘路径不同）：'
                      : isDrive
                        ? '检测到重叠云盘范围（落盘路径不同）：'
                        : isStructured
                          ? '检测到重叠任务（落盘路径不同）：'
                          : '检测到重叠相册（落盘路径不同）：'}
                  </strong>
                  {diffDestOverlaps
                    .map(
                      (o) =>
                        `「${o.task.name}」（${formatOverlapLabelPreview(
                          o.diffDestLabels,
                          3,
                          isRecorder ? '个分类' : isDrive ? '项范围' : isStructured ? '项' : '个相册',
                        )}）`,
                    )
                    .join('；')}
                  。因目标目录{isDrive || isStructured ? '' : '或目录组织方式'}不同，重叠{isRecorder ? '分类' : isDrive ? '范围' : isStructured ? '任务' : '相册'}会在各自目录分别保存副本。
                </p>
              ) : null}
            </div>
          ) : null}

          <div className="mcb-field-row">
            {!isDrive && !isStructured ? (
              <div className="mcb-field mcb-grow">
                <label className="mcb-field-label" htmlFor={fieldId('preset')}>目录组织方式</label>
                <AdaptivePicker
                  id={fieldId('preset')}
                {...fieldErrors('preset')}
                sheetTitle="目录组织方式"
                  variant="wheel"
                  options={isRecorder ? RECORDER_DIR_PRESET_OPTIONS : DIR_PRESET_OPTIONS}
                  value={dirPreset}
                  onChange={(v) => { clearFieldSaveError('preset'); setDirPreset(v); }}
                />
              </div>
            ) : null}
            {!isRecorder && !isDrive && !isStructured ? (
              <div className="mcb-field mcb-grow">
                <label className="mcb-field-label" htmlFor={fieldId('media')}>媒体类型筛选</label>
                <AdaptivePicker
                  id={fieldId('media')}
                {...fieldErrors('media')}
                sheetTitle="媒体类型筛选"
                  variant="wheel"
                  options={MEDIA_FILTER_OPTIONS}
                  value={mediaFilter}
                  onChange={(v) => { clearFieldSaveError('media'); setMediaFilter(v); }}
                />
              </div>
            ) : null}
            <div className="mcb-field mcb-grow">
              <label className="mcb-field-label" htmlFor={fieldId('schedule')}>定时同步策略</label>
              <AdaptivePicker
                id={fieldId('schedule')}
              {...fieldErrors('schedule')}
              sheetTitle="定时同步策略"
                variant="wheel"
                options={SCHEDULE_OPTIONS}
                value={schedule}
                onChange={(v) => { clearFieldSaveError('schedule'); setSchedule(v); }}
              />
            </div>
            {schedule === 'daily' ? (
              <div className="mcb-field">
                <TimePicker
                  label="执行时间"
                  value={dailyTime}
                  onChange={setDailyTime}
                />
              </div>
            ) : null}
          </div>
          {!isRecorder && !isDrive && !isStructured && editingTask && expandsMediaFilter(editingTask.mediaFilter, mediaFilter) ? (
            <p className="hg-modal-info-box" style={{ margin: 0 }} data-testid="mcb-cursor-reset-hint">
              保存后将自动重置该任务的相册扫描游标以补拉新增媒体类型；已同步过的文件会命中本地账本零下载跳过。
            </p>
          ) : null}

          <div className="mcb-field">
            {!isContact && !isSms && !isCalllog ? (
              <label className="mcb-field-label" htmlFor={fieldId('speed')}>下载限速（0 为不限速）</label>
            ) : null}
            <div className="mcb-field-row">
              {!isContact && !isSms && !isCalllog ? (
                <HyperGlassNumberInput
                  id={fieldId('speed')}
                  {...fieldErrors('speed')}
                  aria-describedby={numberFieldDescriptions('speed')}
                  value={speedLimitKBps}
                  onChange={(v) => { clearFieldSaveError('speed'); setSpeedLimitKBps(v); }}
                  min={0}
                  max={1048576}
                  step={512}
                  unit="KB/s"
                  stepperLabel="下载限速"
                />
              ) : null}
              <HyperGlassCheckbox
                checked={enabled}
                onChange={setEnabled}
                label="启用此任务（自动触发）"
              />
            </div>
          </div>

          {isRecorder ? (
            <>
              <div className="mcb-field">
                <HyperGlassCheckbox
                  checked={metadataSidecar}
                  onChange={setMetadataSidecar}
                  label="生成无损 JSON 伴随文件（<原文件名>.json，默认关闭）"
                  testId="mcb-rec-json-checkbox"
                />
                {metadataSidecar ? (
                  <p className="mcb-field-hint">
                    在音频文件旁写入录音时间、时长、分类、联系人/号码与备注等白名单元数据，不包含任何加密字段，也不修改原始音频字节。
                  </p>
                ) : null}
              </div>

              <div className="mcb-field">
                <HyperGlassCheckbox
                  checked={audioTagBackfillMp3}
                  onChange={setAudioTagBackfillMp3}
                  label="为缺少标签的 MP3 补写 ID3v2.3 标签（默认关闭）"
                  testId="mcb-rec-id3-checkbox"
                />
                {audioTagBackfillMp3 ? (
                  <p className="hg-modal-warn-box" style={{ margin: 0 }}>
                    仅对不含 ID3v2 头部的有效 MP3 生效（自动跳过 M4A / AAC / AMR / WAV 等非 MP3 格式）。改写文件字节会导致本地 SHA-1 与云端不一致，后续去重与深度校验将使用账本记录的落盘 SHA-1（disk_sha1）。
                  </p>
                ) : null}
              </div>
            </>
          ) : isNote || isContact || isSms ? (
            <div className="mcb-field">
              <HyperGlassCheckbox
                checked={realtimeEnabled}
                onChange={setRealtimeEnabled}
                label={`开启实时事件触发（云端${taskTypeLabel(taskType)}变化后约 60 秒自动同步，默认关闭）`}
                testId={`mcb-${taskType}-realtime-checkbox`}
              />
              {realtimeEnabled ? (
                <p className="mcb-field-hint">
                  与云相册/云盘共用单账号小米推送长连接（MiPush），自动合并 60 秒内的连续变动后再触发同步，并保留原有定时计划作为兜底。
                  {!enabled ? '当前任务处于停用状态，重新启用后才会建立监听。' : ''}
                </p>
              ) : null}
            </div>
          ) : isCalllog ? null : isDrive ? (
            <div className="mcb-field">
              <HyperGlassCheckbox
                checked={realtimeEnabled}
                onChange={setRealtimeEnabled}
                label="开启实时事件触发（云端云盘变化后约 60 秒自动同步，默认关闭）"
                testId="mcb-drive-realtime-checkbox"
              />
              {realtimeEnabled ? (
                <p className="mcb-field-hint">
                  与云相册共用单账号小米推送长连接（MiPush，监听 micloud.cloud.disk.sync），自动合并 60 秒内的连续变动后再触发同步，并保留原有定时计划作为兜底。
                  {!enabled ? '当前任务处于停用状态，重新启用后才会建立监听。' : ''}
                </p>
              ) : null}
            </div>
          ) : (
            <>
              <div className="mcb-field">
                <HyperGlassCheckbox
                  checked={realtimeEnabled}
                  onChange={setRealtimeEnabled}
                  label="开启实时事件触发（云端相册变化后约 60 秒自动同步，默认关闭）"
                  testId="mcb-realtime-checkbox"
                />
                {realtimeEnabled ? (
                  <p className="mcb-field-hint">
                    基于小米云原生推送长连接（MiPush），自动合并 60 秒内的连续变动后再触发同步，并保留原有定时计划作为兜底。
                    {!enabled ? '当前任务处于停用状态，重新启用后才会建立监听。' : ''}
                  </p>
                ) : null}
              </div>

              <div className="mcb-field">
                <HyperGlassCheckbox
                  checked={xmpSidecar}
                  onChange={setXmpSidecar}
                  label="生成无损 XMP 伴随文件（<原文件名>.xmp，默认关闭）"
                  testId="mcb-xmp-checkbox"
                />
                {xmpSidecar ? (
                  <p className="mcb-field-hint">
                    与原始媒体文件并排写入拍摄时间、相册名及可用相机/地理信息，不修改原文件字节（保持 SHA-1 不变）。对已有任务仅作用于后续新同步及校验补拉的文件。
                  </p>
                ) : null}
              </div>

              <div className="mcb-field">
                <HyperGlassCheckbox
                  checked={exifBackfillJpeg}
                  onChange={setExifBackfillJpeg}
                  label="为缺少拍摄时间的 JPEG 补写 EXIF DateTimeOriginal（默认关闭）"
                  testId="mcb-exif-checkbox"
                />
                {exifBackfillJpeg ? (
                  <p className="hg-modal-warn-box" style={{ margin: 0 }}>
                    仅对缺少 DateTimeOriginal 的 JPEG 生效（不修改视频/HEIC/RAW）。改写文件字节会导致本地文件 SHA-1 与云端不一致，后续去重将仅依赖本地同步账本。
                  </p>
                ) : null}
              </div>
            </>
          )}
        </div>
      </HyperGlassModal>

      <HyperGlassModal
        isOpen={privateConfirmOpen}
        nested
        modalId="mcb-private-confirm"
        title={isNote ? '确认启用私密笔记备份' : '确认启用私密相册备份'}
        onClose={() => setPrivateConfirmOpen(false)}
        footer={
          <div className="mcb-field-row">
            <button type="button" className="hg-btn" onClick={() => setPrivateConfirmOpen(false)}>
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              onClick={() => {
                if (isNote) {
                  setPrivateNotesConfirmed(true);
                  setIncludePrivateNotes(true);
                } else {
                  setPrivateConfirmed(true);
                  setIncludePrivate(true);
                }
                setPrivateConfirmOpen(false);
              }}
              data-testid="mcb-private-confirm-btn"
            >
              我已知晓，确认启用
            </button>
          </div>
        }
      >
        <p className="hg-modal-warn-box">
          {isNote
            ? '私密笔记（folderId: 2）解密后将以明文 Markdown 与 JSON 形式备份到您指定的 NAS 目录。请确认该目录访问权限符合预期；如勾选「存为隐藏目录」，仅在 SMB 等客户端默认隐藏点文件，并非加密存储。'
            : '私密相册中的媒体文件解密后将以明文形式备份到您指定的 NAS 目录。请确认该目录访问权限符合您的预期；如勾选「存为隐藏目录」，仅在 SMB 等客户端默认隐藏点文件，并非加密存储。'}
        </p>
      </HyperGlassModal>

      {isOpen && rebuildDraft && (
        <RebuildModal draft={rebuildDraft} privateDir={anyPrivateEnabled ? effectivePrivatePreview : undefined}
          accountLabel={accountOptions.find(option => option.value === rebuildDraft.accountId)?.label || '所选小米账号'}
          onClose={() => setRebuildDraft(null)}
          onSubmitted={(created) => {
            setRebuildDraft(null);
            if (onRebuildSubmitted) onRebuildSubmitted(created);
            else if (created) onSaved(false);
            else onClose();
          }}
        />
      )}

      {browseTarget ? (
        <FolderBrowserModal
          modalId="mcb-folder-browser"
          title={browseTarget === 'main' ? '选择备份目标目录' : isNote ? '选择私密笔记父目录' : '选择私密相册父目录'}
          storageLabel="机主数据池"
          directories={browseDirs}
          initialPath={browseTarget === 'main' ? targetDir || defaultDataRoot : privateParentPath || targetDir || defaultDataRoot}
          rootPath={defaultDataRoot}
          triggerElementId={browseTarget === 'main' ? 'mcb-browse-main' : 'mcb-browse-private'}
          loadingDirectories={browseLoading}
          loadError={browseError}
          onBrowseDirectory={handleBrowseDir}
          onCreateSubfolder={handleCreateSubfolder}
          onCancel={() => setBrowseTarget(null)}
          onConfirm={(selected) => {
            clearSaveError();
            if (browseTarget === 'main') {
              dirTouchedRef.current = true;
              setTargetDir(selected);
              if (!privateParentTouchedRef.current) {
                setPrivateParentPath(selected);
              }
            } else {
              privateParentTouchedRef.current = true;
              setPrivateParentPath(selected);
            }
            setBrowseTarget(null);
          }}
        />
      ) : null}
    </>
  );
}
