import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { focusIfLost } from '../../../frontend/src/components/useModalKeyboardFocus';
import { focusFirstInvalidField } from '../../../frontend/src/lib/useFormValidation';
import {
  MAX_SUBFOLDER_NAME_CHARS,
  MAX_SUBFOLDER_NAME_UTF8_BYTES,
  validateCreateSubfolderInput,
} from '../../../frontend/src/lib/folderBrowserState';
import { mcbGet, mcbPost, MiCloudApiError } from './client';
import {
  computeDirectoryConflicts,
  computeIntraTaskPrivateConflict,
  computeTaskOverlaps,
  pathsOverlap,
} from './overlap';
import {
  DEFAULT_RECORDER_CATEGORIES,
  DEFAULT_TASK_META,
  SAVE_ERROR_FIELDS,
  isPrivateDirectoryNotEmptyMessage,
  type StorageDirsResp,
  type TaskErrorField,
  type TaskModalProps,
} from './taskModalOptions';
import {
  parseTaskLimit,
  type MiCloudAlbumItem,
  type MiCloudDirPreset,
  type MiCloudDriveScope,
  type MiCloudDriveSyncMode,
  type MiCloudMediaFilter,
  type MiCloudRecorderCategory,
  type MiCloudSchedule,
  type MiCloudTaskType,
} from './types';
import { useTaskModalLoaders } from './useTaskModalLoaders';

export function useTaskModalController({
  isOpen,
  editingTask,
  accounts,
  defaultDataRoot,
  existingTasks,
  inPlaceRebuildAvailable = false,
  onSaved,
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


  const loaders = useTaskModalLoaders(isOpen, accountId, taskType);
  const {
    albums,
    privateAlbumInfo,
    albumsLoading,
    albumsError,
    hideEmpty,
    setHideEmpty,
    albumSearch,
    setAlbumSearch,
    recorderCategories,
    recorderTotalCount,
    recorderLoading,
    recorderError,
    driveFolders,
    driveRootFileCount,
    driveFoldersLoading,
    driveFoldersError,
    driveFolderSearch,
    setDriveFolderSearch,
    noteSummary,
    noteSummaryLoading,
    noteSummaryError,
    loadAlbums,
    loadRecorderSummary,
    loadDriveFolders,
    loadNoteSummary,
    resetLoaders,
    setRecorderCategories,
    setRecorderTotalCount,
    setRecorderError,
    setDriveFolders,
    setDriveRootFileCount,
    setDriveFoldersError,
    setNoteSummary,
    setNoteSummaryError,
  } = loaders;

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
      resetLoaders();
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
    resetLoaders();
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

  return {
    fieldId, saveErrorId, privateErrorId, conflictErrorId,
    taskType, name, setName, accountId, setAccountId, targetDir, setTargetDir,
    selectedAlbums, setSelectedAlbums, selectedShared, setSelectedShared,
    selectedCategories, setSelectedCategories,
    driveScope, setDriveScope, selectedDriveFolderIds, setSelectedDriveFolderIds,
    includeDriveRootFiles, setIncludeDriveRootFiles, driveSyncMode, setDriveSyncMode,
    includeTodo, setIncludeTodo, noteArchiveHistory, setNoteArchiveHistory,
    includePrivateNotes, setIncludePrivateNotes, privateNotesConfirmed, setPrivateNotesConfirmed,
    contactSnapshotRetention, setContactSnapshotRetention,
    smsIncludeLocked, setSmsIncludeLocked, smsExportMarkdown, setSmsExportMarkdown,
    smsExportCsv, setSmsExportCsv, smsLookupContacts, setSmsLookupContacts,
    calllogExportCsv, setCalllogExportCsv, calllogLookupContacts, setCalllogLookupContacts,
    dirPreset, setDirPreset, mediaFilter, setMediaFilter,
    xmpSidecar, setXmpSidecar, metadataSidecar, setMetadataSidecar,
    audioTagBackfillMp3, setAudioTagBackfillMp3,
    schedule, setSchedule, dailyTime, setDailyTime,
    speedLimitKBps, setSpeedLimitKBps, exifBackfillJpeg, setExifBackfillJpeg,
    realtimeEnabled, setRealtimeEnabled, enabled, setEnabled,
    includePrivate, setIncludePrivate, privateConfirmed, setPrivateConfirmed,
    privateConfirmOpen, setPrivateConfirmOpen, privateParentPath, setPrivateParentPath,
    privateFolderName, setPrivateFolderName, privateHideDot, setPrivateHideDot,
    albums, privateAlbumInfo, albumsLoading, albumsError, hideEmpty, setHideEmpty,
    albumSearch, setAlbumSearch,
    recorderCategories, recorderTotalCount, recorderLoading, recorderError,
    driveFolders, driveRootFileCount, driveFoldersLoading, driveFoldersError,
    driveFolderSearch, setDriveFolderSearch,
    noteSummary, noteSummaryLoading, noteSummaryError,
    browseTarget, setBrowseTarget, browseDirs, browseLoading, browseError,
    saving, rebuildDraft, setRebuildDraft, error, errorSeq, errorDirTarget,
    formStackRef, saveErrorBox, saveHadFocus, nameTouchedRef, dirTouchedRef,
    privateParentTouchedRef, privateFolderTouchedRef, editingHasLiveAccount,
    loadAlbums, loadRecorderSummary, loadDriveFolders, loadNoteSummary,
    setRecorderCategories, setRecorderTotalCount, setRecorderError,
    setDriveFolders, setDriveRootFileCount, setDriveFoldersError,
    setNoteSummary, setNoteSummaryError, clearSaveError,
    handleBrowseDir, handleCreateSubfolder, visibleAlbums, toggleAlbum,
    isRecorder, isDrive, isNote, isContact, isSms, isCalllog, isStructured,
    anyPrivateEnabled, privateValidation, privateFolderValidationError,
    effectivePrivatePreview, visibleDriveFolders, handleTaskTypeChange,
    toggleRecorderCategory, diffDestOverlaps, directoryConflicts,
    blockingDirectoryConflicts, warningDirectoryConflicts,
    fieldErrors, mainErrorProps, privateParentErrorProps, privateFolderErrorProps,
    numberFieldDescriptions, clearFieldSaveError, submitPayload,
    canOfferRebuild, handleSave, accountOptions, defaultDataRoot, editingTask,
  };
}

export type TaskModalController = ReturnType<typeof useTaskModalController>;
