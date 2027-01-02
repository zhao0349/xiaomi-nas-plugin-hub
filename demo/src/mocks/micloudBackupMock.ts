import {
  dispatchRoutes,
  errorResponse,
  handleDirectoryMkdir,
  jsonResponse,
  okResponse,
  type DemoEndpointHandler,
  type DemoRequestContext,
  type DemoRouteMap,
} from './types';

interface MockAccount {
  accountId: string;
  maskedUserId: string;
  nickname: string;
  status: string;
  loginMethod: string;
  quotaUsedBytes: number;
  quotaTotalBytes: number;
  quotaLevel: string;
  quotaStatus: string;
  e2eeStatus: string;
  e2eeUnlocked: boolean;
  maxAppKeyVersion: string | null;
  localMaxAppKeyVersion: string | null;
  lastCheckAt: number;
  lastError: string;
}

interface MockTask {
  id: string;
  name: string;
  accountId: string;
  accountLabel: string;
  taskType: 'gallery' | 'recorder' | 'drive' | 'note' | 'contact' | 'sms' | 'calllog';
  targetDir: string;
  selectedAlbumIds: string[];
  selectedSharedAlbumIds: string[];
  selectedCategories: Array<'recorder' | 'phonecall' | 'fm' | 'app'>;
  driveScope: 'all' | 'selected';
  selectedDriveFolderIds: string[];
  includeDriveRootFiles: boolean;
  driveSyncMode: 'smart' | 'append_only' | 'strict';
  includePrivateAlbum: boolean;
  privateParentPath: string;
  privateFolderName: string;
  privateHideDot: boolean;
  privateEffectivePath: string;
  dirPreset: string;
  mediaFilter: 'all' | 'image' | 'video';
  xmpSidecar: boolean;
  metadataSidecar: boolean;
  audioTagBackfillMp3: boolean;
  schedule: 'manual' | '1h' | '6h' | '12h' | '24h' | 'daily';
  dailyTime: string;
  speedLimitKBps: number;
  exifBackfillJpeg: boolean;
  realtimeEnabled: boolean;
  enabled: boolean;
  syncedCount: number;
  failedCount: number;
  lastVerifySummary: Record<string, unknown> | null;
  lastRunAt: number | null;
  lastRunStatus: string;
  lastRunMessage: string;
  runtimeState: 'idle' | 'queued' | 'running';
  progress: null;
  blockedCode: string;
  blockedReason: string;
}

const DEMO_DATA_ROOT = '/nas/pool0/u10001/data';
const DEMO_QR_SVG =
  'data:image/svg+xml;base64,' +
  btoa(
    '<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160" viewBox="0 0 160 160">' +
      '<rect width="160" height="160" fill="#fff"/>' +
      '<rect x="16" y="16" width="40" height="40" fill="none" stroke="#111" stroke-width="8"/>' +
      '<rect x="104" y="16" width="40" height="40" fill="none" stroke="#111" stroke-width="8"/>' +
      '<rect x="16" y="104" width="40" height="40" fill="none" stroke="#111" stroke-width="8"/>' +
      '<rect x="72" y="72" width="16" height="16" fill="#ff6900"/>' +
      '</svg>',
  );
const DEMO_CAPTCHA_SVG =
  'data:image/svg+xml;base64,' +
  btoa(
    '<svg xmlns="http://www.w3.org/2000/svg" width="128" height="44" viewBox="0 0 128 44">' +
      '<rect width="128" height="44" rx="6" fill="#eef2f5"/>' +
      '<text x="64" y="30" font-size="22" font-family="monospace" text-anchor="middle" fill="#203040">DEMO</text>' +
      '</svg>',
  );

function buildDefaultTask(partial: Partial<MockTask> & Pick<MockTask, 'id' | 'name' | 'accountId' | 'accountLabel' | 'taskType' | 'targetDir'>): MockTask {
  return {
    selectedAlbumIds: [],
    selectedSharedAlbumIds: [],
    selectedCategories: [],
    driveScope: 'all',
    selectedDriveFolderIds: [],
    includeDriveRootFiles: false,
    driveSyncMode: 'smart',
    includePrivateAlbum: false,
    privateParentPath: '',
    privateFolderName: '',
    privateHideDot: true,
    privateEffectivePath: '',
    dirPreset: partial.taskType === 'recorder' ? 'category_ym' : 'album_flat',
    mediaFilter: 'all',
    xmpSidecar: false,
    metadataSidecar: false,
    audioTagBackfillMp3: false,
    schedule: 'daily',
    dailyTime: '03:00',
    speedLimitKBps: 0,
    exifBackfillJpeg: false,
    realtimeEnabled: false,
    enabled: true,
    syncedCount: 0,
    failedCount: 0,
    lastVerifySummary: null,
    lastRunAt: null,
    lastRunStatus: 'idle',
    lastRunMessage: '',
    runtimeState: 'idle',
    progress: null,
    blockedCode: '',
    blockedReason: '',
    ...partial,
  };
}

export class MiCloudBackupMock implements DemoEndpointHandler {
  private accounts: MockAccount[] = [];
  private tasks: MockTask[] = [];
  private runs: Array<Record<string, unknown>> = [];
  private runHistoryLimit: 30 | 50 | 100 = 30;
  private failedByTask = new Map<string, Array<Record<string, unknown>>>();
  private verifyReports = new Map<string, Record<string, unknown>>();
  private dirs: string[] = [];
  private seq = 4;

  constructor(
    private readonly onNotify?: (payload: Record<string, unknown>) => void,
    _rebuildEntries?: readonly unknown[],
    private readonly onRemoveNotice?: (id: string) => void,
  ) {
    this.reset();
  }

  reset(): void {
    const now = Math.floor(Date.now() / 1000);
    this.seq = 4;
    this.runHistoryLimit = 30;
    this.verifyReports.clear();
    this.dirs = [
      `${DEMO_DATA_ROOT}/小米云相册`,
      `${DEMO_DATA_ROOT}/小米云相册/备用`,
      `${DEMO_DATA_ROOT}/小米云录音`,
      `${DEMO_DATA_ROOT}/小米云盘`,
      `${DEMO_DATA_ROOT}/我的照片`,
    ];
    this.accounts = [
      {
        accountId: 'mi_demo_main',
        maskedUserId: '***1001',
        nickname: '主力小米账号（演示）',
        status: 'ok',
        loginMethod: 'qr',
        quotaUsedBytes: Math.round(18.5 * 1024 ** 3),
        quotaTotalBytes: 50 * 1024 ** 3,
        quotaLevel: 'FirstLevel',
        quotaStatus: 'none',
        e2eeStatus: 'open',
        e2eeUnlocked: true,
        maxAppKeyVersion: '1000000000000001',
        localMaxAppKeyVersion: '1000000000000001',
        lastCheckAt: now - 300,
        lastError: '',
      },
      {
        accountId: 'mi_demo_family',
        maskedUserId: '***3310',
        nickname: '家庭备用账号（演示）',
        status: 'ok',
        loginMethod: 'password',
        quotaUsedBytes: Math.round(12.3 * 1024 ** 3),
        quotaTotalBytes: 50 * 1024 ** 3,
        quotaLevel: 'FirstLevel',
        quotaStatus: 'none',
        e2eeStatus: 'open',
        e2eeUnlocked: false,
        maxAppKeyVersion: '1000000000000001',
        localMaxAppKeyVersion: null,
        lastCheckAt: now - 900,
        lastError: '',
      },
    ];
    this.tasks = [
      buildDefaultTask({
        id: 'task_demo_1',
        name: '主力相册每日备份',
        accountId: 'mi_demo_main',
        accountLabel: '主力小米账号（演示）',
        taskType: 'gallery',
        targetDir: `${DEMO_DATA_ROOT}/小米云相册`,
        selectedAlbumIds: ['1', '2'],
        includePrivateAlbum: true,
        privateParentPath: `${DEMO_DATA_ROOT}/小米云相册`,
        privateFolderName: '私密归档',
        privateEffectivePath: `${DEMO_DATA_ROOT}/小米云相册/.私密归档`,
        syncedCount: 1520,
        failedCount: 1,
        lastRunAt: now - 3600 * 5,
        lastRunStatus: 'partial',
        lastRunMessage: '备份完成（部分失败）：新增 12，跳过 1508，失败 1',
      }),
      buildDefaultTask({
        id: 'task_demo_2',
        name: '主力云录音每日备份',
        accountId: 'mi_demo_main',
        accountLabel: '主力小米账号（演示）',
        taskType: 'recorder',
        targetDir: `${DEMO_DATA_ROOT}/小米云录音`,
        selectedCategories: ['recorder', 'phonecall', 'fm', 'app'],
        dailyTime: '04:00',
        syncedCount: 110,
        lastRunAt: now - 3600 * 4,
        lastRunStatus: 'succeeded',
        lastRunMessage: '备份完成：新增 2，跳过 108',
      }),
      buildDefaultTask({
        id: 'task_demo_3',
        name: '主力云盘文档归档',
        accountId: 'mi_demo_main',
        accountLabel: '主力小米账号（演示）',
        taskType: 'drive',
        targetDir: `${DEMO_DATA_ROOT}/小米云盘`,
        dirPreset: 'flat',
        dailyTime: '05:00',
        syncedCount: 48,
        lastRunAt: now - 3600 * 3,
        lastRunStatus: 'succeeded',
        lastRunMessage: '备份完成：新增 1，跳过 47',
      }),
    ];
    this.failedByTask = new Map([
      [
        'task_demo_1',
        [
          {
            itemId: 'fail_demo_1',
            fileName: 'VID_20260401_193000.mp4',
            albumName: '相机',
            error: '云端临时限流，建议稍后重试',
            retryCount: 1,
            updatedAt: now - 3600 * 5,
            isRebuildConflict: false,
          },
        ],
      ],
    ]);
    this.runs = [
      {
        runId: 'run_demo_1',
        taskId: 'task_demo_1',
        accountId: 'mi_demo_main',
        taskName: '主力相册每日备份',
        triggerType: 'scheduled',
        status: 'partial',
        startedAt: now - 3600 * 5 - 120,
        finishedAt: now - 3600 * 5,
        downloadedCount: 12,
        skippedCount: 1508,
        failedCount: 1,
        bytesTransferred: 96 * 1024 * 1024,
        message: '备份完成（部分失败）：新增 12，跳过 1508，失败 1',
      },
      {
        runId: 'run_demo_2',
        taskId: 'task_demo_2',
        accountId: 'mi_demo_main',
        taskName: '主力云录音每日备份',
        triggerType: 'scheduled',
        status: 'succeeded',
        startedAt: now - 3600 * 4 - 30,
        finishedAt: now - 3600 * 4,
        downloadedCount: 2,
        skippedCount: 108,
        failedCount: 0,
        bytesTransferred: 14 * 1024 * 1024,
        message: '备份完成：新增 2，跳过 108',
      },
    ];
  }

  private addDemoAccount(method: string, nickname: string): MockAccount {
    const id = `mi_demo_${this.seq++}`;
    const acct: MockAccount = {
      accountId: id,
      maskedUserId: `***${4000 + this.seq}`,
      nickname,
      status: 'ok',
      loginMethod: method,
      quotaUsedBytes: 8 * 1024 ** 3,
      quotaTotalBytes: 50 * 1024 ** 3,
      quotaLevel: 'FirstLevel',
      quotaStatus: 'none',
      e2eeStatus: 'open',
      e2eeUnlocked: true,
      maxAppKeyVersion: '1000000000000001',
      localMaxAppKeyVersion: '1000000000000001',
      lastCheckAt: Math.floor(Date.now() / 1000),
      lastError: '',
    };
    this.accounts.push(acct);
    return acct;
  }

  private readonly routes: DemoRouteMap = {
    'GET /api/state': () =>
      okResponse({
        defaultDataRoot: DEMO_DATA_ROOT,
        inPlaceRebuildAvailable: true,
        runHistoryLimit: this.runHistoryLimit,
        queue: { activeTaskId: null, queuedTaskIds: [] },
        accounts: this.accounts,
        tasks: this.tasks,
        recentRuns: this.runs.slice(0, this.runHistoryLimit),
      }),

    'GET /api/tasks': () =>
      okResponse({
        defaultDataRoot: DEMO_DATA_ROOT,
        inPlaceRebuildAvailable: true,
        queue: { activeTaskId: null, queuedTaskIds: [] },
        tasks: this.tasks,
      }),

    'GET /api/accounts': () => okResponse({ accounts: this.accounts }),

    'GET /api/accounts/albums': () =>
      okResponse({
        cached: false,
        albums: [
          { albumId: '1', name: '相机', count: 1280, isShared: false, isSystem: true },
          { albumId: '2', name: '屏幕截图', count: 240, isShared: false, isSystem: true },
          { albumId: '980000111222', name: '旅行共享', count: 38, isShared: true, isSystem: false },
        ],
        privateAlbum: { present: true, albumId: '1000', name: '私密相册', count: 12 },
      }),

    'GET /api/accounts/recorder-summary': () =>
      okResponse({
        cached: false,
        totalCount: 110,
        categories: [
          { category: 'recorder', label: '普通录音', count: 12 },
          { category: 'phonecall', label: '通话录音', count: 86 },
          { category: 'fm', label: 'FM 录音', count: 3 },
          { category: 'app', label: '应用录音', count: 9 },
        ],
      }),

    'GET /api/accounts/drive-folders': () => {
      const now = Math.floor(Date.now() / 1000);
      return okResponse({
        cached: false,
        folders: [
          { folderId: 'drv_demo_work', name: '工作文档', modifyTime: now - 3600 },
          { folderId: 'drv_demo_books', name: '电子书', modifyTime: now - 86400 },
        ],
        rootFileCount: 6,
        totalRootCount: 8,
      });
    },

    'GET /api/accounts/note-summary': () =>
      okResponse({
        cached: false,
        noteCount: 28,
        folderCount: 2,
        privateNoteCount: 6,
        todoCount: 15,
        folders: [
          { folderId: '0', name: '未分类', count: 23 },
          { folderId: '4', name: '工作', count: 5 },
        ],
      }),

    'GET /api/storage/dirs': (req) => {
      const parent = (req.searchParams.get('parent') || DEMO_DATA_ROOT).replace(/\/+$/, '');
      const prefix = `${parent}/`;
      const directories = this.dirs
        .filter((d) => d.startsWith(prefix) && !d.slice(prefix.length).includes('/'))
        .sort();
      return okResponse({ root: DEMO_DATA_ROOT, parent, directories });
    },

    'POST /api/storage/mkdir': (req) => handleDirectoryMkdir(req, this.dirs, DEMO_DATA_ROOT),

    'POST /api/accounts/login-qr/start': () =>
      okResponse({ flowId: `qr_demo_${this.seq++}`, qrImageDataUrl: DEMO_QR_SVG, expiresInSec: 180 }),

    'GET /api/accounts/login-qr/status': () => {
      const account = this.accounts[0] ?? this.addDemoAccount('qr', '扫码登录账号（演示）');
      return okResponse({ status: 'succeeded', account });
    },

    'POST /api/accounts/login-qr/cancel': () => okResponse({ cancelled: true }),

    'POST /api/accounts/login-password/start': (req) => {
      const body = req.bodyJson<{ account?: string; password?: string }>();
      if (!String(body.account || '').trim() || !String(body.password || '').trim()) {
        return errorResponse('请输入小米账号和密码', 400, { errorCode: 'INVALID_CREDENTIALS' });
      }
      const account = this.addDemoAccount('password', `${String(body.account).trim()}（演示）`);
      return okResponse({ status: 'succeeded', account });
    },

    'POST /api/accounts/import-credentials': () => {
      const account = this.addDemoAccount('import', '导入凭据账号（演示）');
      return okResponse({ status: 'succeeded', account });
    },

    'POST /api/accounts/login-password/captcha-refresh': (req) => {
      const body = req.bodyJson<{ flowId?: string }>();
      return okResponse({ status: 'captcha_required', flowId: body.flowId || 'pwd_demo', captchaImageDataUrl: DEMO_CAPTCHA_SVG });
    },

    'POST /api/accounts/login-password/twofa-select': (req) => {
      const body = req.bodyJson<{ flowId?: string; channel?: string }>();
      return okResponse({
        status: 'twofa_required',
        flowId: body.flowId || 'pwd_demo',
        channel: body.channel || 'phone',
        challengeSent: true,
      });
    },

    'GET /api/accounts/login-password/twofa-status': () =>
      okResponse({ status: 'succeeded', account: this.accounts[0] }),

    'POST /api/accounts/login-password/verify': () =>
      okResponse({ status: 'succeeded', account: this.accounts[0] }),

    'POST /api/accounts/login-password/cancel': () => okResponse({ cancelled: true }),

    'POST /api/accounts/refresh': (req) => {
      const body = req.bodyJson<{ accountId?: string }>();
      const account = this.accounts.find((a) => a.accountId === body.accountId) ?? this.accounts[0];
      if (!account) return errorResponse('账号不存在', 404, { errorCode: 'ACCOUNT_NOT_FOUND' });
      account.lastCheckAt = Math.floor(Date.now() / 1000);
      return okResponse({ account });
    },

    'POST /api/accounts/delete': (req) => {
      const body = req.bodyJson<{ accountId?: string }>();
      this.accounts = this.accounts.filter((a) => a.accountId !== body.accountId);
      this.tasks = this.tasks.filter((t) => t.accountId !== body.accountId);
      return okResponse({ deleted: true });
    },

    'POST /api/accounts/e2ee/push': () => okResponse({ pushed: true }),

    'POST /api/accounts/e2ee/unlock': (req) => {
      const body = req.bodyJson<{ accountId?: string }>();
      const account = this.accounts.find((a) => a.accountId === body.accountId);
      if (!account) return errorResponse('账号不存在', 404, { errorCode: 'ACCOUNT_NOT_FOUND' });
      account.e2eeUnlocked = true;
      account.localMaxAppKeyVersion = account.maxAppKeyVersion;
      return okResponse({ account });
    },

    'POST /api/tasks/save': (req) => {
      const body = req.bodyJson<Partial<MockTask>>();
      const targetDir = String(body.targetDir || '').trim().replace(/\/+$/, '');
      if (!targetDir) {
        return errorResponse('请选择备份目标目录', 400, { errorCode: 'INVALID_TARGET_DIR' });
      }
      const conflict = this.tasks.find((t) => t.id !== body.id && t.targetDir === targetDir);
      if (conflict) {
        return errorResponse(
          `目标目录与任务「${conflict.name}」冲突，请更换为独立目录`,
          409,
          { errorCode: 'TASK_DIR_CONFLICT' },
        );
      }
      const account = this.accounts.find((a) => a.accountId === body.accountId) ?? this.accounts[0];
      const existing = body.id ? this.tasks.find((t) => t.id === body.id) : undefined;
      if (existing) {
        Object.assign(existing, body, { targetDir, accountLabel: account?.nickname ?? existing.accountLabel });
        return okResponse({ task: existing });
      }
      const created = buildDefaultTask({
        ...body,
        id: `task_demo_${this.seq++}`,
        name: String(body.name || '新建备份任务').trim(),
        accountId: account?.accountId ?? 'mi_demo_main',
        accountLabel: account?.nickname ?? '主力小米账号（演示）',
        taskType: body.taskType ?? 'gallery',
        targetDir,
      });
      this.tasks.push(created);
      if (!this.dirs.includes(targetDir)) this.dirs.push(targetDir);
      return okResponse({ task: created });
    },

    'POST /api/tasks/delete': (req) => {
      const body = req.bodyJson<{ taskId?: string }>();
      this.tasks = this.tasks.filter((t) => t.id !== body.taskId);
      if (body.taskId) {
        this.failedByTask.delete(body.taskId);
        this.verifyReports.delete(body.taskId);
        this.onRemoveNotice?.(`micloudbackup:task:${body.taskId}:local-only`);
      }
      return okResponse({ deleted: true });
    },

    'POST /api/tasks/run': (req) => this.handleTaskRun(req, false),
    'POST /api/tasks/retry-failed': (req) => this.handleTaskRun(req, true),

    'POST /api/tasks/stop': () => okResponse({ stopped: true }),

    'POST /api/tasks/verify': (req) => {
      const body = req.bodyJson<{ taskId?: string; mode?: 'quick' | 'deep' }>();
      const task = this.tasks.find((t) => t.id === body.taskId);
      if (!task) return errorResponse('任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
      const now = Math.floor(Date.now() / 1000);
      const report = {
        taskId: task.id,
        mode: body.mode === 'deep' ? 'deep' : 'quick',
        status: 'succeeded',
        checkedAt: now,
        totalChecked: task.syncedCount || 1,
        okCount: Math.max(0, (task.syncedCount || 1) - 1),
        missingCount: 1,
        mismatchCount: 0,
        suspectedCorruptedCount: 0,
        unreadableCount: 0,
        prunedDeletedCount: 0,
        truncated: false,
        items: [
          {
            itemId: 'demo_miss_1',
            fileName: 'IMG_20261201_101500.jpg',
            relPath: '相机/IMG_20261201_101500.jpg',
            logicalPath: `${task.targetDir}/相机/IMG_20261201_101500.jpg`,
            status: 'missing',
            expectedSize: 4120000,
            actualSize: null,
            suspectedCorrupted: false,
            defaultAction: 'redownload',
          },
        ],
      };
      this.verifyReports.set(task.id, report);
      const { items: _items, ...summary } = report;
      void _items;
      task.lastVerifySummary = summary;
      return okResponse({ queued: true, taskId: task.id, mode: 'verify' });
    },

    'GET /api/tasks/verify-report': (req) => {
      const taskId = req.searchParams.get('taskId') || '';
      return okResponse({ taskId, report: this.verifyReports.get(taskId) ?? null });
    },

    'POST /api/tasks/repair': (req) => {
      const body = req.bodyJson<{ taskId?: string; actions?: unknown[] }>();
      const task = this.tasks.find((t) => t.id === body.taskId);
      if (!task) return errorResponse('任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
      if (!Array.isArray(body.actions) || body.actions.length === 0) {
        return errorResponse('请至少勾选一项要处理的文件', 400, { errorCode: 'REPAIR_NO_ACTIONS' });
      }
      this.verifyReports.delete(task.id);
      task.lastVerifySummary = null;
      return okResponse({ queued: true, taskId: task.id, mode: 'repair' });
    },

    'GET /api/tasks/failed': (req) => {
      const taskId = req.searchParams.get('taskId') || '';
      if (!this.tasks.some((t) => t.id === taskId)) {
        return errorResponse('任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
      }
      const items = this.failedByTask.get(taskId) ?? [];
      return okResponse({
        taskId,
        conflictCount: 0,
        ordinaryCount: items.length,
        items,
        offset: 0,
        nextOffset: null,
      });
    },

    'POST /api/tasks/clear-failed': (req) => {
      const body = req.bodyJson<{ taskId?: string }>();
      const cleared = (this.failedByTask.get(body.taskId ?? '') ?? []).length;
      if (body.taskId) {
        this.failedByTask.set(body.taskId, []);
        const task = this.tasks.find((t) => t.id === body.taskId);
        if (task) task.failedCount = 0;
      }
      return okResponse({ cleared });
    },

    'POST /api/tasks/rebuild/start': (req) => {
      const body = req.bodyJson<{ taskId?: string }>();
      const task = this.tasks.find((t) => t.id === body.taskId) ?? this.tasks[0];
      if (!task) return errorResponse('任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
      return okResponse({ queued: true, taskId: task.id, mode: 'rebuild_sync' });
    },

    'POST /api/tasks/resolve-conflicts': (req) => {
      const body = req.bodyJson<{ taskId?: string }>();
      return okResponse({ queued: true, taskId: body.taskId ?? '', mode: 'resolve_conflicts' });
    },

    'GET /api/tasks/rebuild-report': () =>
      new Response('演示目录/本地独有.txt\n', {
        status: 200,
        headers: {
          'Content-Type': 'text/plain; charset=utf-8',
          'Content-Disposition': 'attachment; filename="rebuild-local-only.txt"',
        },
      }),

    'GET /api/runs': (req) => {
      const taskId = (req.searchParams.get('taskId') || '').trim();
      const runs = (taskId ? this.runs.filter((r) => r.taskId === taskId) : this.runs).slice(0, this.runHistoryLimit);
      return okResponse({ runs, runHistoryLimit: this.runHistoryLimit });
    },

    'POST /api/runs/settings': (req) => {
      const body = req.bodyJson<{ limit?: unknown }>();
      if (body.limit !== 30 && body.limit !== 50 && body.limit !== 100) {
        return errorResponse('运行记录保留条数仅支持 30、50 或 100', 400, { errorCode: 'INVALID_RUN_HISTORY_LIMIT' });
      }
      this.runHistoryLimit = body.limit;
      return okResponse({
        runHistoryLimit: this.runHistoryLimit,
        deletedCount: 0,
        recentRuns: this.runs.slice(0, this.runHistoryLimit),
      });
    },
  };

  private handleTaskRun(req: DemoRequestContext, retryFailed: boolean): Response {
    const body = req.bodyJson<{ taskId?: string }>();
    const task = this.tasks.find((t) => t.id === body.taskId);
    if (!task) return errorResponse('任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
    const now = Math.floor(Date.now() / 1000);
    task.lastRunAt = now;
    task.lastRunStatus = 'succeeded';
    if (retryFailed) {
      this.failedByTask.set(task.id, []);
      task.failedCount = 0;
      task.lastRunMessage = '失败项重试完成';
    } else {
      task.syncedCount += 3;
      task.lastRunMessage = '备份完成：新增 3，跳过 12';
    }
    this.runs.unshift({
      runId: `run_demo_${this.seq++}`,
      taskId: task.id,
      accountId: task.accountId,
      taskName: task.name,
      triggerType: retryFailed ? 'retry' : 'manual',
      status: 'succeeded',
      startedAt: now - 5,
      finishedAt: now,
      downloadedCount: retryFailed ? 1 : 3,
      skippedCount: retryFailed ? 0 : 12,
      failedCount: 0,
      bytesTransferred: 18 * 1024 * 1024,
      message: task.lastRunMessage,
    });
    this.onNotify?.({
      id: `micloudbackup:task:${task.id}`,
      ownerPluginId: 'micloudbackup',
      ownerLabel: '小米云备份',
      title: `小米云备份：${task.name}`,
      status: 'succeeded',
      stage: '已完成',
      progressMode: 'determinate',
      percent: 100,
      detail: task.lastRunMessage,
    });
    return jsonResponse({ ok: true, queued: true, taskId: task.id, mode: retryFailed ? 'retry_failed' : 'sync' });
  }

  handle(req: DemoRequestContext): Response | Promise<Response> {
    return dispatchRoutes(req, this.routes, 'micloudbackup');
  }
}
