import { createPasswordRoutes, type PasswordFlow } from './xiaomiPasswordMock';
import { computeIntraTaskPrivateConflict, normalizeLogicalPath, pathsOverlap } from '../../../frontend/src/workbenches/micloudbackup/overlap';
import { parseTaskLimit } from '../../../frontend/src/workbenches/micloudbackup/types';
import type {
  MiCloudFailedItem, MiCloudRebuildDecision as Decision, MiCloudRunRecord,
  MiCloudTaskSummary as MockTask, MiCloudVerifyReport,
} from '../../../frontend/src/workbenches/micloudbackup/types';
import {
  dispatchRoutes,
  errorResponse,
  handleDirectoryMkdir,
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

interface RebuildEntry {
  relPath: string;
  status: 'identical' | 'cloud_only' | 'local_only' | 'different' | 'unknown' | 'type_conflict';
  allowedDecisions?: Decision[];
  reason?: string;
}

const REBUILD_ENTRIES: readonly RebuildEntry[] = [
  { relPath: '演示目录/已对应.txt', status: 'identical' },
  { relPath: '演示目录/云端新增.txt', status: 'cloud_only' },
  { relPath: '演示目录/本地独有.txt', status: 'local_only' },
  { relPath: '演示目录/版本不同.txt', status: 'different', allowedDecisions: ['keep_cloud', 'keep_local', 'keep_both'] },
  { relPath: '演示目录/无云端摘要.json', status: 'unknown', reason: '云端没有可验证的摘要' },
  { relPath: '演示目录/同名项目', status: 'type_conflict', reason: '本地目录与云端文件同名' },
];

const DEMO_DATA_ROOT = '/nas/pool0/u10001/data';
const NON_EMPTY_DIRS = ['小米云相册', '小米云录音', '小米云盘', '我的照片', '原位重建演示目录']
  .map(name => `${DEMO_DATA_ROOT}/${name}`);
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
  private qrFlows = new Map<string, { reloginAccountId?: string; polls: number }>();
  private readonly passwordFlows = new Map<string, PasswordFlow>();
  private tasks: MockTask[] = [];
  private runs: MiCloudRunRecord[] = [];
  private runHistoryLimit: 30 | 50 | 100 = 30;
  private failedByTask = new Map<string, MiCloudFailedItem[]>();
  private readonly jobs = new Map<string, { mode: 'rebuild_sync' } | { mode: 'resolve_conflicts'; actions: Map<string, Decision> }>();
  private readonly reports = new Map<string, string>();
  private verifyReports = new Map<string, MiCloudVerifyReport>();
  private dirs: string[] = [];
  private seq = 4;

  constructor(
    private readonly onNotify?: (payload: Record<string, unknown>) => void,
    private readonly rebuildEntries: readonly RebuildEntry[] = REBUILD_ENTRIES,
    private readonly onRemoveNotice?: (id: string) => void,
  ) {
    this.reset();
  }

  reset(): void {
    const now = Math.floor(Date.now() / 1000);
    this.seq = 4;
    this.qrFlows.clear();
    this.passwordFlows.clear();
    this.runHistoryLimit = 30;
    this.verifyReports.clear();
    this.jobs.clear();
    this.reports.clear();
    this.dirs = [...NON_EMPTY_DIRS, `${DEMO_DATA_ROOT}/小米云相册/备用`];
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
            albumId: '1', isShared: false,
            relPath: '相机/VID_20260401_193000.mp4',
            errorCode: 'BLOCK_DOWNLOAD_FAILED',
            errorMessage: '云端临时限流，建议稍后重试',
            attempts: 1,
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

  private accountSnapshot(account: MockAccount) {
    const enabled = this.tasks.some(t => t.accountId === account.accountId && t.enabled && t.realtimeEnabled);
    const realtimeStatus = !enabled ? 'disabled' : account.status === 'auth_expired' ? 'auth_expired' : 'connected';
    return { ...account, realtimeStatus, realtimeLastEventAt: realtimeStatus === 'connected' ? Math.floor(Date.now() / 1000) - 120 : null };
  }

  private loginAccount(method: 'qr' | 'password' | 'import', reloginAccountId?: string) {
    const existing = this.accounts.find((a) => a.accountId === reloginAccountId);
    if (existing) {
      Object.assign(existing, { loginMethod: method, status: 'ok', lastError: '', lastCheckAt: Math.floor(Date.now() / 1000) });
      return this.accountSnapshot(existing);
    }
    const id = `mi_demo_${this.seq++}`;
    const acct: MockAccount = {
      accountId: id,
      maskedUserId: `***${4000 + this.seq}`,
      nickname: { qr: '扫码登录账号（演示）', password: '密码登录账号（演示）', import: '导入凭据账号（演示）' }[method],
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
    return this.accountSnapshot(acct);
  }

  private readonly routes: DemoRouteMap = {
    'GET /api/state': () => this.taskSnapshot(true),
    'GET /api/tasks': () => this.taskSnapshot(false),

    'GET /api/accounts': () => okResponse({ accounts: this.accounts.map(a => this.accountSnapshot(a)) }),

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

    'POST /api/accounts/login-qr/start': (req) => {
      const { reloginAccountId } = req.bodyJson<{ reloginAccountId?: string }>();
      const flowId = `qr_demo_${this.seq++}`;
      this.qrFlows.set(flowId, { reloginAccountId, polls: 0 });
      return okResponse({
        flowId, status: 'waiting', qrDataUrl: DEMO_QR_SVG, timeoutSec: 300,
        loginUrl: `https://account.xiaomi.com/pass/serviceLogin?demo=${flowId}`,
      });
    },

    'GET /api/accounts/login-qr/status': (req) => {
      const flowId = req.searchParams.get('flowId') || '';
      const flow = this.qrFlows.get(flowId);
      if (!flow) return errorResponse('扫码会话不存在', 404, { errorCode: 'QR_FLOW_NOT_FOUND' });
      const status = ['waiting', 'scanned'][flow.polls++];
      if (status) return okResponse({ flowId, status, error: null, account: null });
      this.qrFlows.delete(flowId);
      return okResponse({ flowId, status: 'completed', error: null, account: this.loginAccount('qr', flow.reloginAccountId) });
    },

    'POST /api/accounts/login-qr/cancel': (req) => {
      this.qrFlows.delete(req.bodyJson<{ flowId: string }>().flowId);
      return okResponse({ cancelled: true });
    },

    ...createPasswordRoutes('/api/accounts/login-password', this.passwordFlows, id => this.loginAccount('password', id)),

    'POST /api/accounts/import-credentials': (req) => {
      const { reloginAccountId } = req.bodyJson<{ reloginAccountId?: string }>();
      return okResponse({ status: 'completed', account: this.loginAccount('import', reloginAccountId) });
    },

    'POST /api/accounts/refresh': (req) => {
      const body = req.bodyJson<{ accountId?: string }>();
      const account = this.accounts.find((a) => a.accountId === body.accountId);
      if (!account) return errorResponse('账号不存在', 404, { errorCode: 'ACCOUNT_NOT_FOUND' });
      account.lastCheckAt = Math.floor(Date.now() / 1000);
      return okResponse({ account: this.accountSnapshot(account) });
    },

    'POST /api/accounts/delete': (req) => {
      const { accountId, deleteTasks } = req.bodyJson<{ accountId: string; deleteTasks?: boolean }>();
      this.accounts = this.accounts.filter(a => a.accountId !== accountId);
      for (const task of this.tasks.filter(t => t.accountId === accountId)) {
        this.clearTaskRecords(task.id);
        if (deleteTasks !== false) this.tasks = this.tasks.filter(t => t !== task);
        else Object.assign(task, { enabled: false, rebuildPending: false, runtimeState: 'idle', progress: null,
          syncedCount: 0, failedCount: 0, lastVerifySummary: null });
      }
      return okResponse({ deleted: true });
    },

    'POST /api/accounts/e2ee/push': () => okResponse({ pushed: true }),

    'POST /api/accounts/e2ee/unlock': (req) => {
      const body = req.bodyJson<{ accountId?: string }>();
      const account = this.accounts.find((a) => a.accountId === body.accountId);
      if (!account) return errorResponse('账号不存在', 404, { errorCode: 'ACCOUNT_NOT_FOUND' });
      account.e2eeUnlocked = true;
      account.localMaxAppKeyVersion = account.maxAppKeyVersion;
      return okResponse({ account: this.accountSnapshot(account) });
    },

    'POST /api/tasks/save': (req) => this.saveTask(req, false),
    'POST /api/tasks/rebuild/start': (req) => this.saveTask(req, true),

    'POST /api/tasks/delete': (req) => {
      const { taskId } = req.bodyJson<{ taskId: string }>();
      this.tasks = this.tasks.filter(t => t.id !== taskId);
      this.clearTaskRecords(taskId);
      return okResponse({ deleted: true });
    },

    'POST /api/tasks/run': (req) => this.handleTaskRun(req, false),
    'POST /api/tasks/retry-failed': (req) => this.handleTaskRun(req, true),

    'POST /api/tasks/stop': (req) => {
      const { taskId } = req.bodyJson<{ taskId: string }>();
      const task = this.tasks.find(t => t.id === taskId);
      if (task && this.jobs.delete(taskId)) {
        task.runtimeState = 'idle';
        task.progress = null;
        task.lastRunStatus = 'cancelled';
        task.lastRunMessage = '已停止任务，已完成的文件将保留';
      }
      return okResponse({ stopped: true });
    },

    'POST /api/tasks/verify': (req) => {
      const body = req.bodyJson<{ taskId?: string; mode?: 'quick' | 'deep' }>();
      const task = this.tasks.find((t) => t.id === body.taskId);
      if (!task) return errorResponse('任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
      const now = Math.floor(Date.now() / 1000);
      const mode = body.mode === 'deep' ? 'deep' : 'quick';
      const missing = {
        itemId: 'demo_miss_1', albumId: '', isShared: false,
        fileName: 'IMG_20261201_101500.jpg', relPath: '相机/IMG_20261201_101500.jpg',
        logicalPath: `${task.targetDir}/相机/IMG_20261201_101500.jpg`, status: 'missing' as const,
        expectedSize: 4120000, actualSize: null, suspectedCorrupted: false, defaultAction: 'redownload' as const,
      };
      const items: MiCloudVerifyReport['items'] = [missing];
      if (task.taskType === 'gallery') {
        for (const damaged of [true, false]) {
          const fileName = damaged ? 'IMG_20261203_184022.jpg' : 'IMG_20261205_091100.jpg';
          items.push({
            ...missing, itemId: damaged ? 'demo_corrupt_1' : 'demo_edited_1',
            fileName, relPath: `相机/${fileName}`, logicalPath: `${task.targetDir}/相机/${fileName}`,
            status: mode === 'deep' ? 'sha1_mismatch' : 'size_mismatch', actualSize: damaged ? 65536 : 4150000,
            suspectedCorrupted: damaged, defaultAction: damaged ? 'overwrite' : 'skip',
          });
        }
      } else if (task.taskType === 'recorder') {
        items[0] = { ...missing, fileName: '会议.mp3', relPath: '录音/会议.mp3', logicalPath: `${task.targetDir}/录音/会议.mp3`,
          cloudDeleted: true, defaultAction: 'skip' };
      }
      this.saveVerification(task, {
        taskId: task.id, mode, status: 'succeeded', checkedAt: now, items,
        totalChecked: Math.max(task.syncedCount, items.length), prunedDeletedCount: 0, truncated: false,
      }, 'verify');
      return okResponse({ queued: true, taskId: task.id, mode: 'verify' });
    },

    'GET /api/tasks/verify-report': (req) => {
      const taskId = req.searchParams.get('taskId') || '';
      return okResponse({ taskId, report: this.verifyReports.get(taskId) ?? null });
    },

    'POST /api/tasks/repair': (req) => {
      const { taskId, actions } = req.bodyJson<{ taskId: string; actions?: { itemId: string; action: string }[] }>();
      const task = this.tasks.find(t => t.id === taskId);
      const report = this.verifyReports.get(taskId);
      if (!task || !report) return errorResponse('校验报告不存在', 404);
      const choices = new Map(actions?.map(a => [a.itemId, a.action]));
      let forgotten = 0;
      const items = report.items.filter(item => {
        const action = choices.get(item.itemId);
        if (action === 'forget') { forgotten++; return false; }
        if (item.cloudDeleted) return true;
        return item.status === 'missing' ? action !== 'redownload' : action !== 'overwrite' && action !== 'copy';
      });
      const handled = report.items.length - items.length;
      if (!handled) return errorResponse('请至少勾选一项要处理的文件', 400, { errorCode: 'REPAIR_NO_ACTIONS' });
      this.saveVerification(task, {
        ...report, items, totalChecked: report.totalChecked - forgotten,
        prunedDeletedCount: (report.prunedDeletedCount ?? 0) + forgotten,
      }, 'repair', handled - forgotten);
      return okResponse({ queued: true, taskId, mode: 'repair' });
    },

    'GET /api/tasks/failed': (req) => {
      const taskId = req.searchParams.get('taskId') || '';
      const offset = Number(req.searchParams.get('offset') ?? 0);
      if (!Number.isSafeInteger(offset) || offset < 0) return errorResponse('失败项页码参数无效', 400);
      if (!this.tasks.some(t => t.id === taskId)) return errorResponse('任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
      const rows = this.failedByTask.get(taskId) ?? [];
      const conflictCount = rows.filter(item => item.isRebuildConflict).length;
      const next = offset + 200;
      return okResponse({
        taskId, conflictCount, ordinaryCount: rows.length - conflictCount,
        items: rows.slice(offset, next), offset, nextOffset: next < rows.length ? next : null,
      });
    },

    'POST /api/tasks/clear-failed': (req) => {
      const { taskId } = req.bodyJson<{ taskId: string }>();
      const task = this.tasks.find(t => t.id === taskId);
      if (!task) return errorResponse('任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
      return okResponse({ cleared: this.clearOrdinaryFailures(task) });
    },

    'POST /api/tasks/resolve-conflicts': (req) => {
      const { taskId, defaultAction, actions = [] } = req.bodyJson<{
        taskId: string; defaultAction?: Decision; actions?: { itemId: string; action: Decision }[];
      }>();
      const task = this.tasks.find(t => t.id === taskId);
      if (!task) return errorResponse('任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
      if (task.rebuildPending) return errorResponse('请先完成原位重建', 409, { errorCode: 'REBUILD_PENDING' });
      const choices = new Map(actions.map(a => [a.itemId, a.action]));
      const conflicts = (this.failedByTask.get(taskId) ?? []).filter(item => item.isRebuildConflict);
      const ids = new Set(conflicts.map(item => item.itemId));
      if (choices.size !== actions.length || actions.some(a => !ids.has(a.itemId))) {
        return errorResponse('冲突项已变更，请刷新后重试');
      }
      for (const item of conflicts) {
        const action = choices.get(item.itemId) ?? defaultAction;
        if (!action) continue;
        if (!item.allowedDecisions?.includes(action)) return errorResponse('此项不支持当前处理方式');
        choices.set(item.itemId, action);
      }
      if (!choices.size) return errorResponse('请至少选择一项冲突处理方式');
      return this.enqueue(task, choices);
    },

    'GET /api/tasks/rebuild-report': (req) => {
      const runId = req.searchParams.get('runId') ?? '';
      const taskId = req.searchParams.get('taskId');
      const report = this.reports.get(runId);
      if (!report || !this.runs.some(run => run.runId === runId && run.taskId === taskId)) {
        return errorResponse('清单不存在', 404);
      }
      return new Response(report, { headers: {
        'Content-Type': 'text/plain; charset=utf-8',
        'Content-Disposition': 'attachment; filename="rebuild-local-only.txt"',
      } });
    },

    'GET /api/runs': (req) => {
      const taskId = (req.searchParams.get('taskId') || '').trim();
      const limit = Math.max(1, Number(req.searchParams.get('limit') ?? this.runHistoryLimit) || this.runHistoryLimit);
      const runs = (taskId ? this.runs.filter((r) => r.taskId === taskId) : this.runs).slice(0, limit);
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
        deletedCount: this.pruneRuns(),
        recentRuns: this.runs,
      });
    },
  };

  private saveTask(req: DemoRequestContext, rebuild: boolean): Response {
    const body = req.bodyJson<Partial<MockTask> & { privateNotesConfirmed?: boolean }>();
    const existing = this.tasks.find(t => t.id === body.id);
    const account = this.accounts.find(a => a.accountId === body.accountId);
    const targetDir = normalizeLogicalPath(body.targetDir ?? '');
    if (!targetDir) return errorResponse('请选择备份目标目录', 400, { errorCode: 'TASK_INVALID_TARGET' });
    if (!account) return errorResponse('账号不存在', 404, { errorCode: 'ACCOUNT_NOT_FOUND' });
    if (body.id && !existing) return errorResponse('任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
    const taskType = body.taskType ?? existing?.taskType ?? 'gallery';
    if (existing && taskType !== existing.taskType) return errorResponse('不能修改已有任务的类型');
    if (rebuild && existing) return errorResponse('仅新建任务可原位重建', 409);
    if (body.driveScope === 'selected' && !body.selectedDriveFolderIds?.length && !body.includeDriveRootFiles) {
      return errorResponse('请选择云盘文件夹或根目录散落文件');
    }
    if (body.includePrivateNotes !== undefined && typeof body.includePrivateNotes !== 'boolean') {
      return errorResponse('私密笔记选项无效', 400, { errorCode: 'TASK_INVALID_PARAM' });
    }
    if (body.taskType === 'contact' && body.contactSnapshotRetention !== undefined &&
      parseTaskLimit(body.contactSnapshotRetention, 365) === null) {
      return errorResponse('历史快照保留数量须为 0 至 365 的整数', 400, { errorCode: 'TASK_INVALID_RETENTION' });
    }
    if (body.includePrivateNotes && !body.privateNotesConfirmed && !existing?.includePrivateNotes) {
      return errorResponse('请确认备份私密笔记', 400, { errorCode: 'PRIVATE_CONFIRM_REQUIRED' });
    }
    const isPrivate = body.includePrivateAlbum || body.includePrivateNotes;
    if (isPrivate && !body.privateFolderName) return errorResponse('请填写私密目录名', 400, { errorCode: 'PRIVATE_FOLDER_INVALID' });
    if (isPrivate && body.privateFolderName?.includes('.')) {
      return errorResponse('请选择不含点号的私密文件夹名称', 400, { errorCode: 'PRIVATE_FOLDER_DOT_FORBIDDEN' });
    }
    const privateEffectivePath = isPrivate
      ? `${normalizeLogicalPath(body.privateParentPath || targetDir)}/${body.privateHideDot === false ? '' : '.'}${body.privateFolderName}`
      : '';
    const privateConflict = computeIntraTaskPrivateConflict(taskType, targetDir, privateEffectivePath);
    if (privateConflict) return errorResponse(privateConflict, 400, { errorCode: 'PRIVATE_DIR_CONFLICT' });
    const roots = [targetDir, privateEffectivePath];
    if (taskType === 'gallery' && !body.selectedAlbumIds?.length && !body.selectedSharedAlbumIds?.length && !body.includePrivateAlbum) {
      return errorResponse('请至少选择一个相册', 400, { errorCode: 'TASK_NO_ALBUMS' });
    }
    if (existing && (existing.rebuildPending || existing.runtimeState !== 'idle')) {
      if (body.taskType === 'recorder') body.selectedCategories ??= ['recorder', 'phonecall', 'fm', 'app'];
      const scopeValue = (v: unknown) => Array.isArray(v) ? JSON.stringify([...new Set(v)].sort()) : v;
      const scopeKeys: (keyof MockTask)[] = ['accountId', 'taskType', 'dirPreset', 'mediaFilter', 'selectedAlbumIds',
        'selectedSharedAlbumIds', 'selectedCategories', 'driveScope', 'selectedDriveFolderIds', 'includeDriveRootFiles', 'driveSyncMode',
        'xmpSidecar', 'exifBackfillJpeg', 'metadataSidecar', 'audioTagBackfillMp3', 'contactSnapshotRetention',
        'smsLookupContacts', 'calllogLookupContacts', 'includeTodo', 'noteArchiveHistory', 'smsIncludeLocked', 'smsExportCsv', 'smsExportMarkdown', 'calllogExportCsv'];
      if (existing.targetDir !== targetDir || existing.privateEffectivePath !== privateEffectivePath ||
          scopeKeys.some(key => key in body && scopeValue(body[key]) !== scopeValue(existing[key]))) {
        if (!existing.rebuildPending) return errorResponse('请先停止任务再修改目录或范围', 409, { errorCode: 'TASK_RUNNING' });
        return errorResponse('请先完成原位重建，再修改目录或范围', 409, { errorCode: 'REBUILD_PENDING' });
      }
    }
    const conflict = this.tasks.find(t => t !== existing &&
      roots.some(root => pathsOverlap(root, t.targetDir) || pathsOverlap(root, t.privateEffectivePath)));
    if (conflict) return errorResponse(`目录与任务「${conflict.name}」冲突，请更换为独立目录`, 409, { errorCode: 'TASK_DIR_CONFLICT' });
    const occupied = roots.find(root => NON_EMPTY_DIRS.includes(root) &&
      root !== existing?.targetDir && root !== existing?.privateEffectivePath);
    if (occupied && !rebuild) {
      const label = occupied === targetDir ? '目标' : '私密';
      return errorResponse(`${label}目录非空，请选择空目录或核对现有文件并重建`, 409, { errorCode: 'TASK_DIR_NOT_EMPTY' });
    }
    if (rebuild && !occupied) return errorResponse('目录为空，请直接创建普通任务', 409, { errorCode: 'REBUILD_UNSUPPORTED' });

    const task = buildDefaultTask({
      ...existing, ...body, targetDir, privateEffectivePath,
      ...(!isPrivate ? { privateParentPath: '', privateFolderName: '' } : {}),
      id: existing?.id ?? `task_demo_${this.seq++}`,
      name: body.name?.trim() || '新建备份任务',
      taskType,
      realtimeEnabled: taskType === 'recorder' || taskType === 'calllog' ? false : body.realtimeEnabled ?? existing?.realtimeEnabled ?? false,
      accountId: account.accountId, accountLabel: account.nickname,
      rebuildPending: rebuild || !!existing?.rebuildPending,
    });
    if (existing) this.tasks[this.tasks.indexOf(existing)] = task;
    else this.tasks.push(task);
    if (!this.dirs.includes(targetDir)) this.dirs.push(targetDir);
    const cursorReset = taskType === 'gallery' && !!existing && existing.mediaFilter !== 'all' && existing.mediaFilter !== task.mediaFilter;
    return rebuild ? this.enqueue(task) : okResponse({ task, privateEffectivePath, cursorReset });
  }

  private enqueue(task: MockTask, actions?: Map<string, Decision>): Response {
    if (task.runtimeState !== 'idle') {
      return okResponse({ queued: false, taskId: task.id, alreadyQueued: task.runtimeState === 'queued',
        alreadyRunning: task.runtimeState === 'running' });
    }
    const job = actions ? { mode: 'resolve_conflicts' as const, actions } : { mode: 'rebuild_sync' as const };
    this.jobs.set(task.id, job);
    task.runtimeState = 'queued';
    return okResponse({ queued: true, taskId: task.id, mode: job.mode, task, privateEffectivePath: task.privateEffectivePath });
  }

  // Both workbench polling and manual refresh read the same cancellable job.
  private taskSnapshot(full: boolean): Response {
    const id = this.jobs.keys().next().value;
    const task = this.tasks.find(t => t.id === id);
    const job = id && this.jobs.get(id);
    if (task && job) {
      if (task.runtimeState === 'queued') {
        task.runtimeState = 'running';
        task.progress = {
          mode: job.mode, phase: job.mode === 'rebuild_sync' ? 'rebuilding' : 'resolve_conflicts',
          currentFile: '', processed: 1, downloaded: 0, skipped: 0, failed: 0, bytes: 0,
        };
      } else if (task.progress?.phase === 'rebuilding') {
        task.progress = { ...task.progress, phase: 'local_only', percent: null };
      } else {
        this.jobs.delete(task.id);
        task.runtimeState = 'idle';
        task.progress = null;
        if (job.mode === 'rebuild_sync') this.finishRebuild(task);
        else this.finishResolution(task, job.actions);
      }
    }
    return okResponse({
      defaultDataRoot: DEMO_DATA_ROOT, inPlaceRebuildAvailable: true,
      queue: { activeTaskId: task?.runtimeState === 'running' ? id : null,
        queuedTaskIds: [...this.jobs.keys()].filter(key => key !== id) },
      tasks: this.tasks,
      ...(full ? { accounts: this.accounts.map(a => this.accountSnapshot(a)), runHistoryLimit: this.runHistoryLimit, recentRuns: this.runs } : {}),
    });
  }

  private finishRebuild(task: MockTask): void {
    const failures: MiCloudFailedItem[] = [];
    const local: string[] = [];
    let downloaded = 0, reused = 0;
    for (const [i, entry] of this.rebuildEntries.entries()) {
      const { status, relPath } = entry;
      if (status === 'identical') reused++;
      else if (status === 'cloud_only') downloaded++;
      else if (status === 'local_only') {
        local.push(`${task.targetDir}/${relPath}`);
        if (task.privateEffectivePath) local.push(`${task.privateEffectivePath}/${relPath}`);
      } else {
        failures.push({
          itemId: `demo-rebuild-${i}`, albumId: '', isShared: false,
          fileName: relPath.split('/').at(-1)!, relPath, attempts: 1, updatedAt: Math.floor(Date.now() / 1000),
          errorCode: status === 'different' ? 'REBUILD_CONFLICT' : status === 'unknown' ? 'REBUILD_UNKNOWN_DIGEST' : 'REBUILD_TYPE_CONFLICT',
          errorMessage: entry.reason ?? '本地文件与云端版本不同',
          isRebuildConflict: true, allowedDecisions: entry.allowedDecisions ?? ['keep_local'],
        });
      }
    }
    this.failedByTask.set(task.id, failures);
    task.rebuildPending = false;
    task.failedCount = failures.length;
    task.syncedCount += downloaded + reused;
    const run = this.recordRun(task, 'rebuild', `重建完成，新增 ${downloaded}，复用 ${reused}，待处理冲突 ${failures.length}`,
      downloaded, reused, failures.length);
    if (local.length) {
      run.localOnlyReportPath = `${task.targetDir}/_history/rebuild-local-only-${run.runId}.txt`;
      this.reports.set(run.runId, local.join('\n') + '\n');
      this.onNotify?.({
        id: `micloudbackup:task:${task.id}:local-only`, ownerPluginId: 'micloudbackup', ownerLabel: '小米云备份',
        title: '原位重建文件清单', status: 'succeeded', stage: '发现仅本地文件', progressMode: 'determinate',
        percent: 100, detail: `任务「${task.name}」的本地文件清单已保存至 ${run.localOnlyReportPath}`,
      });
    }
  }

  private finishResolution(task: MockTask, actions: Map<string, Decision>): void {
    const remaining = (this.failedByTask.get(task.id) ?? []).filter(item => !actions.has(item.itemId));
    this.failedByTask.set(task.id, remaining);
    const skipped = [...actions.values()].filter(action => action === 'keep_local').length;
    const downloaded = actions.size - skipped;
    task.syncedCount += downloaded;
    task.failedCount = remaining.length;
    this.recordRun(task, 'resolve_conflicts', `冲突处理完成，已处理 ${actions.size} 项`, downloaded, skipped);
  }

  private clearOrdinaryFailures(task: MockTask): number {
    const rows = this.failedByTask.get(task.id) ?? [];
    const conflicts = rows.filter(item => item.isRebuildConflict);
    this.failedByTask.set(task.id, conflicts);
    task.failedCount = conflicts.length;
    return rows.length - conflicts.length;
  }

  private clearTaskRecords(id: string): void {
    this.jobs.delete(id);
    this.failedByTask.delete(id);
    this.verifyReports.delete(id);
    for (const run of this.runs) if (run.taskId === id) this.reports.delete(run.runId);
    this.runs = this.runs.filter(run => run.taskId !== id);
    this.onRemoveNotice?.(`micloudbackup:task:${id}:local-only`);
    this.onRemoveNotice?.(`micloudbackup:task:${id}`);
  }

  private pruneRuns(): number {
    const removed = this.runs.splice(this.runHistoryLimit);
    for (const run of removed) this.reports.delete(run.runId);
    return removed.length;
  }

  private recordRun(task: MockTask, triggerType: string, message: string, downloadedCount = 0, skippedCount = 0, failedCount = 0) {
    const now = Math.floor(Date.now() / 1000);
    const run: MiCloudRunRecord = {
      runId: `run_demo_${this.seq++}`, taskId: task.id, accountId: task.accountId, taskName: task.name,
      triggerType, status: failedCount ? 'partial' : 'succeeded', startedAt: now - 5, finishedAt: now,
      downloadedCount, skippedCount, failedCount, bytesTransferred: downloadedCount * 6 * 1024 * 1024,
      message, localOnlyReportPath: null,
    };
    task.lastRunAt = now;
    task.lastRunStatus = run.status;
    task.lastRunMessage = message;
    this.runs.unshift(run);
    this.pruneRuns();
    return run;
  }

  private saveVerification(task: MockTask,
    report: Omit<MiCloudVerifyReport, 'okCount' | 'missingCount' | 'mismatchCount' | 'suspectedCorruptedCount' | 'unreadableCount'>,
    mode: 'verify' | 'repair', downloaded = 0) {
    const { items, ...metadata } = report;
    const summary = {
      ...metadata, okCount: report.totalChecked - items.length,
      missingCount: items.filter(i => i.status === 'missing').length,
      mismatchCount: items.filter(i => i.status === 'size_mismatch' || i.status === 'sha1_mismatch').length,
      suspectedCorruptedCount: items.filter(i => i.suspectedCorrupted).length,
      unreadableCount: items.filter(i => i.status === 'unreadable').length,
    };
    this.verifyReports.set(task.id, { ...summary, items });
    task.lastVerifySummary = summary;
    this.recordRun(task, mode, `${mode === 'repair' ? '修复' : '校验'}完成，剩余 ${items.length} 个异常文件`,
      downloaded, 0, items.length);
  }

  private handleTaskRun(req: DemoRequestContext, retryFailed: boolean): Response {
    const { taskId } = req.bodyJson<{ taskId: string }>();
    const task = this.tasks.find(t => t.id === taskId);
    if (!task) return errorResponse('任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
    if (task.rebuildPending && retryFailed) return okResponse({ queued: false, taskId, rebuildPending: true });
    if (task.rebuildPending || task.runtimeState !== 'idle') return this.enqueue(task);
    const downloaded = retryFailed ? this.clearOrdinaryFailures(task) : 3;
    task.syncedCount += downloaded;
    this.recordRun(task, retryFailed ? 'retry' : 'manual', retryFailed ? '失败项重试完成' : '备份完成：新增 3，跳过 12',
      downloaded, retryFailed ? 0 : 12);
    this.onNotify?.({
      id: `micloudbackup:task:${task.id}`, ownerPluginId: 'micloudbackup', ownerLabel: '小米云备份',
      title: `小米云备份：${task.name}`, status: 'succeeded', stage: '已完成', progressMode: 'determinate',
      percent: 100, detail: task.lastRunMessage,
    });
    return okResponse({ queued: true, taskId, mode: retryFailed ? 'retry_failed' : 'sync' });
  }

  handle(req: DemoRequestContext): Response | Promise<Response> {
    return dispatchRoutes(req, this.routes, 'micloudbackup');
  }
}
