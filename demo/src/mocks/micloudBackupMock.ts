import { errorResponse, jsonResponse, type DemoEndpointHandler, type DemoRequestContext } from './types';
import { parseTaskLimit } from '../../../frontend/src/workbenches/micloudbackup/types';
import { MiCloudBackupAuthHandler } from './micloudBackup/auth';
import {
  checkDemoIntraTaskPrivateConflict,
  createInitialMiCloudBackupState,
  decorateDemoTask,
  DEMO_DATA_ROOT,
  findDemoDirConflict,
  normalizeDemoPathKey,
  parseDemoStrictBool,
  REBUILD_ENTRY_FIXTURE,
  validateDemoPrivateFolder,
  type MockAccount,
  type MockTask,
  type RebuildEntry,
} from './micloudBackup/fixtures';
import {
  MiCloudBackupVerifyAndRebuildHandler,
  type VerifyAndRebuildContext,
} from './micloudBackup/verifyAndRebuild';

export class MiCloudBackupMock implements DemoEndpointHandler {
  private accounts: MockAccount[] = [];
  private tasks: MockTask[] = [];
  private runs: Array<Record<string, unknown>> = [];
  private runHistoryLimit: 30 | 50 | 100 = 30;
  private failedByTask = new Map<string, Array<Record<string, unknown>>>();
  private dirs = new Set<string>();
  private nonEmptyDirs = new Set<string>();
  private seq = 4;
  private readonly authHandler = new MiCloudBackupAuthHandler();
  private readonly verifyAndRebuildHandler: MiCloudBackupVerifyAndRebuildHandler;

  get passwordFlows() {
    return this.authHandler.passwordFlows;
  }

  constructor(
    private readonly onNotify?: (payload: Record<string, unknown>) => void,
    rebuildEntries: readonly RebuildEntry[] = REBUILD_ENTRY_FIXTURE,
    private readonly onRemoveNotice?: (id: string) => void,
  ) {
    this.verifyAndRebuildHandler = new MiCloudBackupVerifyAndRebuildHandler(rebuildEntries);
    this.reset();
  }

  private allocateTaskId(): string {
    let candidate = `task_demo_${this.seq++}`;
    while (this.tasks.some((t) => t.id === candidate)) {
      candidate = `task_demo_${this.seq++}`;
    }
    return candidate;
  }

  private allocateRunId(): string {
    let candidate = `run_demo_${this.seq++}`;
    while (this.runs.some((r) => r.runId === candidate)) {
      candidate = `run_demo_${this.seq++}`;
    }
    return candidate;
  }

  private clearTaskRecords(taskId: string): void {
    this.failedByTask.delete(taskId);
    this.runs = this.runs.filter((run) => run.taskId !== taskId);
    const retainedRuns = new Set(this.runs.map((run) => run.runId));
    this.verifyAndRebuildHandler.clearTaskRecords(taskId, retainedRuns);
    this.onRemoveNotice?.(`micloudbackup:task:${taskId}:local-only`);
  }

  private buildVerifyAndRebuildContext(): VerifyAndRebuildContext {
    return {
      accounts: this.accounts,
      tasks: this.tasks,
      runs: this.runs,
      runHistoryLimit: this.runHistoryLimit,
      failedByTask: this.failedByTask,
      allocateRunId: () => this.allocateRunId(),
      saveTaskForRebuild: (req) => this.handleRequest(req, 'rebuild'),
      onNotify: this.onNotify,
    };
  }

  reset(): void {
    const now = Math.floor(Date.now() / 1000);
    this.seq = 4;
    this.runHistoryLimit = 30;
    this.authHandler.reset();
    this.verifyAndRebuildHandler.reset();
    const initial = createInitialMiCloudBackupState(now);
    this.dirs = initial.dirs;
    this.nonEmptyDirs = initial.nonEmptyDirs;
    this.accounts = initial.accounts;
    this.tasks = initial.tasks;
    this.failedByTask = initial.failedByTask;
    this.runs = initial.runs;
  }

  private formatAccount(acct: MockAccount): MockAccount {
    const hasRt = this.tasks.some(
      (t) => t.accountId === acct.accountId && t.enabled && t.realtimeEnabled,
    );
    const rtStatus =
      acct.status === 'auth_expired' && hasRt
        ? 'auth_expired'
        : hasRt
          ? 'connected'
          : 'disabled';
    const now = Math.floor(Date.now() / 1000);
    return {
      ...acct,
      realtimeStatus: rtStatus,
      realtimeLastEventAt: rtStatus === 'connected' ? now - 120 : null,
    };
  }

  async handle(req: DemoRequestContext): Promise<Response> {
    return this.handleRequest(req, 'normal');
  }

  private async handleRequest(req: DemoRequestContext, mode: 'normal' | 'rebuild'): Promise<Response> {
    const p = req.path;
    const m = req.method;

    const verifyRebuildResponse = await this.verifyAndRebuildHandler.handle(
      req,
      this.buildVerifyAndRebuildContext(),
    );
    if (verifyRebuildResponse) return verifyRebuildResponse;

    if (m === 'GET' && (p === '/api/state' || p === '/api/tasks')) {
      this.verifyAndRebuildHandler.advanceRebuild(this.buildVerifyAndRebuildContext());
    }

    if (m === 'GET' && p === '/api/state') {
      const active = this.tasks.find((t) => t.runtimeState === 'running');
      const accounts = this.accounts.map((acct) => this.formatAccount(acct));
      return jsonResponse({
        ok: true,
        defaultDataRoot: DEMO_DATA_ROOT,
        inPlaceRebuildAvailable: true,
        runHistoryLimit: this.runHistoryLimit,
        queue: {
          activeTaskId: active?.id ?? null,
          queuedTaskIds: this.tasks.filter((t) => t.runtimeState === 'queued').map((t) => t.id),
        },
        accounts,
        tasks: this.tasks.map((t) => decorateDemoTask(t, this.tasks)),
        recentRuns: this.runs.slice(0, this.runHistoryLimit),
      });
    }

    if (m === 'GET' && p === '/api/tasks') {
      const active = this.tasks.find((t) => t.runtimeState === 'running');
      const queued = this.tasks.filter((t) => t.runtimeState === 'queued').map((t) => t.id);
      return jsonResponse({
        ok: true,
        defaultDataRoot: DEMO_DATA_ROOT,
        inPlaceRebuildAvailable: true,
        queue: { activeTaskId: active?.id ?? null, queuedTaskIds: queued },
        tasks: this.tasks.map((t) => decorateDemoTask(t, this.tasks)),
      });
    }

    if (m === 'GET' && p === '/api/accounts') {
      return jsonResponse({
        ok: true,
        accounts: this.accounts.map((acct) => this.formatAccount(acct)),
      });
    }

    if (m === 'GET' && p === '/api/accounts/albums') {
      return jsonResponse({
        ok: true,
        cached: false,
        albums: [
          { albumId: '1', name: '相机', count: 1280, isShared: false, isSystem: true },
          { albumId: '2', name: '屏幕截图', count: 240, isShared: false, isSystem: true },
          { albumId: '20000000000000001', name: '屏幕录制', count: 2, isShared: false, isSystem: false },
          { albumId: '980000111222', name: '旅行共享', count: 38, isShared: true, isSystem: false },
          { albumId: '20000000000000002', name: '空相册示例', count: 0, isShared: false, isSystem: false },
        ],
        privateAlbum: { present: true, albumId: '1000', name: '私密相册', count: 12 },
      });
    }

    if (m === 'GET' && p === '/api/accounts/recorder-summary') {
      return jsonResponse({
        ok: true,
        cached: false,
        totalCount: 110,
        categories: [
          { category: 'recorder', label: '普通录音', count: 12 },
          { category: 'phonecall', label: '通话录音', count: 86 },
          { category: 'fm', label: 'FM 录音', count: 3 },
          { category: 'app', label: '应用录音', count: 9 },
        ],
      });
    }

    if (m === 'GET' && p === '/api/accounts/drive-folders') {
      const now = Math.floor(Date.now() / 1000);
      return jsonResponse({
        ok: true,
        cached: false,
        folders: [
          { folderId: 'drv_demo_work', name: '工作文档', modifyTime: now - 3600 },
          { folderId: 'drv_demo_books', name: '电子书', modifyTime: now - 86400 },
          { folderId: 'drv_demo_arch', name: '资料归档', modifyTime: now - 86400 * 7 },
        ],
        rootFileCount: 6,
        totalRootCount: 9,
      });
    }

    if (m === 'GET' && p === '/api/accounts/note-summary') {
      return jsonResponse({
        ok: true,
        cached: false,
        noteCount: 28,
        folderCount: 2,
        privateNoteCount: 6,
        todoCount: 15,
        folders: [
          { folderId: '0', name: '未分类', count: 23 },
          { folderId: '4', name: '工作', count: 5 },
        ],
      });
    }

    if (m === 'GET' && p === '/api/storage/dirs') {
      const parent = (req.searchParams.get('parent') || DEMO_DATA_ROOT).replace(/\/+$/, '');
      const prefix = `${parent}/`;
      const dirs = Array.from(this.dirs).filter((d) => {
        if (!d.startsWith(prefix)) return false;
        const rest = d.slice(prefix.length);
        return rest.length > 0 && !rest.includes('/');
      });
      return jsonResponse({ ok: true, root: DEMO_DATA_ROOT, parent, directories: dirs.sort() });
    }

    if (m === 'POST' && p === '/api/storage/mkdir') {
      const body = req.bodyJson<{ parent?: string; name?: string }>();
      const parent = (body.parent || DEMO_DATA_ROOT).replace(/\/+$/, '');
      const name = String(body.name || '').trim();
      if (!name || name.startsWith('.') || /[\\/]/.test(name)) {
        return errorResponse('目录名不合法', 400, { errorCode: 'INVALID_SUBFOLDER_NAME' });
      }
      const full = `${parent}/${name}`;
      this.dirs.add(full);
      return jsonResponse({
        ok: true,
        path: full,
        directories: Array.from(this.dirs).filter((d) => d.startsWith(`${parent}/`)),
      });
    }

    const authResponse = this.authHandler.handle(req, {
      accounts: this.accounts,
      nextSeq: () => this.seq++,
      formatAccount: (acct) => this.formatAccount(acct),
    });
    if (authResponse) return authResponse;

    if (m === 'POST' && p === '/api/accounts/refresh') {
      const body = req.bodyJson<{ accountId?: string }>();
      const acct = this.accounts.find((a) => a.accountId === body.accountId);
      if (!acct) return errorResponse('账号不存在', 404, { errorCode: 'ACCOUNT_NOT_FOUND' });
      acct.lastCheckAt = Math.floor(Date.now() / 1000);
      return jsonResponse({ ok: true, account: this.formatAccount(acct) });
    }

    if (m === 'POST' && p === '/api/accounts/delete') {
      const body = req.bodyJson<{ accountId?: string; deleteTasks?: boolean }>();
      this.accounts = this.accounts.filter((a) => a.accountId !== body.accountId);
      for (const task of this.tasks.filter((t) => t.accountId === body.accountId)) {
        this.clearTaskRecords(task.id);
      }
      if (body.deleteTasks !== false) {
        this.tasks = this.tasks.filter((t) => t.accountId !== body.accountId);
      } else {
        this.tasks = this.tasks.map((t) =>
          t.accountId === body.accountId
            ? {
                ...t,
                enabled: false,
                rebuildPending: false,
                runtimeState: 'idle',
                progress: null,
                syncedCount: 0,
                failedCount: 0,
                lastVerifySummary: null,
              }
            : t,
        );
      }
      return jsonResponse({ ok: true, deleted: true, deletedTaskIds: [] });
    }

    if (m === 'POST' && p === '/api/tasks/save') {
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
      const acct = this.accounts.find((a) => a.accountId === accountId);
      const id = (typeof body.id === 'string' ? body.id.trim() : '') || this.allocateTaskId();
      const idx = this.tasks.findIndex((t) => t.id === id);
      const prevTask = idx >= 0 ? this.tasks[idx] : null;
      if (prevTask && prevTask.taskType !== taskType) {
        return errorResponse('编辑已有备份任务时不支持更换任务类型', 400, { errorCode: 'TASK_TYPE_IMMUTABLE' });
      }
      if (
        prevTask &&
        prevTask.accountId !== accountId &&
        this.accounts.some((a) => a.accountId === prevTask.accountId)
      ) {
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
          const intraErr = checkDemoIntraTaskPrivateConflict(taskType, targetDir, res.effectivePath);
          if (intraErr) return errorResponse(intraErr, 400, { errorCode: 'PRIVATE_DIR_CONFLICT' });
          privateEffectivePath = res.effectivePath;
        }
      }
      if (isGallery && !selectedAlbums.length && !selectedShared.length && !includePrivate) {
        return errorResponse('请至少选择一个相册或启用私密相册备份', 400, { errorCode: 'TASK_NO_ALBUMS' });
      }

      const samePath = (a: string, b: string) => normalizeDemoPathKey(a) === normalizeDemoPathKey(b);
      const targetChanged = !prevTask || prevTask.accountId !== accountId || !samePath(targetDir, prevTask.targetDir);
      const privChanged =
        includePrivate !== wasPrivate ||
        (includePrivate && !samePath(privateEffectivePath, prevTask?.privateEffectivePath || ''));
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
          scopeChanged =
            differ(selectedCats, prevTask.selectedCategories) || preset !== (prevTask.dirPreset || 'category_ym');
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
      const conflict = findDemoDirConflict(this.tasks, idx >= 0 ? id : '', targetDir, privateEffectivePath);
      if (conflict) {
        return errorResponse(
          `目标目录或私密目录与任务「${conflict.name}」存在路径重叠，所有备份任务均须使用互不嵌套的独立目录`,
          409,
          { errorCode: 'TASK_DIR_CONFLICT' },
        );
      }
      if (mode === 'normal' && targetChanged && this.nonEmptyDirs.has(normalizeDemoPathKey(targetDir))) {
        return errorResponse('目标目录非空，新建任务或更改目录时须选择空目录或尚未创建的目录', 409, {
          errorCode: 'TASK_DIR_NOT_EMPTY',
        });
      }
      if (
        mode === 'normal' &&
        includePrivate &&
        privChanged &&
        this.nonEmptyDirs.has(normalizeDemoPathKey(privateEffectivePath))
      ) {
        return errorResponse(`私密${isNote ? '笔记' : '相册'}目录非空，须选择空目录或尚未创建的目录`, 409, {
          errorCode: 'TASK_DIR_NOT_EMPTY',
        });
      }

      if (mode === 'rebuild') {
        if (![targetDir, privateEffectivePath].some((path) => path && this.nonEmptyDirs.has(normalizeDemoPathKey(path)))) {
          return errorResponse('目录为空，请直接创建普通任务', 409, { errorCode: 'REBUILD_UNSUPPORTED' });
        }
      }
      const prevFilter = prevTask?.mediaFilter || 'all';
      const cursorReset = Boolean(isGallery && prevTask && prevFilter !== 'all' && prevFilter !== mediaFilter);
      const task: MockTask = {
        id,
        name: String(
          body.name ||
            (isGallery
              ? '未命名任务'
              : isRecorder
                ? '未命名录音任务'
                : isDrive
                  ? '未命名云盘任务'
                  : `未命名${taskType}任务`),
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
      if (idx >= 0) this.tasks[idx] = { ...this.tasks[idx], ...task };
      else this.tasks.push(task);
      return jsonResponse({ ok: true, task: decorateDemoTask(task, this.tasks), privateEffectivePath, cursorReset });
    }

    if (m === 'POST' && p === '/api/tasks/delete') {
      const body = req.bodyJson<{ taskId?: string }>();
      this.tasks = this.tasks.filter((t) => t.id !== body.taskId);
      if (body.taskId) {
        this.clearTaskRecords(body.taskId);
      }
      return jsonResponse({ ok: true, deleted: true });
    }

    if (m === 'POST' && (p === '/api/tasks/run' || p === '/api/tasks/retry-failed')) {
      const body = req.bodyJson<{ taskId?: string; retryFailedOnly?: boolean }>();
      const task = this.tasks.find((t) => t.id === body.taskId);
      if (!task) return errorResponse('任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
      const runConflict = findDemoDirConflict(
        this.tasks,
        task.id,
        task.targetDir,
        task.includePrivateAlbum || task.includePrivateNotes ? task.privateEffectivePath : '',
      );
      if (runConflict) {
        return errorResponse(
          `目标目录或私密目录与任务「${runConflict.name}」存在路径重叠，请先调整为独立目录后再运行`,
          409,
          { errorCode: 'TASK_DIR_CONFLICT' },
        );
      }
      if (task.rebuildPending) {
        if (p === '/api/tasks/retry-failed' && body.retryFailedOnly === true) {
          return jsonResponse({
            ok: true,
            queued: false,
            skipped: true,
            rebuildPending: true,
            reason: 'rebuild_pending',
            taskId: task.id,
            mode: 'retry_failed',
          });
        }
        if (task.runtimeState === 'running') {
          return jsonResponse({ ok: true, queued: false, alreadyRunning: true, taskId: task.id });
        }
        if (task.runtimeState === 'queued') {
          return jsonResponse({
            ok: true,
            queued: false,
            alreadyQueued: true,
            queuedMode: 'rebuild_sync',
            taskId: task.id,
          });
        }
        this.verifyAndRebuildHandler.queueRebuild(task, { mode: 'rebuild_sync', polls: 0 });
        return jsonResponse({ ok: true, queued: true, taskId: task.id, mode: 'rebuild_sync' });
      }
      const now = Math.floor(Date.now() / 1000);
      task.lastRunAt = now;
      task.lastRunStatus = 'succeeded';
      let retried = 0;
      if (p === '/api/tasks/retry-failed') {
        const previous = this.failedByTask.get(task.id) ?? [];
        const conflicts = previous.filter((item) => item.isRebuildConflict);
        retried = previous.length - conflicts.length;
        this.failedByTask.set(task.id, conflicts);
        task.failedCount = conflicts.length;
        task.lastRunMessage = '普通失败项重试完成';
      } else {
        task.syncedCount += 3;
        task.lastRunMessage = '备份完成：新增 3，跳过 12';
      }
      this.runs.unshift({
        runId: this.allocateRunId(),
        taskId: task.id,
        accountId: task.accountId,
        taskName: task.name,
        triggerType: p.includes('retry') ? 'retry' : 'manual',
        status: 'succeeded',
        startedAt: now - 5,
        finishedAt: now,
        downloadedCount: p.includes('retry') ? retried : 3,
        skippedCount: p.includes('retry') ? 0 : 12,
        failedCount: 0,
        bytesTransferred: 18 * 1024 * 1024,
        message: task.lastRunMessage,
      });
      if (this.runs.length > this.runHistoryLimit) {
        this.runs.length = this.runHistoryLimit;
      }
      return jsonResponse({
        ok: true,
        queued: true,
        taskId: task.id,
        mode: p === '/api/tasks/retry-failed' ? 'retry_failed' : 'sync',
      });
    }

    if (m === 'POST' && p === '/api/tasks/stop') {
      const { taskId } = req.bodyJson<{ taskId?: string }>();
      const task = this.tasks.find((t) => t.id === taskId);
      if (task && this.verifyAndRebuildHandler.cancelRebuild(task.id)) {
        task.runtimeState = 'idle';
        task.progress = null;
        task.lastRunStatus = 'cancelled';
        task.lastRunMessage = '已停止任务，已完成的文件将保留';
      }
      return jsonResponse({ ok: true, stopped: true });
    }

    if (m === 'GET' && p === '/api/tasks/failed') {
      const taskId = req.searchParams.get('taskId') || '';
      const rawOffset = (req.searchParams.get('offset') ?? '0').trim();
      const offset = Number(rawOffset);
      if (!/^[+-]?\d+$/.test(rawOffset) || !Number.isInteger(offset) || offset < 0 || offset > 2 ** 31 - 1) {
        return errorResponse('失败项页码参数无效', 400, { errorCode: 'INVALID_REQUEST' });
      }
      if (!this.tasks.some((t) => t.id === taskId)) return errorResponse('任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
      const failures = this.failedByTask.get(taskId) || [];
      const conflictCount = failures.filter((item) => item.isRebuildConflict).length;
      const items = [...failures]
        .sort(
          (a, b) =>
            Number(!!b.isRebuildConflict) - Number(!!a.isRebuildConflict) ||
            Number(b.updatedAt) - Number(a.updatedAt) ||
            (String(a.itemId) < String(b.itemId) ? -1 : String(a.itemId) > String(b.itemId) ? 1 : 0),
        )
        .slice(offset, offset + 200)
        .map((item) => ({ isRebuildConflict: false, ...item }));
      const next = offset + items.length;
      return jsonResponse({
        ok: true,
        taskId,
        conflictCount,
        ordinaryCount: failures.length - conflictCount,
        items,
        offset,
        nextOffset: items.length && next < failures.length ? next : null,
      });
    }

    if (m === 'POST' && p === '/api/tasks/clear-failed') {
      const body = req.bodyJson<{ taskId?: string }>();
      const failures = this.failedByTask.get(body.taskId ?? '') ?? [];
      const conflicts = failures.filter((item) => item.isRebuildConflict);
      const cleared = failures.length - conflicts.length;
      if (body.taskId) {
        this.failedByTask.set(body.taskId, conflicts);
        const task = this.tasks.find((t) => t.id === body.taskId);
        if (task) task.failedCount = conflicts.length;
      }
      return jsonResponse({ ok: true, cleared });
    }

    if (m === 'GET' && p === '/api/runs') {
      const taskId = (req.searchParams.get('taskId') || '').trim();
      const rawLimit = (req.searchParams.get('limit') || '').trim();
      const limit = /^[-+]?\d+$/.test(rawLimit)
        ? Math.max(1, Math.min(Number(rawLimit), 200))
        : this.runHistoryLimit;
      return jsonResponse({
        ok: true,
        runs: (taskId ? this.runs.filter((run) => run.taskId === taskId) : this.runs).slice(0, limit),
        runHistoryLimit: this.runHistoryLimit,
      });
    }

    if (m === 'POST' && p === '/api/runs/settings') {
      const body = req.bodyJson<{ limit?: unknown }>();
      const raw = body.limit;
      if (typeof raw !== 'number' || (raw !== 30 && raw !== 50 && raw !== 100)) {
        return errorResponse('运行记录保留条数仅支持 30、50 或 100', 400, {
          errorCode: 'INVALID_RUN_HISTORY_LIMIT',
        });
      }
      this.runHistoryLimit = raw;
      const deletedCount = Math.max(0, this.runs.length - raw);
      if (this.runs.length > raw) {
        this.runs.length = raw;
      }
      return jsonResponse({
        ok: true,
        runHistoryLimit: this.runHistoryLimit,
        deletedCount,
        recentRuns: this.runs.slice(0, this.runHistoryLimit),
      });
    }

    return errorResponse(`Unsupported micloudbackup endpoint: ${m} ${p}`, 404);
  }
}
