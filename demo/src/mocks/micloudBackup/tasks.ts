import { computeIntraTaskPrivateConflict } from '../../../../frontend/src/workbenches/micloudbackup/overlap';
import { parseTaskLimit } from '../../../../frontend/src/workbenches/micloudbackup/types';
import { errorResponse, jsonResponse, type DemoRequestContext } from '../types';
import { DEMO_DATA_ROOT } from './fixtures';
import {
  allocateTaskId,
  clearTaskRecords,
  decorateDemoTask,
  findDemoTaskDirConflict,
  formatDemoAccount,
  isDemoDirNonEmpty,
  parseDemoStrictBool,
  sameDemoPath,
  validateDemoPrivateFolder,
  type MiCloudBackupState,
  type MockTask,
} from './types';

export function saveDemoTask(
  state: MiCloudBackupState,
  req: DemoRequestContext,
  mode: 'normal' | 'rebuild',
): Response {
  const body = req.bodyJson<Record<string, unknown>>();
  const taskType = String(body.taskType || 'gallery') as MockTask['taskType'];
  if (!['gallery', 'recorder', 'drive', 'note', 'contact', 'sms', 'calllog'].includes(taskType)) {
    return errorResponse('不支持的任务类型', 400, { errorCode: 'TASK_TYPE_UNSUPPORTED' });
  }
  const isGallery = taskType === 'gallery';
  const isRecorder = taskType === 'recorder';
  const isDrive = taskType === 'drive';
  const isNote = taskType === 'note';
  const isContact = taskType === 'contact';
  const isSms = taskType === 'sms';
  const isCalllog = taskType === 'calllog';

  // tasks/save replaces the configuration, so existing tasks also need a target.
  const targetDir = String(body.targetDir || '').trim();
  if (!targetDir) {
    return errorResponse('请选择 NAS 备份目标目录', 400, { errorCode: 'TASK_INVALID_TARGET' });
  }
  const accountId = String(body.accountId || '');
  const acct = state.accounts.find((a) => a.accountId === accountId);
  const id = (typeof body.id === 'string' ? body.id.trim() : '') || allocateTaskId(state);
  const idx = state.tasks.findIndex((t) => t.id === id);
  const prevTask = idx >= 0 ? state.tasks[idx] : null;
  if (prevTask && prevTask.taskType !== taskType) {
    return errorResponse('编辑已有备份任务时不支持更换任务类型', 400, { errorCode: 'TASK_TYPE_IMMUTABLE' });
  }
  if (prevTask && prevTask.accountId !== accountId && state.accounts.some((a) => a.accountId === prevTask.accountId)) {
    return errorResponse('编辑已有备份任务时不支持更换所属小米账号', 400, { errorCode: 'TASK_ACCOUNT_IMMUTABLE' });
  }

  // Parse each scope once. Both the running-state guard and the saved task
  // below consume these effective values, including the default scope.
  const ids = (value: unknown): string[] =>
    Array.isArray(value) ? [...new Set(value.map(String).map((x) => x.trim()).filter(Boolean))].sort() : [];
  const differ = (a: string[], b: string[]) => JSON.stringify(ids(a)) !== JSON.stringify(ids(b));
  const validCats = ['recorder', 'phonecall', 'fm', 'app'] as const;
  const selectedCats =
    body.selectedCategories == null
      ? [...validCats]
      : validCats.filter((c) => ids(body.selectedCategories).includes(c));
  if (
    isRecorder &&
    body.selectedCategories != null &&
    (!Array.isArray(body.selectedCategories) ||
      ids(body.selectedCategories).some((c) => !selectedCats.includes(c as (typeof validCats)[number])))
  ) {
    return errorResponse('包含无效的录音分类', 400, { errorCode: 'TASK_INVALID_CATEGORIES' });
  }
  if (isRecorder && selectedCats.length === 0) {
    return errorResponse('请至少选择一个录音分类', 400, { errorCode: 'TASK_NO_CATEGORIES' });
  }
  const preset = String(body.dirPreset || (isRecorder ? 'category_ym' : 'album_flat')).trim() as MockTask['dirPreset'];
  const validPresets = isRecorder
    ? ['category_ym', 'category_flat', 'ym_category', 'ym_flat', 'flat']
    : ['album_flat', 'album_ym', 'ym_flat', 'ym_album', 'album_ym_dash'];
  if ((isRecorder || isGallery) && !validPresets.includes(preset)) {
    return errorResponse('无效的目录结构预设', 400, { errorCode: 'TASK_INVALID_PRESET' });
  }
  const mediaFilter = String(body.mediaFilter || 'all').trim() as MockTask['mediaFilter'];
  if (isGallery && !['all', 'image', 'video'].includes(mediaFilter)) {
    return errorResponse('无效的媒体类型筛选选项', 400, { errorCode: 'TASK_INVALID_MEDIA_FILTER' });
  }
  const selectedAlbums = ids(body.selectedAlbumIds).filter((albumId) => albumId !== '1000');
  const selectedShared = ids(body.selectedSharedAlbumIds);
  const driveScope = String(body.driveScope || 'all').trim() as MockTask['driveScope'];
  if (isDrive && !['all', 'selected'].includes(driveScope)) {
    return errorResponse('无效的云盘备份范围选项', 400, { errorCode: 'TASK_INVALID_DRIVE_SCOPE' });
  }
  if (isDrive && body.selectedDriveFolderIds != null && !Array.isArray(body.selectedDriveFolderIds)) {
    return errorResponse('云盘文件夹列表格式无效', 400, { errorCode: 'TASK_INVALID_DRIVE_FOLDERS' });
  }
  const selectedDriveFolderIds = driveScope === 'selected' ? ids(body.selectedDriveFolderIds) : [];
  const includeDriveRootFiles = driveScope === 'all' || Boolean(body.includeDriveRootFiles);
  if (isDrive && driveScope === 'selected' && !selectedDriveFolderIds.length && !includeDriveRootFiles) {
    return errorResponse('选择「指定顶层文件夹」时，请至少勾选一个文件夹或包含根目录散落文件', 400, {
      errorCode: 'TASK_NO_DRIVE_SCOPE',
    });
  }
  const driveSyncMode = ['smart', 'append_only', 'strict'].includes(String(body.driveSyncMode))
    ? (String(body.driveSyncMode) as MockTask['driveSyncMode'])
    : 'smart';
  const parseLimit = (value: unknown, max: number) => parseTaskLimit(value === '' ? 0 : (value ?? 0), max);
  const retention = isContact ? parseLimit(body.contactSnapshotRetention, 365) : 0;
  if (retention === null) {
    return errorResponse('历史快照保留数量须为 0 至 365 的整数', 400, { errorCode: 'TASK_INVALID_RETENTION' });
  }
  const speed = parseLimit(body.speedLimitKBps, 1048576);
  if (speed === null) {
    return errorResponse('下载限速须为 0 至 1048576 的整数（KB/s）', 400, { errorCode: 'TASK_INVALID_SPEED' });
  }

  const wasPrivate = Boolean(isGallery ? prevTask?.includePrivateAlbum : isNote && prevTask?.includePrivateNotes);
  let includePrivate = false;
  let privateHideDot = true;
  let privateParentPath = '';
  let privateFolderName = '';
  let privateEffectivePath = '';
  if (isNote || isGallery) {
    const enabled = parseDemoStrictBool(body, isNote ? 'includePrivateNotes' : 'includePrivateAlbum', false);
    if (!enabled.ok) return errorResponse(enabled.error, 400, { errorCode: 'TASK_INVALID_PARAM' });
    const confirmed = parseDemoStrictBool(body, isNote ? 'privateNotesConfirmed' : 'privateAlbumConfirmed', false);
    if (!confirmed.ok) return errorResponse(confirmed.error, 400, { errorCode: 'TASK_INVALID_PARAM' });
    const hidden = parseDemoStrictBool(body, 'privateHideDot', true);
    if (!hidden.ok) return errorResponse(hidden.error, 400, { errorCode: 'TASK_INVALID_PARAM' });
    includePrivate = enabled.value;
    privateHideDot = hidden.value;
    if (includePrivate) {
      if (!wasPrivate && !confirmed.value) {
        return errorResponse(`首次启用私密${isNote ? '笔记' : '相册'}备份须完成二次确认`, 400, {
          errorCode: 'PRIVATE_CONFIRM_REQUIRED',
        });
      }
      privateParentPath = String(body.privateParentPath || targetDir).trim().replace(/\/+$/, '');
      privateFolderName = String(body.privateFolderName || '');
      const res = validateDemoPrivateFolder(privateParentPath, privateFolderName, privateHideDot);
      if (!res.ok) return errorResponse(res.error, 400, { errorCode: res.code });
      const intraErr = computeIntraTaskPrivateConflict(taskType, targetDir, res.effectivePath);
      if (intraErr) return errorResponse(intraErr, 400, { errorCode: 'PRIVATE_DIR_CONFLICT' });
      privateEffectivePath = res.effectivePath;
    }
  }
  if (isGallery && !selectedAlbums.length && !selectedShared.length && !includePrivate) {
    return errorResponse('请至少选择一个相册或启用私密相册备份', 400, { errorCode: 'TASK_NO_ALBUMS' });
  }

  const targetChanged = !prevTask || prevTask.accountId !== accountId || !sameDemoPath(targetDir, prevTask.targetDir);
  const privChanged =
    includePrivate !== wasPrivate ||
    (includePrivate && !sameDemoPath(privateEffectivePath, prevTask?.privateEffectivePath || ''));
  const includeTodo = isNote && Boolean(body.includeTodo ?? true);
  const smsIncludeLocked = isSms && Boolean(body.smsIncludeLocked ?? true);
  if (prevTask?.runtimeState === 'running') {
    let scopeChanged = false;
    if (isDrive) {
      scopeChanged =
        driveScope !== prevTask.driveScope ||
        differ(selectedDriveFolderIds, prevTask.driveScope === 'selected' ? prevTask.selectedDriveFolderIds : []) ||
        includeDriveRootFiles !== (prevTask.driveScope === 'all' || prevTask.includeDriveRootFiles);
    } else if (isRecorder) {
      scopeChanged = differ(selectedCats, prevTask.selectedCategories) || preset !== (prevTask.dirPreset || 'category_ym');
    } else if (isGallery) {
      scopeChanged =
        differ(selectedAlbums, prevTask.selectedAlbumIds) ||
        differ(selectedShared, prevTask.selectedSharedAlbumIds) ||
        mediaFilter !== (prevTask.mediaFilter || 'all') ||
        preset !== (prevTask.dirPreset || 'album_flat');
    } else if (isNote) {
      scopeChanged = includeTodo !== Boolean(prevTask.includeTodo ?? true);
    } else if (isSms) {
      scopeChanged = smsIncludeLocked !== Boolean(prevTask.smsIncludeLocked ?? true);
    }
    if (targetChanged || scopeChanged || privChanged) {
      return errorResponse('任务正在运行，请先停止后再修改目标目录、私密目录或备份范围', 409, {
        errorCode: 'TASK_RUNNING',
      });
    }
  }

  // Every task type shares the same independent-directory policy.
  const conflict = findDemoTaskDirConflict(state.tasks, idx >= 0 ? id : '', targetDir, privateEffectivePath);
  if (conflict) {
    return errorResponse(
      `目标目录或私密目录与任务「${conflict.name}」存在路径重叠，所有备份任务均须使用互不嵌套的独立目录`,
      409,
      { errorCode: 'TASK_DIR_CONFLICT' },
    );
  }
  if (mode === 'normal' && targetChanged && isDemoDirNonEmpty(state, targetDir)) {
    return errorResponse('目标目录非空，新建任务或更改目录时须选择空目录或尚未创建的目录', 409, {
      errorCode: 'TASK_DIR_NOT_EMPTY',
    });
  }
  if (mode === 'normal' && includePrivate && privChanged && isDemoDirNonEmpty(state, privateEffectivePath)) {
    return errorResponse(`私密${isNote ? '笔记' : '相册'}目录非空，须选择空目录或尚未创建的目录`, 409, {
      errorCode: 'TASK_DIR_NOT_EMPTY',
    });
  }

  if (mode === 'rebuild') {
    if (![targetDir, privateEffectivePath].some((path) => path && isDemoDirNonEmpty(state, path))) {
      return errorResponse('目录为空，请直接创建普通任务', 409, { errorCode: 'REBUILD_UNSUPPORTED' });
    }
  }
  const prevFilter = prevTask?.mediaFilter || 'all';
  const cursorReset = Boolean(isGallery && prevTask && prevFilter !== 'all' && prevFilter !== mediaFilter);
  const task: MockTask = {
    id,
    name: String(
      body.name ||
        (isGallery ? '未命名任务' : isRecorder ? '未命名录音任务' : isDrive ? '未命名云盘任务' : `未命名${taskType}任务`),
    ),
    accountId,
    accountLabel: acct?.nickname || '演示账号',
    taskType,
    targetDir,
    selectedAlbumIds: isGallery ? selectedAlbums : [],
    selectedSharedAlbumIds: isGallery ? selectedShared : [],
    selectedCategories: isRecorder ? selectedCats : [],
    driveScope: isDrive ? driveScope : 'all',
    selectedDriveFolderIds: isDrive ? selectedDriveFolderIds : [],
    includeDriveRootFiles: isDrive && includeDriveRootFiles,
    driveSyncMode: isDrive ? driveSyncMode : 'smart',
    includeTodo,
    noteArchiveHistory: isNote && Boolean(body.noteArchiveHistory ?? true),
    includePrivateNotes: isNote && includePrivate,
    contactSnapshotRetention: retention,
    smsIncludeLocked,
    smsExportMarkdown: isSms && Boolean(body.smsExportMarkdown ?? true),
    smsExportCsv: isSms && Boolean(body.smsExportCsv ?? true),
    smsLookupContacts: isSms && Boolean(body.smsLookupContacts ?? true),
    calllogExportCsv: isCalllog && Boolean(body.calllogExportCsv ?? true),
    calllogLookupContacts: isCalllog && Boolean(body.calllogLookupContacts ?? true),
    includePrivateAlbum: isGallery && includePrivate,
    privateParentPath,
    privateFolderName,
    privateHideDot,
    privateEffectivePath,
    dirPreset: isGallery || isRecorder ? preset : 'album_flat',
    mediaFilter: isGallery ? mediaFilter : 'all',
    xmpSidecar: isGallery && Boolean(body.xmpSidecar),
    metadataSidecar: isRecorder && Boolean(body.metadataSidecar),
    audioTagBackfillMp3: isRecorder && Boolean(body.audioTagBackfillMp3),
    schedule: (body.schedule as MockTask['schedule']) || 'manual',
    dailyTime: String(body.dailyTime || (isRecorder ? '04:00' : isDrive ? '05:00' : '03:00')),
    speedLimitKBps: isGallery || isRecorder || isDrive || isNote ? speed : 0,
    exifBackfillJpeg: isGallery && Boolean(body.exifBackfillJpeg),
    realtimeEnabled: !isRecorder && !isCalllog && Boolean(body.realtimeEnabled),
    enabled: Boolean(body.enabled ?? true),
    syncedCount: prevTask?.syncedCount ?? 0,
    failedCount: prevTask?.failedCount ?? 0,
    lastVerifySummary: prevTask?.lastVerifySummary ?? null,
    lastRunAt: prevTask?.lastRunAt ?? null,
    lastRunStatus: prevTask?.lastRunStatus ?? '',
    lastRunMessage: prevTask?.lastRunMessage ?? '',
    runtimeState: prevTask?.runtimeState ?? 'idle',
    rebuildPending: prevTask?.rebuildPending ?? false,
    progress: prevTask?.progress ?? null,
  };
  if (prevTask?.rebuildPending) {
    // Pending rebuilds bind evidence to the selected roots, scope and layout;
    // ordinary settings (e.g. name and schedule) remain editable.
    const layoutKeys: Record<MockTask['taskType'], (keyof MockTask)[]> = {
      gallery: ['selectedAlbumIds', 'selectedSharedAlbumIds', 'dirPreset', 'mediaFilter', 'xmpSidecar', 'exifBackfillJpeg'],
      recorder: ['selectedCategories', 'dirPreset', 'metadataSidecar', 'audioTagBackfillMp3'],
      drive: ['driveScope', 'selectedDriveFolderIds', 'includeDriveRootFiles', 'driveSyncMode'],
      note: ['includeTodo', 'noteArchiveHistory'],
      contact: ['contactSnapshotRetention'],
      sms: ['smsIncludeLocked', 'smsExportMarkdown', 'smsExportCsv', 'smsLookupContacts'],
      calllog: ['calllogExportCsv', 'calllogLookupContacts'],
    };
    if (
      targetChanged ||
      privChanged ||
      layoutKeys[taskType].some((key) => JSON.stringify(prevTask[key]) !== JSON.stringify(task[key]))
    ) {
      return errorResponse('请先完成原位重建，再修改备份目录或范围', 409, { errorCode: 'REBUILD_PENDING' });
    }
  }
  if (idx >= 0) state.tasks[idx] = { ...state.tasks[idx], ...task };
  else state.tasks.push(task);
  return jsonResponse({ ok: true, task: decorateDemoTask(task, state.tasks), privateEffectivePath, cursorReset });
}

export function handleMiCloudTaskRoutes(
  state: MiCloudBackupState,
  req: DemoRequestContext,
  mode: 'normal' | 'rebuild',
): Response | null {
  const p = req.path;
  const m = req.method;

  if (m === 'GET' && p === '/api/state') {
    const active = state.tasks.find((t) => t.runtimeState === 'running');
    const accounts = state.accounts.map((acct) => formatDemoAccount(state, acct));
    return jsonResponse({
      ok: true,
      defaultDataRoot: DEMO_DATA_ROOT,
      inPlaceRebuildAvailable: true,
      runHistoryLimit: state.runHistoryLimit,
      queue: {
        activeTaskId: active?.id ?? null,
        queuedTaskIds: state.tasks.filter((t) => t.runtimeState === 'queued').map((t) => t.id),
      },
      accounts,
      tasks: state.tasks.map((t) => decorateDemoTask(t, state.tasks)),
      recentRuns: state.runs.slice(0, state.runHistoryLimit),
    });
  }

  if (m === 'GET' && p === '/api/tasks') {
    const active = state.tasks.find((t) => t.runtimeState === 'running');
    const queued = state.tasks.filter((t) => t.runtimeState === 'queued').map((t) => t.id);
    return jsonResponse({
      ok: true,
      defaultDataRoot: DEMO_DATA_ROOT,
      inPlaceRebuildAvailable: true,
      queue: { activeTaskId: active?.id ?? null, queuedTaskIds: queued },
      tasks: state.tasks.map((t) => decorateDemoTask(t, state.tasks)),
    });
  }

  if (m === 'POST' && p === '/api/tasks/save') {
    return saveDemoTask(state, req, mode);
  }

  if (m === 'POST' && p === '/api/tasks/delete') {
    const body = req.bodyJson<{ taskId?: string }>();
    state.tasks = state.tasks.filter((t) => t.id !== body.taskId);
    if (body.taskId) {
      clearTaskRecords(state, body.taskId);
    }
    return jsonResponse({ ok: true, deleted: true });
  }

  return null;
}
