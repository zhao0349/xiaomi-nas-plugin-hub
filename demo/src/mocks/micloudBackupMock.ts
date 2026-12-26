import { errorResponse, jsonResponse, type DemoEndpointHandler, type DemoRequestContext } from './types';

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
  realtimeStatus?: string;
  realtimeLastEventAt?: number | null;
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
  includePrivateAlbum: boolean;
  privateParentPath: string;
  privateFolderName: string;
  privateHideDot: boolean;
  privateEffectivePath: string;
  dirPreset:
    | 'album_flat'
    | 'album_ym'
    | 'ym_flat'
    | 'ym_album'
    | 'album_ym_dash'
    | 'category_ym'
    | 'category_flat'
    | 'ym_category'
    | 'flat';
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
  progress: {
    phase: string;
    currentFile: string;
    downloaded: number;
    skipped: number;
    failed: number;
    bytes: number;
    processed?: number;
    totalItems?: number | null;
    percent?: number | null;
  } | null;
}

const DEMO_DATA_ROOT = '/nas/pool0/u10001/data';
const DEMO_QR_SVG =
  'data:image/svg+xml;base64,' +
  btoa(
    '<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160" viewBox="0 0 160 160">' +
      '<rect width="160" height="160" fill="#fff"/>' +
      '<rect x="16" y="16" width="40" height="40" fill="none" stroke="#111" stroke-width="8"/>' +
      '<rect x="28" y="28" width="16" height="16" fill="#111"/>' +
      '<rect x="104" y="16" width="40" height="40" fill="none" stroke="#111" stroke-width="8"/>' +
      '<rect x="116" y="28" width="16" height="16" fill="#111"/>' +
      '<rect x="16" y="104" width="40" height="40" fill="none" stroke="#111" stroke-width="8"/>' +
      '<rect x="28" y="116" width="16" height="16" fill="#111"/>' +
      '<rect x="72" y="72" width="16" height="16" fill="#ff6900"/>' +
      '<rect x="104" y="104" width="14" height="14" fill="#111"/>' +
      '<rect x="126" y="126" width="18" height="18" fill="#111"/>' +
      '</svg>',
  );

function unicodeCasefoldDemo(text: string): string {
  return text
    .replace(/\u00df/gi, 'ss')
    .replace(/\u1e9e/g, 'ss')
    .replace(/\u03c2/g, '\u03c3')
    .replace(/\ufb00/g, 'ff')
    .replace(/\ufb01/g, 'fi')
    .replace(/\ufb02/g, 'fl')
    .replace(/\ufb03/g, 'ffi')
    .replace(/\ufb04/g, 'ffl')
    .replace(/\ufb05/g, 'st')
    .replace(/\ufb06/g, 'st')
    .toLowerCase();
}

function normalizeDemoPathKey(p: string): string {
  const collapsed = String(p || '').trim().replace(/\\/g, '/').replace(/\/{2,}/g, '/');
  if (!collapsed) return '';
  if (collapsed === '/') return '/';
  const parts = collapsed
    .replace(/\/+$/, '')
    .split('/')
    .filter(Boolean)
    .map((s) => unicodeCasefoldDemo(s.normalize('NFC').replace(/[ .]+$/g, '')));
  return `/${parts.join('/')}`;
}

function demoPathsOverlap(a: string, b: string): boolean {
  const na = normalizeDemoPathKey(a);
  const nb = normalizeDemoPathKey(b);
  if (!na || !nb) return false;
  if (na === '/' || nb === '/') return true;
  return na === nb || na.startsWith(`${nb}/`) || nb.startsWith(`${na}/`);
}

function checkDemoIntraTaskPrivateConflict(
  taskType: string,
  targetDir: string,
  privEff: string,
): string | null {
  const tgt = normalizeDemoPathKey(targetDir);
  const priv = normalizeDemoPathKey(privEff);
  if (!tgt || !priv) return null;
  if (priv === tgt || (priv === '/' && tgt !== '/') || tgt.startsWith(`${priv}/`)) {
    return '私密目录不能与主备份目录相同或位于其上级目录，请更换目录位置或名称';
  }
  if (taskType === 'note') {
    for (const reserved of ['_history', 'todos']) {
      if (demoPathsOverlap(priv, `${targetDir.replace(/\/+$/, '')}/${reserved}`)) {
        return `私密笔记目录不能与主目录内的保留目录（${reserved}）重叠，请更换目录位置或名称`;
      }
    }
  }
  return null;
}

function findDemoDirConflict(
  tasks: MockTask[],
  excludeId: string,
  targetDir: string,
  privEff: string,
): MockTask | null {
  const candRoots = [targetDir, privEff].filter(Boolean);
  for (const other of tasks) {
    if (excludeId && other.id === excludeId) continue;
    const otherRoots = [
      other.targetDir,
      other.includePrivateAlbum || other.includePrivateNotes ? other.privateEffectivePath : '',
    ].filter(Boolean);
    for (const cr of candRoots) {
      for (const oroot of otherRoots) {
        if (demoPathsOverlap(cr, oroot)) return other;
      }
    }
  }
  return null;
}

function decorateDemoTask(task: MockTask, allTasks: MockTask[]): MockTask & { blockedCode: string; blockedReason: string } {
  const privEff = task.includePrivateAlbum || task.includePrivateNotes ? task.privateEffectivePath : '';
  const conflict = findDemoDirConflict(allTasks, task.id, task.targetDir, privEff);
  if (conflict) {
    return {
      ...task,
      blockedCode: 'TASK_DIR_CONFLICT',
      blockedReason: `目录与任务「${conflict.name}」存在重叠，已暂停自动与写入型备份；请修改为互不嵌套的独立目录后自动恢复（不会自动移动或删除历史文件）`,
    };
  }
  return { ...task, blockedCode: '', blockedReason: '' };
}

function parseDemoStrictBool(
  body: Record<string, unknown>,
  key: string,
  defaultVal: boolean,
): { ok: true; value: boolean } | { ok: false; error: string } {
  if (!(key in body) || body[key] === undefined || body[key] === null) {
    return { ok: true, value: defaultVal };
  }
  if (typeof body[key] === 'boolean') {
    return { ok: true, value: body[key] as boolean };
  }
  return { ok: false, error: `${key} 必须为布尔值（true/false）` };
}

function validateDemoPrivateFolder(parent: string, folderName: string, hideDot: boolean): { ok: true; effectivePath: string } | { ok: false; error: string; code: string } {
  if (!folderName) return { ok: false, code: 'PRIVATE_FOLDER_INVALID', error: '私密相册子文件夹名称不能为空' };
  if (folderName !== folderName.trim()) return { ok: false, code: 'PRIVATE_FOLDER_INVALID', error: '子文件夹名称首尾不能包含空白字符' };
  if (folderName.includes('.')) {
    return {
      ok: false,
      code: 'PRIVATE_FOLDER_DOT_FORBIDDEN',
      error: '子文件夹名称禁止包含点号（.）；如需隐藏目录，请勾选「存为隐藏目录」由系统自动添加前缀',
    };
  }
  if (/[\\/<>:"|?*]/.test(folderName)) {
    return { ok: false, code: 'INVALID_SUBFOLDER_NAME', error: '子文件夹名称包含非法字符' };
  }
  const eff = hideDot ? `.${folderName}` : folderName;
  if (eff === '.' || eff === '..' || eff.startsWith('.xmhub-') || eff.startsWith('.xiaomi-')) {
    return { ok: false, code: 'RESERVED_INTERNAL_DIR_DENIED', error: '生效目录名命中系统保留前缀' };
  }
  if (eff.length > 120) {
    return { ok: false, code: 'PRIVATE_FOLDER_TOO_LONG', error: '生效目录名过长' };
  }
  return { ok: true, effectivePath: `${parent.replace(/\/+$/, '')}/${eff}` };
}

export class MiCloudBackupMock implements DemoEndpointHandler {
  private accounts: MockAccount[] = [];
  private tasks: MockTask[] = [];
  private runs: Array<Record<string, unknown>> = [];
  private failedByTask = new Map<string, Array<Record<string, unknown>>>();
  private verifyReports = new Map<string, Record<string, unknown>>();
  private dirs = new Set<string>();
  private nonEmptyDirs = new Set<string>();
  private qrFlows = new Map<string, { polls: number; createdAt: number; reloginId?: string }>();
  private seq = 4;

  constructor() {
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

  reset(): void {
    const now = Math.floor(Date.now() / 1000);
    this.seq = 4;
    this.qrFlows.clear();
    this.dirs = new Set<string>([
      `${DEMO_DATA_ROOT}/小米云相册`,
      `${DEMO_DATA_ROOT}/小米云相册/备用`,
      `${DEMO_DATA_ROOT}/小米云录音`,
      `${DEMO_DATA_ROOT}/小米云盘`,
      `${DEMO_DATA_ROOT}/我的照片`,
    ]);
    this.nonEmptyDirs = new Set<string>([
      normalizeDemoPathKey(`${DEMO_DATA_ROOT}/小米云相册`),
      normalizeDemoPathKey(`${DEMO_DATA_ROOT}/小米云录音`),
      normalizeDemoPathKey(`${DEMO_DATA_ROOT}/小米云盘`),
      normalizeDemoPathKey(`${DEMO_DATA_ROOT}/我的照片`),
    ]);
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
      {
        id: 'task_demo_1',
        name: '主力相册每日备份',
        accountId: 'mi_demo_main',
        accountLabel: '主力小米账号（演示）',
        taskType: 'gallery',
        targetDir: `${DEMO_DATA_ROOT}/小米云相册`,
        selectedAlbumIds: ['1', '2'],
        selectedSharedAlbumIds: [],
        selectedCategories: [],
        driveScope: 'all',
        selectedDriveFolderIds: [],
        includeDriveRootFiles: false,
        driveSyncMode: 'smart',
        includePrivateAlbum: true,
        privateParentPath: `${DEMO_DATA_ROOT}/小米云相册`,
        privateFolderName: '私密归档',
        privateHideDot: true,
        privateEffectivePath: `${DEMO_DATA_ROOT}/小米云相册/.私密归档`,
        dirPreset: 'album_flat',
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
        syncedCount: 1520,
        failedCount: 1,
        lastVerifySummary: null,
        lastRunAt: now - 3600 * 5,
        lastRunStatus: 'partial',
        lastRunMessage: '备份完成（部分失败）：新增 12，跳过 1508，失败 1',
        runtimeState: 'idle',
        progress: null,
      },
      {
        id: 'task_demo_2',
        name: '主力云录音每日备份',
        accountId: 'mi_demo_main',
        accountLabel: '主力小米账号（演示）',
        taskType: 'recorder',
        targetDir: `${DEMO_DATA_ROOT}/小米云录音`,
        selectedAlbumIds: [],
        selectedSharedAlbumIds: [],
        selectedCategories: ['recorder', 'phonecall', 'fm', 'app'],
        driveScope: 'all',
        selectedDriveFolderIds: [],
        includeDriveRootFiles: false,
        driveSyncMode: 'smart',
        includePrivateAlbum: false,
        privateParentPath: '',
        privateFolderName: '',
        privateHideDot: true,
        privateEffectivePath: '',
        dirPreset: 'category_ym',
        mediaFilter: 'all',
        xmpSidecar: false,
        metadataSidecar: false,
        audioTagBackfillMp3: false,
        schedule: 'daily',
        dailyTime: '04:00',
        speedLimitKBps: 0,
        exifBackfillJpeg: false,
        realtimeEnabled: false,
        enabled: true,
        syncedCount: 110,
        failedCount: 0,
        lastVerifySummary: null,
        lastRunAt: now - 3600 * 4,
        lastRunStatus: 'succeeded',
        lastRunMessage: '备份完成：新增 2，跳过 108',
        runtimeState: 'idle',
        progress: null,
      },
      {
        id: 'task_demo_3',
        name: '主力云盘智能备份',
        accountId: 'mi_demo_main',
        accountLabel: '主力小米账号（演示）',
        taskType: 'drive',
        targetDir: `${DEMO_DATA_ROOT}/小米云盘`,
        selectedAlbumIds: [],
        selectedSharedAlbumIds: [],
        selectedCategories: [],
        driveScope: 'all',
        selectedDriveFolderIds: [],
        includeDriveRootFiles: true,
        driveSyncMode: 'smart',
        includePrivateAlbum: false,
        privateParentPath: '',
        privateFolderName: '',
        privateHideDot: true,
        privateEffectivePath: '',
        dirPreset: 'album_flat',
        mediaFilter: 'all',
        xmpSidecar: false,
        metadataSidecar: false,
        audioTagBackfillMp3: false,
        schedule: 'daily',
        dailyTime: '05:00',
        speedLimitKBps: 0,
        exifBackfillJpeg: false,
        realtimeEnabled: false,
        enabled: true,
        syncedCount: 42,
        failedCount: 0,
        lastVerifySummary: null,
        lastRunAt: now - 3600 * 3,
        lastRunStatus: 'succeeded',
        lastRunMessage: '备份完成：新增 1，跳过 41',
        runtimeState: 'idle',
        progress: null,
      },
    ];
    this.failedByTask = new Map([
      [
        'task_demo_1',
        [
          {
            itemId: '999000111',
            albumId: '1',
            isShared: false,
            fileName: 'VID_20261220_190211.mp4',
            errorCode: 'BLOCK_DOWNLOAD_FAILED',
            errorMessage: '模拟分块网络超时（已重试 3 次）',
            attempts: 3,
            updatedAt: now - 3600 * 5,
          },
        ],
      ],
    ]);
    this.verifyReports.clear();
    this.runs = [
      {
        runId: 'run_demo_1',
        taskId: 'task_demo_1',
        accountId: 'mi_demo_main',
        taskName: '主力相册每日备份',
        triggerType: 'schedule',
        status: 'partial',
        startedAt: now - 3600 * 5 - 120,
        finishedAt: now - 3600 * 5,
        downloadedCount: 12,
        skippedCount: 1508,
        failedCount: 1,
        bytesTransferred: 148 * 1024 * 1024,
        message: '备份完成（部分失败）：新增 12，跳过 1508，失败 1',
      },
      {
        runId: 'run_demo_2',
        taskId: 'task_demo_2',
        accountId: 'mi_demo_main',
        taskName: '主力云录音每日备份',
        triggerType: 'schedule',
        status: 'succeeded',
        startedAt: now - 3600 * 4 - 20,
        finishedAt: now - 3600 * 4,
        downloadedCount: 2,
        skippedCount: 108,
        failedCount: 0,
        bytesTransferred: 6 * 1024 * 1024,
        message: '备份完成：新增 2，跳过 108',
      },
    ];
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
    const p = req.path;
    const m = req.method;

    if (m === 'GET' && p === '/api/state') {
      const active = this.tasks.find((t) => t.runtimeState === 'running');
      const accounts = this.accounts.map((acct) => this.formatAccount(acct));
      return jsonResponse({
        ok: true,
        defaultDataRoot: DEMO_DATA_ROOT,
        queue: { activeTaskId: active?.id ?? null, queuedTaskIds: [] },
        accounts,
        tasks: this.tasks.map((t) => decorateDemoTask(t, this.tasks)),
        recentRuns: this.runs,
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
      return jsonResponse({ ok: true, path: full, directories: Array.from(this.dirs).filter((d) => d.startsWith(`${parent}/`)) });
    }

    if (m === 'POST' && p === '/api/accounts/login-qr/start') {
      const body = req.bodyJson<{ reloginAccountId?: string }>();
      const flowId = `demo_qr_${this.seq++}`;
      this.qrFlows.set(flowId, { polls: 0, createdAt: Date.now(), reloginId: body.reloginAccountId });
      return jsonResponse({ ok: true, flowId, status: 'waiting', qrDataUrl: DEMO_QR_SVG, timeoutSec: 300 });
    }

    if (m === 'GET' && p === '/api/accounts/login-qr/status') {
      const flowId = req.searchParams.get('flowId') || '';
      const flow = this.qrFlows.get(flowId);
      if (!flow) return errorResponse('扫码会话不存在', 404, { errorCode: 'QR_FLOW_NOT_FOUND' });
      flow.polls += 1;
      if (flow.polls === 1) return jsonResponse({ ok: true, flowId, status: 'waiting', error: null, account: null });
      if (flow.polls === 2) return jsonResponse({ ok: true, flowId, status: 'scanned', error: null, account: null });
      this.qrFlows.delete(flowId);
      const now = Math.floor(Date.now() / 1000);
      const existingIdx = flow.reloginId
        ? this.accounts.findIndex((a) => a.accountId === flow.reloginId)
        : -1;
      let savedAcct: MockAccount;
      if (existingIdx >= 0) {
        savedAcct = {
          ...this.accounts[existingIdx],
          status: 'ok',
          loginMethod: 'qr',
          lastCheckAt: now,
          lastError: '',
        };
        this.accounts[existingIdx] = savedAcct;
      } else {
        savedAcct = {
          accountId: flow.reloginId || `mi_demo_${this.seq++}`,
          maskedUserId: '***8888',
          nickname: '新扫码账号（演示）',
          status: 'ok',
          loginMethod: 'qr',
          quotaUsedBytes: 5 * 1024 ** 3,
          quotaTotalBytes: 50 * 1024 ** 3,
          quotaLevel: 'FirstLevel',
          quotaStatus: 'none',
          e2eeStatus: 'open',
          e2eeUnlocked: false,
          maxAppKeyVersion: '1000000000000001',
          localMaxAppKeyVersion: null,
          lastCheckAt: now,
          lastError: '',
        };
        this.accounts.push(savedAcct);
      }
      return jsonResponse({ ok: true, flowId, status: 'completed', error: null, account: this.formatAccount(savedAcct) });
    }

    if (m === 'POST' && p === '/api/accounts/login-qr/cancel') {
      const body = req.bodyJson<{ flowId?: string }>();
      if (body.flowId) this.qrFlows.delete(body.flowId);
      return jsonResponse({ ok: true, cancelled: true });
    }

    if (m === 'POST' && (p === '/api/accounts/login-password/start' || p === '/api/accounts/import-credentials')) {
      const body = req.bodyJson<{ reloginAccountId?: string }>();
      const loginMethod = p.includes('import') ? 'import' : 'password';
      const now = Math.floor(Date.now() / 1000);
      const existingIdx = body.reloginAccountId
        ? this.accounts.findIndex((a) => a.accountId === body.reloginAccountId)
        : -1;
      let savedAcct: MockAccount;
      if (existingIdx >= 0) {
        savedAcct = {
          ...this.accounts[existingIdx],
          status: 'ok',
          loginMethod,
          lastCheckAt: now,
          lastError: '',
        };
        this.accounts[existingIdx] = savedAcct;
      } else {
        savedAcct = {
          accountId: `mi_demo_${this.seq++}`,
          maskedUserId: '***7777',
          nickname: p.includes('import') ? '导入账号（演示）' : '密码登录账号（演示）',
          status: 'ok',
          loginMethod,
          quotaUsedBytes: 8 * 1024 ** 3,
          quotaTotalBytes: 50 * 1024 ** 3,
          quotaLevel: 'FirstLevel',
          quotaStatus: 'none',
          e2eeStatus: 'close',
          e2eeUnlocked: true,
          maxAppKeyVersion: null,
          localMaxAppKeyVersion: null,
          lastCheckAt: now,
          lastError: '',
        };
        this.accounts.push(savedAcct);
      }
      return jsonResponse({ ok: true, status: 'completed', account: this.formatAccount(savedAcct) });
    }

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
      if (body.deleteTasks !== false) {
        this.tasks = this.tasks.filter((t) => t.accountId !== body.accountId);
      } else {
        this.tasks = this.tasks.map((t) => (t.accountId === body.accountId ? { ...t, enabled: false } : t));
      }
      return jsonResponse({ ok: true, deleted: true, deletedTaskIds: [] });
    }

    if (m === 'POST' && p === '/api/accounts/e2ee/push') {
      return jsonResponse({ ok: true, pushed: true });
    }

    if (m === 'POST' && p === '/api/accounts/e2ee/unlock') {
      const body = req.bodyJson<{ accountId?: string; code?: string }>();
      if (!/^\d{6}$/.test(String(body.code || '').trim())) {
        return errorResponse('请输入 6 位纯数字验证码', 400, { errorCode: 'E2EE_INVALID_CODE' });
      }
      const acct = this.accounts.find((a) => a.accountId === body.accountId);
      if (!acct) return errorResponse('账号不存在', 404, { errorCode: 'ACCOUNT_NOT_FOUND' });
      acct.e2eeUnlocked = true;
      acct.localMaxAppKeyVersion = acct.maxAppKeyVersion;
      return jsonResponse({ ok: true, account: this.formatAccount(acct) });
    }

    if (m === 'POST' && p === '/api/tasks/save') {
      const body = req.bodyJson<Record<string, unknown>>();
      const rawType = String(body.taskType || 'gallery');
      if (
        rawType !== 'gallery' &&
        rawType !== 'recorder' &&
        rawType !== 'drive' &&
        rawType !== 'note' &&
        rawType !== 'contact' &&
        rawType !== 'sms' &&
        rawType !== 'calllog'
      ) {
        return errorResponse('不支持的任务类型', 400, {
          errorCode: 'TASK_TYPE_UNSUPPORTED',
        });
      }
      const taskType = rawType as MockTask['taskType'];
      const acct = this.accounts.find((a) => a.accountId === body.accountId);
      const rawId = typeof body.id === 'string' ? body.id.trim() : '';
      const id = rawId || this.allocateTaskId();
      const idx = this.tasks.findIndex((t) => t.id === id);
      if (idx >= 0 && this.tasks[idx].taskType !== taskType) {
        return errorResponse('编辑已有备份任务时不支持更换任务类型', 400, {
          errorCode: 'TASK_TYPE_IMMUTABLE',
        });
      }
      if (
        idx >= 0 &&
        this.tasks[idx].accountId !== String(body.accountId || '') &&
        this.accounts.some((a) => a.accountId === this.tasks[idx].accountId)
      ) {
        return errorResponse('编辑已有备份任务时不支持更换所属小米账号', 400, {
          errorCode: 'TASK_ACCOUNT_IMMUTABLE',
        });
      }
      const prevTask = idx >= 0 ? this.tasks[idx] : null;
      // Validate strict boolean private flags BEFORE running-state checks so `"false"`
      // always returns 400 TASK_INVALID_PARAM instead of being shadowed by 409 TASK_RUNNING.
      let parsedNoteIncPriv = false;
      let parsedNoteConfPriv = false;
      let parsedNoteHideDot = true;
      let parsedGalIncPriv = false;
      let parsedGalConfPriv = false;
      let parsedGalHideDot = true;
      if (taskType === 'note') {
        const pInc = parseDemoStrictBool(body, 'includePrivateNotes', false);
        if (!pInc.ok) return errorResponse(pInc.error, 400, { errorCode: 'TASK_INVALID_PARAM' });
        const pConf = parseDemoStrictBool(body, 'privateNotesConfirmed', false);
        if (!pConf.ok) return errorResponse(pConf.error, 400, { errorCode: 'TASK_INVALID_PARAM' });
        const pDot = parseDemoStrictBool(body, 'privateHideDot', true);
        if (!pDot.ok) return errorResponse(pDot.error, 400, { errorCode: 'TASK_INVALID_PARAM' });
        parsedNoteIncPriv = pInc.value;
        parsedNoteConfPriv = pConf.value;
        parsedNoteHideDot = pDot.value;
      } else if (taskType === 'gallery') {
        const pIncAlb = parseDemoStrictBool(body, 'includePrivateAlbum', false);
        if (!pIncAlb.ok) return errorResponse(pIncAlb.error, 400, { errorCode: 'TASK_INVALID_PARAM' });
        const pConfAlb = parseDemoStrictBool(body, 'privateAlbumConfirmed', false);
        if (!pConfAlb.ok) return errorResponse(pConfAlb.error, 400, { errorCode: 'TASK_INVALID_PARAM' });
        const pDotAlb = parseDemoStrictBool(body, 'privateHideDot', true);
        if (!pDotAlb.ok) return errorResponse(pDotAlb.error, 400, { errorCode: 'TASK_INVALID_PARAM' });
        parsedGalIncPriv = pIncAlb.value;
        parsedGalConfPriv = pConfAlb.value;
        parsedGalHideDot = pDotAlb.value;
      }
      const ids = (value: unknown): string[] =>
        Array.isArray(value) ? [...new Set(value.map(String).map((x) => x.trim()).filter(Boolean))].sort() : [];
      const differ = (a: string[], b: string[]) => JSON.stringify(ids(a)) !== JSON.stringify(ids(b));
      const validCats = ['recorder', 'phonecall', 'fm', 'app'] as const;
      const selectedCats = body.selectedCategories == null
        ? [...validCats]
        : validCats.filter((c) => ids(body.selectedCategories).includes(c));
      if (taskType === 'recorder' && body.selectedCategories != null &&
          (!Array.isArray(body.selectedCategories) || ids(body.selectedCategories).some((c) => !selectedCats.includes(c as typeof validCats[number])))) {
        return errorResponse('包含无效的录音分类', 400, { errorCode: 'TASK_INVALID_CATEGORIES' });
      }
      if (taskType === 'recorder' && selectedCats.length === 0) {
        return errorResponse('请至少选择一个录音分类', 400, { errorCode: 'TASK_NO_CATEGORIES' });
      }
      const defaultPreset = taskType === 'recorder' ? 'category_ym' : 'album_flat';
      const parsedPreset = String(body.dirPreset || defaultPreset).trim() as MockTask['dirPreset'];
      const validPresets = taskType === 'recorder'
        ? new Set(['category_ym', 'category_flat', 'ym_category', 'ym_flat', 'flat'])
        : new Set(['album_flat', 'album_ym', 'ym_flat', 'ym_album', 'album_ym_dash']);
      if ((taskType === 'recorder' || taskType === 'gallery') && !validPresets.has(parsedPreset)) {
        return errorResponse('无效的目录结构预设', 400, { errorCode: 'TASK_INVALID_PRESET' });
      }
      const parsedMediaFilter = String(body.mediaFilter || 'all').trim() as MockTask['mediaFilter'];
      if (taskType === 'gallery' && !['all', 'image', 'video'].includes(parsedMediaFilter)) {
        return errorResponse('无效的媒体类型筛选选项', 400, { errorCode: 'TASK_INVALID_MEDIA_FILTER' });
      }
      const selectedAlbums = ids(body.selectedAlbumIds).filter((id) => id !== '1000');
      const selectedShared = ids(body.selectedSharedAlbumIds);
      if (taskType === 'gallery' && selectedAlbums.length === 0 && selectedShared.length === 0 && !parsedGalIncPriv) {
        return errorResponse('请至少选择一个相册或启用私密相册备份', 400, { errorCode: 'TASK_NO_ALBUMS' });
      }
      const driveScope = String(body.driveScope || 'all').trim() as MockTask['driveScope'];
      if (taskType === 'drive' && !['all', 'selected'].includes(driveScope)) {
        return errorResponse('无效的云盘备份范围选项', 400, { errorCode: 'TASK_INVALID_DRIVE_SCOPE' });
      }
      if (taskType === 'drive' && body.selectedDriveFolderIds != null && !Array.isArray(body.selectedDriveFolderIds)) {
        return errorResponse('云盘文件夹列表格式无效', 400, { errorCode: 'TASK_INVALID_DRIVE_FOLDERS' });
      }
      const selectedDriveFolderIds = driveScope === 'selected' ? ids(body.selectedDriveFolderIds) : [];
      const includeDriveRootFiles = driveScope === 'all' || Boolean(body.includeDriveRootFiles);
      if (taskType === 'drive' && driveScope === 'selected' && selectedDriveFolderIds.length === 0 && !includeDriveRootFiles) {
        return errorResponse('选择「指定顶层文件夹」时，请至少勾选一个文件夹或包含根目录散落文件', 400, {
          errorCode: 'TASK_NO_DRIVE_SCOPE',
        });
      }
      if (prevTask && prevTask.runtimeState === 'running') {
        const nextTarget = String(body.targetDir || prevTask.targetDir).trim();
        const targetChanged = prevTask.accountId !== String(body.accountId || '') ||
          normalizeDemoPathKey(nextTarget) !== normalizeDemoPathKey(prevTask.targetDir);
        let scopeChanged = false;
        let privChanged = false;
        if (taskType === 'drive') {
          scopeChanged =
            driveScope !== prevTask.driveScope ||
            differ(selectedDriveFolderIds, prevTask.driveScope === 'selected' ? prevTask.selectedDriveFolderIds : []) ||
            includeDriveRootFiles !== (prevTask.driveScope === 'all' || prevTask.includeDriveRootFiles);
        } else if (taskType === 'recorder') {
          scopeChanged = differ(selectedCats, prevTask.selectedCategories) ||
            parsedPreset !== (prevTask.dirPreset || 'category_ym');
        } else if (taskType === 'gallery' || taskType === 'note') {
          const isGallery = taskType === 'gallery';
          const prevOn = Boolean(isGallery ? prevTask.includePrivateAlbum : prevTask.includePrivateNotes);
          const nextOn = isGallery ? parsedGalIncPriv : parsedNoteIncPriv;
          const nextConfirmed = isGallery ? parsedGalConfPriv : parsedNoteConfPriv;
          if (nextOn && !prevOn && !nextConfirmed) {
            return errorResponse('首次启用私密备份须完成二次确认', 400, { errorCode: 'PRIVATE_CONFIRM_REQUIRED' });
          }
          let nextEff = '';
          if (nextOn) {
            const r = validateDemoPrivateFolder(
              String(body.privateParentPath || nextTarget).trim(),
              String(body.privateFolderName || ''),
              isGallery ? parsedGalHideDot : parsedNoteHideDot,
            );
            if (!r.ok) return errorResponse(r.error, 400, { errorCode: r.code });
            const intraErr = checkDemoIntraTaskPrivateConflict(taskType, nextTarget, r.effectivePath);
            if (intraErr) return errorResponse(intraErr, 400, { errorCode: 'PRIVATE_DIR_CONFLICT' });
            nextEff = r.effectivePath;
          }
          privChanged = nextOn !== prevOn ||
            (nextOn && normalizeDemoPathKey(nextEff) !== normalizeDemoPathKey(prevTask.privateEffectivePath));
          if (isGallery) {
            scopeChanged =
              differ(selectedAlbums, prevTask.selectedAlbumIds) ||
              differ(selectedShared, prevTask.selectedSharedAlbumIds) ||
              parsedMediaFilter !== (prevTask.mediaFilter || 'all') ||
              parsedPreset !== (prevTask.dirPreset || 'album_flat');
          } else {
            scopeChanged = Boolean(body.includeTodo ?? true) !== Boolean(prevTask.includeTodo ?? true);
          }
        } else if (taskType === 'sms') {
          scopeChanged = Boolean(body.smsIncludeLocked ?? true) !== Boolean(prevTask.smsIncludeLocked ?? true);
        }
        if (targetChanged || scopeChanged || privChanged) {
          return errorResponse('任务正在运行，请先停止后再修改目标目录、私密目录或备份范围', 409, {
            errorCode: 'TASK_RUNNING',
          });
        }
      }
      if (taskType === 'recorder') {
        const dirPreset = parsedPreset;
        const recTargetDir = String(body.targetDir || `${DEMO_DATA_ROOT}/小米云录音`);
        const recConflict = findDemoDirConflict(this.tasks, idx >= 0 ? id : '', recTargetDir, '');
        if (recConflict) {
          return errorResponse(
            `目标目录与任务「${recConflict.name}」存在路径重叠，所有备份任务均须使用互不嵌套的独立目录`,
            409,
            { errorCode: 'TASK_DIR_CONFLICT' },
          );
        }
        const recChanged = !prevTask || prevTask.accountId !== String(body.accountId || '') ||
          normalizeDemoPathKey(recTargetDir) !== normalizeDemoPathKey(prevTask.targetDir);
        if (recChanged && this.nonEmptyDirs.has(normalizeDemoPathKey(recTargetDir))) {
          return errorResponse('目标目录非空，新建任务或更改目录时须选择空目录或尚未创建的目录', 409, {
            errorCode: 'TASK_DIR_NOT_EMPTY',
          });
        }
        const task: MockTask = {
          id,
          name: String(body.name || '未命名录音任务'),
          accountId: String(body.accountId || ''),
          accountLabel: acct?.nickname || '演示账号',
          taskType: 'recorder',
          targetDir: String(body.targetDir || `${DEMO_DATA_ROOT}/小米云录音`),
          selectedAlbumIds: [],
          selectedSharedAlbumIds: [],
          selectedCategories: selectedCats,
          driveScope: 'all',
          selectedDriveFolderIds: [],
          includeDriveRootFiles: false,
          driveSyncMode: 'smart',
          includePrivateAlbum: false,
          privateParentPath: '',
          privateFolderName: '',
          privateHideDot: true,
          privateEffectivePath: '',
          dirPreset,
          mediaFilter: 'all',
          xmpSidecar: false,
          metadataSidecar: Boolean(body.metadataSidecar),
          audioTagBackfillMp3: Boolean(body.audioTagBackfillMp3),
          schedule: (body.schedule as MockTask['schedule']) || 'manual',
          dailyTime: String(body.dailyTime || '04:00'),
          speedLimitKBps: Number(body.speedLimitKBps || 0),
          exifBackfillJpeg: false,
          realtimeEnabled: false,
          enabled: Boolean(body.enabled ?? true),
          syncedCount: prevTask?.syncedCount ?? 0,
          failedCount: prevTask?.failedCount ?? 0,
          lastVerifySummary: prevTask?.lastVerifySummary ?? null,
          lastRunAt: prevTask?.lastRunAt ?? null,
          lastRunStatus: prevTask?.lastRunStatus ?? '',
          lastRunMessage: prevTask?.lastRunMessage ?? '',
          runtimeState: prevTask?.runtimeState ?? 'idle',
          progress: prevTask?.progress ?? null,
        };
        if (idx >= 0) this.tasks[idx] = { ...this.tasks[idx], ...task };
        else this.tasks.push(task);
        return jsonResponse({ ok: true, task: decorateDemoTask(task, this.tasks), privateEffectivePath: '', cursorReset: false });
      }
      if (taskType === 'drive') {
        const validModes = new Set(['smart', 'append_only', 'strict']);
        const driveSyncMode = validModes.has(String(body.driveSyncMode))
          ? (String(body.driveSyncMode) as MockTask['driveSyncMode'])
          : 'smart';
        const drvTargetDir = String(body.targetDir || `${DEMO_DATA_ROOT}/小米云盘`);
        const drvConflict = findDemoDirConflict(this.tasks, idx >= 0 ? id : '', drvTargetDir, '');
        if (drvConflict) {
          return errorResponse(
            `目标目录与任务「${drvConflict.name}」存在路径重叠，所有备份任务均须使用互不嵌套的独立目录`,
            409,
            { errorCode: 'TASK_DIR_CONFLICT' },
          );
        }
        const drvChanged = !prevTask || prevTask.accountId !== String(body.accountId || '') ||
          normalizeDemoPathKey(drvTargetDir) !== normalizeDemoPathKey(prevTask.targetDir);
        if (drvChanged && this.nonEmptyDirs.has(normalizeDemoPathKey(drvTargetDir))) {
          return errorResponse('目标目录非空，新建任务或更改目录时须选择空目录或尚未创建的目录', 409, {
            errorCode: 'TASK_DIR_NOT_EMPTY',
          });
        }
        const task: MockTask = {
          id,
          name: String(body.name || '未命名云盘任务'),
          accountId: String(body.accountId || ''),
          accountLabel: acct?.nickname || '演示账号',
          taskType: 'drive',
          targetDir: String(body.targetDir || `${DEMO_DATA_ROOT}/小米云盘`),
          selectedAlbumIds: [],
          selectedSharedAlbumIds: [],
          selectedCategories: [],
          driveScope,
          selectedDriveFolderIds: driveScope === 'selected' ? selectedDriveFolderIds : [],
          includeDriveRootFiles,
          driveSyncMode,
          includePrivateAlbum: false,
          privateParentPath: '',
          privateFolderName: '',
          privateHideDot: true,
          privateEffectivePath: '',
          dirPreset: 'album_flat',
          mediaFilter: 'all',
          xmpSidecar: false,
          metadataSidecar: false,
          audioTagBackfillMp3: false,
          schedule: (body.schedule as MockTask['schedule']) || 'manual',
          dailyTime: String(body.dailyTime || '05:00'),
          speedLimitKBps: Number(body.speedLimitKBps || 0),
          exifBackfillJpeg: false,
          realtimeEnabled: Boolean(body.realtimeEnabled),
          enabled: Boolean(body.enabled ?? true),
          syncedCount: prevTask?.syncedCount ?? 0,
          failedCount: prevTask?.failedCount ?? 0,
          lastVerifySummary: prevTask?.lastVerifySummary ?? null,
          lastRunAt: prevTask?.lastRunAt ?? null,
          lastRunStatus: prevTask?.lastRunStatus ?? '',
          lastRunMessage: prevTask?.lastRunMessage ?? '',
          runtimeState: prevTask?.runtimeState ?? 'idle',
          progress: prevTask?.progress ?? null,
        };
        if (idx >= 0) this.tasks[idx] = { ...this.tasks[idx], ...task };
        else this.tasks.push(task);
        return jsonResponse({ ok: true, task: decorateDemoTask(task, this.tasks), privateEffectivePath: '', cursorReset: false });
      }
      if (taskType === 'note' || taskType === 'contact' || taskType === 'sms' || taskType === 'calllog') {
        const defaultDirs: Record<string, string> = {
          note: `${DEMO_DATA_ROOT}/小米云笔记`,
          contact: `${DEMO_DATA_ROOT}/小米云通讯录`,
          sms: `${DEMO_DATA_ROOT}/小米云短信`,
          calllog: `${DEMO_DATA_ROOT}/小米云通话记录`,
        };
        const structTargetDir = String(body.targetDir || defaultDirs[taskType]);
        let privateEffectivePath = '';
        let incPrivNotes = false;
        let privHideDot = true;
        if (taskType === 'note') {
          incPrivNotes = parsedNoteIncPriv;
          privHideDot = parsedNoteHideDot;
          if (incPrivNotes) {
            const wasEnabled = Boolean(prevTask?.includePrivateNotes);
            if (!wasEnabled && !parsedNoteConfPriv) {
              return errorResponse('首次启用私密笔记备份须完成二次确认', 400, {
                errorCode: 'PRIVATE_CONFIRM_REQUIRED',
              });
            }
            const res = validateDemoPrivateFolder(
              String(body.privateParentPath || structTargetDir).trim(),
              String(body.privateFolderName || ''),
              privHideDot,
            );
            if (!res.ok) return errorResponse(res.error, 400, { errorCode: res.code });
            const intraErr = checkDemoIntraTaskPrivateConflict('note', structTargetDir, res.effectivePath);
            if (intraErr) return errorResponse(intraErr, 400, { errorCode: 'PRIVATE_DIR_CONFLICT' });
            privateEffectivePath = res.effectivePath;
          }
        }
        const structConflict = findDemoDirConflict(
          this.tasks,
          idx >= 0 ? id : '',
          structTargetDir,
          incPrivNotes ? privateEffectivePath : '',
        );
        if (structConflict) {
          return errorResponse(
            `目标目录或私密目录与任务「${structConflict.name}」存在路径重叠，所有备份任务均须使用互不嵌套的独立目录`,
            409,
            { errorCode: 'TASK_DIR_CONFLICT' },
          );
        }
        const structChanged = !prevTask || prevTask.accountId !== String(body.accountId || '') ||
          normalizeDemoPathKey(structTargetDir) !== normalizeDemoPathKey(prevTask.targetDir);
        if (structChanged && this.nonEmptyDirs.has(normalizeDemoPathKey(structTargetDir))) {
          return errorResponse('目标目录非空，新建任务或更改目录时须选择空目录或尚未创建的目录', 409, {
            errorCode: 'TASK_DIR_NOT_EMPTY',
          });
        }
        if (
          incPrivNotes &&
          privateEffectivePath &&
          (!prevTask?.includePrivateNotes ||
            normalizeDemoPathKey(privateEffectivePath) !== normalizeDemoPathKey(prevTask.privateEffectivePath)) &&
          this.nonEmptyDirs.has(normalizeDemoPathKey(privateEffectivePath))
        ) {
          return errorResponse('私密笔记目录非空，须选择空目录或尚未创建的目录', 409, {
            errorCode: 'TASK_DIR_NOT_EMPTY',
          });
        }
        const rawRet = body.contactSnapshotRetention;
        const retentionRaw = rawRet === undefined || rawRet === null || rawRet === '' ? 0 : Number(rawRet);
        if (
          taskType === 'contact' &&
          (typeof rawRet === 'boolean' || !Number.isInteger(retentionRaw) || retentionRaw < 0 || retentionRaw > 365)
        ) {
          return errorResponse('历史快照保留数量范围为 0 至 365', 400, { errorCode: 'TASK_INVALID_RETENTION' });
        }
        const task: MockTask = {
          id,
          name: String(body.name || `未命名${taskType}任务`),
          accountId: String(body.accountId || ''),
          accountLabel: acct?.nickname || '演示账号',
          taskType,
          targetDir: String(body.targetDir || defaultDirs[taskType]),
          selectedAlbumIds: [],
          selectedSharedAlbumIds: [],
          selectedCategories: [],
          driveScope: 'all',
          selectedDriveFolderIds: [],
          includeDriveRootFiles: false,
          driveSyncMode: 'smart',
          includeTodo: taskType === 'note' ? Boolean(body.includeTodo ?? true) : false,
          noteArchiveHistory: taskType === 'note' ? Boolean(body.noteArchiveHistory ?? true) : false,
          includePrivateNotes: taskType === 'note' ? Boolean(body.includePrivateNotes) : false,
          contactSnapshotRetention: taskType === 'contact' ? retentionRaw : 0,
          smsIncludeLocked: taskType === 'sms' ? Boolean(body.smsIncludeLocked ?? true) : false,
          smsExportMarkdown: taskType === 'sms' ? Boolean(body.smsExportMarkdown ?? true) : false,
          smsExportCsv: taskType === 'sms' ? Boolean(body.smsExportCsv ?? true) : false,
          smsLookupContacts: taskType === 'sms' ? Boolean(body.smsLookupContacts ?? true) : false,
          calllogExportCsv: taskType === 'calllog' ? Boolean(body.calllogExportCsv ?? true) : false,
          calllogLookupContacts: taskType === 'calllog' ? Boolean(body.calllogLookupContacts ?? true) : false,
          includePrivateAlbum: false,
          privateParentPath: incPrivNotes ? String(body.privateParentPath || structTargetDir).trim().replace(/\/+$/, '') : '',
          privateFolderName: incPrivNotes ? String(body.privateFolderName || '') : '',
          privateHideDot: privHideDot,
          privateEffectivePath,
          dirPreset: 'album_flat',
          mediaFilter: 'all',
          xmpSidecar: false,
          metadataSidecar: false,
          audioTagBackfillMp3: false,
          schedule: (body.schedule as MockTask['schedule']) || 'manual',
          dailyTime: String(body.dailyTime || '03:00'),
          speedLimitKBps: taskType === 'note' ? Number(body.speedLimitKBps || 0) : 0,
          exifBackfillJpeg: false,
          realtimeEnabled: taskType === 'calllog' ? false : Boolean(body.realtimeEnabled),
          enabled: Boolean(body.enabled ?? true),
          syncedCount: prevTask?.syncedCount ?? 0,
          failedCount: prevTask?.failedCount ?? 0,
          lastVerifySummary: prevTask?.lastVerifySummary ?? null,
          lastRunAt: prevTask?.lastRunAt ?? null,
          lastRunStatus: prevTask?.lastRunStatus ?? '',
          lastRunMessage: prevTask?.lastRunMessage ?? '',
          runtimeState: prevTask?.runtimeState ?? 'idle',
          progress: prevTask?.progress ?? null,
        };
        if (idx >= 0) this.tasks[idx] = { ...this.tasks[idx], ...task };
        else this.tasks.push(task);
        return jsonResponse({ ok: true, task: decorateDemoTask(task, this.tasks), privateEffectivePath, cursorReset: false });
      }
      const includePrivate = parsedGalIncPriv;
      const galTargetDir = String(body.targetDir || `${DEMO_DATA_ROOT}/小米云相册`);
      let privateEffectivePath = '';
      if (includePrivate) {
        const res = validateDemoPrivateFolder(
          String(body.privateParentPath || galTargetDir).trim(),
          String(body.privateFolderName || ''),
          parsedGalHideDot,
        );
        if (!res.ok) return errorResponse(res.error, 400, { errorCode: res.code });
        const intraErr = checkDemoIntraTaskPrivateConflict('gallery', galTargetDir, res.effectivePath);
        if (intraErr) return errorResponse(intraErr, 400, { errorCode: 'PRIVATE_DIR_CONFLICT' });
        privateEffectivePath = res.effectivePath;
      }
      const galConflict = findDemoDirConflict(
        this.tasks,
        idx >= 0 ? id : '',
        galTargetDir,
        includePrivate ? privateEffectivePath : '',
      );
      if (galConflict) {
        return errorResponse(
          `目标目录或私密目录与任务「${galConflict.name}」存在路径重叠，所有备份任务均须使用互不嵌套的独立目录`,
          409,
          { errorCode: 'TASK_DIR_CONFLICT' },
        );
      }
      const galChanged = !prevTask || prevTask.accountId !== String(body.accountId || '') ||
          normalizeDemoPathKey(galTargetDir) !== normalizeDemoPathKey(prevTask.targetDir);
      if (galChanged && this.nonEmptyDirs.has(normalizeDemoPathKey(galTargetDir))) {
        return errorResponse('目标目录非空，新建任务或更改目录时须选择空目录或尚未创建的目录', 409, {
          errorCode: 'TASK_DIR_NOT_EMPTY',
        });
      }
      if (
        includePrivate &&
        privateEffectivePath &&
        (!prevTask?.includePrivateAlbum ||
          normalizeDemoPathKey(privateEffectivePath) !== normalizeDemoPathKey(prevTask.privateEffectivePath)) &&
        this.nonEmptyDirs.has(normalizeDemoPathKey(privateEffectivePath))
      ) {
        return errorResponse('私密相册目录非空，须选择空目录或尚未创建的目录', 409, {
          errorCode: 'TASK_DIR_NOT_EMPTY',
        });
      }
      if (includePrivate && !prevTask?.includePrivateAlbum && !parsedGalConfPriv) {
        return errorResponse('首次启用私密相册备份须完成二次确认', 400, {
          errorCode: 'PRIVATE_CONFIRM_REQUIRED',
        });
      }
      const dirPreset = parsedPreset;
      const mediaFilter = parsedMediaFilter;
      const prevFilter = prevTask?.mediaFilter ?? 'all';
      const cursorReset = Boolean(prevTask && prevFilter !== 'all' && prevFilter !== mediaFilter);
      const task: MockTask = {
        id,
        name: String(body.name || '未命名任务'),
        accountId: String(body.accountId || ''),
        accountLabel: acct?.nickname || '演示账号',
        taskType: 'gallery',
        targetDir: String(body.targetDir || `${DEMO_DATA_ROOT}/小米云相册`),
        selectedAlbumIds: selectedAlbums,
        selectedSharedAlbumIds: selectedShared,
        selectedCategories: [],
        driveScope: 'all',
        selectedDriveFolderIds: [],
        includeDriveRootFiles: false,
        driveSyncMode: 'smart',
        includePrivateAlbum: includePrivate,
        privateParentPath: includePrivate ? String(body.privateParentPath || galTargetDir).trim().replace(/\/+$/, '') : '',
        privateFolderName: includePrivate ? String(body.privateFolderName || '') : '',
        privateHideDot: parsedGalHideDot,
        privateEffectivePath,
        dirPreset,
        mediaFilter,
        xmpSidecar: Boolean(body.xmpSidecar),
        metadataSidecar: false,
        audioTagBackfillMp3: false,
        schedule: (body.schedule as MockTask['schedule']) || 'manual',
        dailyTime: String(body.dailyTime || '03:00'),
        speedLimitKBps: Number(body.speedLimitKBps || 0),
        exifBackfillJpeg: Boolean(body.exifBackfillJpeg),
        realtimeEnabled: Boolean(body.realtimeEnabled),
        enabled: Boolean(body.enabled ?? true),
        syncedCount: prevTask?.syncedCount ?? 0,
        failedCount: prevTask?.failedCount ?? 0,
        lastVerifySummary: prevTask?.lastVerifySummary ?? null,
        lastRunAt: prevTask?.lastRunAt ?? null,
        lastRunStatus: prevTask?.lastRunStatus ?? '',
        lastRunMessage: prevTask?.lastRunMessage ?? '',
        runtimeState: prevTask?.runtimeState ?? 'idle',
        progress: prevTask?.progress ?? null,
      };
      if (idx >= 0) this.tasks[idx] = { ...this.tasks[idx], ...task };
      else this.tasks.push(task);
      return jsonResponse({ ok: true, task: decorateDemoTask(task, this.tasks), privateEffectivePath, cursorReset });
    }

    if (m === 'POST' && p === '/api/tasks/delete') {
      const body = req.bodyJson<{ taskId?: string }>();
      this.tasks = this.tasks.filter((t) => t.id !== body.taskId);
      if (body.taskId) {
        this.failedByTask.delete(body.taskId);
        this.verifyReports.delete(body.taskId);
      }
      return jsonResponse({ ok: true, deleted: true });
    }

    if (m === 'POST' && p === '/api/tasks/verify') {
      const body = req.bodyJson<{ taskId?: string; mode?: string }>();
      const task = this.tasks.find((t) => t.id === body.taskId);
      if (!task) return errorResponse('任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
      const mode = body.mode === 'deep' ? 'deep' : 'quick';
      const now = Math.floor(Date.now() / 1000);
      const sampleItems =
        task.taskType === 'recorder'
          ? [
              {
                itemId: 'demo_rec_miss_1',
                albumId: 'phonecall',
                isShared: false,
                fileName: '演示联系人_20261201101500.mp3',
                relPath: '通话录音/2026-12/演示联系人_20261201101500.mp3',
                logicalPath: `${task.targetDir}/通话录音/2026-12/演示联系人_20261201101500.mp3`,
                status: 'missing',
                expectedSize: 512000,
                actualSize: null,
                suspectedCorrupted: false,
                defaultAction: 'redownload',
              },
              {
                itemId: 'demo_rec_del_1',
                albumId: 'recorder',
                isShared: false,
                fileName: '会议纪要_20261118.m4a',
                relPath: '普通录音/2026-11/会议纪要_20261118.m4a',
                logicalPath: `${task.targetDir}/普通录音/2026-11/会议纪要_20261118.m4a`,
                status: 'size_mismatch',
                expectedSize: 2048000,
                actualSize: 1024000,
                suspectedCorrupted: false,
                cloudDeleted: true,
                error: '云端录音已删除（50202），无法补拉；本地文件已保留',
                defaultAction: 'skip',
              },
            ]
          : task.taskType === 'drive'
            ? [
                {
                  itemId: 'demo_drv_miss_1',
                  albumId: 'drv_demo_work',
                  isShared: false,
                  fileName: '季度汇报.pdf',
                  relPath: '工作文档/季度汇报.pdf',
                  logicalPath: `${task.targetDir}/工作文档/季度汇报.pdf`,
                  status: 'missing',
                  expectedSize: 2097152,
                  actualSize: null,
                  suspectedCorrupted: false,
                  defaultAction: 'redownload',
                },
              ]
            : task.taskType === 'note' ||
                task.taskType === 'contact' ||
                task.taskType === 'sms' ||
                task.taskType === 'calllog'
              ? [
                  {
                    itemId: `demo_${task.taskType}_miss_1`,
                    albumId: task.taskType,
                    isShared: false,
                    fileName:
                      task.taskType === 'note'
                        ? 'todos.md'
                        : task.taskType === 'contact'
                          ? 'contacts_latest.vcf'
                          : task.taskType === 'sms'
                            ? 'sms_archive.json'
                            : 'calllog_archive.json',
                    relPath:
                      task.taskType === 'note'
                        ? 'todos/todos.md'
                        : task.taskType === 'contact'
                          ? 'contacts_latest.vcf'
                          : task.taskType === 'sms'
                            ? 'sms_archive.json'
                            : 'calllog_archive.json',
                    logicalPath: `${task.targetDir}/${
                      task.taskType === 'note'
                        ? 'todos/todos.md'
                        : task.taskType === 'contact'
                          ? 'contacts_latest.vcf'
                          : task.taskType === 'sms'
                            ? 'sms_archive.json'
                            : 'calllog_archive.json'
                    }`,
                    status: 'missing',
                    expectedSize: 4096,
                    actualSize: null,
                    suspectedCorrupted: false,
                    defaultAction: 'redownload',
                  },
                ]
            : [
              {
                itemId: 'demo_miss_1',
                albumId: '1',
                isShared: false,
                fileName: 'IMG_20261201_101500.jpg',
                relPath: '相机/IMG_20261201_101500.jpg',
                logicalPath: `${task.targetDir}/相机/IMG_20261201_101500.jpg`,
                status: 'missing',
                expectedSize: 4120000,
                actualSize: null,
                suspectedCorrupted: false,
                defaultAction: 'redownload',
              },
              {
                itemId: 'demo_corrupt_1',
                albumId: '1',
                isShared: false,
                fileName: 'IMG_20261203_184022.jpg',
                relPath: '相机/IMG_20261203_184022.jpg',
                logicalPath: `${task.targetDir}/相机/IMG_20261203_184022.jpg`,
                status: mode === 'deep' ? 'sha1_mismatch' : 'size_mismatch',
                expectedSize: 5452595,
                actualSize: 65536,
                suspectedCorrupted: true,
                defaultAction: 'overwrite',
              },
              {
                itemId: 'demo_edited_1',
                albumId: '1',
                isShared: false,
                fileName: 'IMG_20261205_091100.jpg',
                relPath: '相机/IMG_20261205_091100.jpg',
                logicalPath: `${task.targetDir}/相机/IMG_20261205_091100.jpg`,
                status: mode === 'deep' ? 'sha1_mismatch' : 'size_mismatch',
                expectedSize: 3250585,
                actualSize: 3565158,
                suspectedCorrupted: false,
                defaultAction: 'skip',
              },
            ];
      const missingCount = sampleItems.filter((it) => it.status === 'missing').length;
      const mismatchCount = sampleItems.filter((it) => it.status !== 'missing').length;
      const suspectedCorruptedCount = sampleItems.filter((it) => it.suspectedCorrupted).length;
      const report = {
        taskId: task.id,
        mode,
        status: 'succeeded',
        checkedAt: now,
        totalChecked: task.syncedCount || sampleItems.length,
        okCount: Math.max(0, (task.syncedCount || sampleItems.length) - sampleItems.length),
        missingCount,
        mismatchCount,
        suspectedCorruptedCount,
        unreadableCount: 0,
        prunedDeletedCount: 0,
        truncated: false,
        items: sampleItems,
      };
      this.verifyReports.set(task.id, report);
      const { items: _omit, ...summary } = report;
      void _omit;
      task.lastVerifySummary = summary;
      this.runs.unshift({
        runId: this.allocateRunId(),
        taskId: task.id,
        accountId: task.accountId,
        taskName: task.name,
        triggerType: 'verify',
        status: 'partial',
        startedAt: now - 3,
        finishedAt: now,
        downloadedCount: 0,
        skippedCount: summary.okCount,
        failedCount: sampleItems.length,
        bytesTransferred: 0,
        message: `${mode === 'deep' ? '深度校验' : '快速校验'}发现 ${sampleItems.length} 项异常：缺失 ${missingCount}，不匹配 ${mismatchCount}（疑似损坏 ${suspectedCorruptedCount}）`,
      });
      return jsonResponse({ ok: true, queued: true, taskId: task.id, mode: 'verify' });
    }

    if (m === 'GET' && p === '/api/tasks/verify-report') {
      const taskId = req.searchParams.get('taskId') || '';
      return jsonResponse({ ok: true, taskId, report: this.verifyReports.get(taskId) ?? null });
    }

    if (m === 'POST' && p === '/api/tasks/repair') {
      const body = req.bodyJson<{ taskId?: string; actions?: Array<{ itemId?: string; action?: string }> }>();
      const task = this.tasks.find((t) => t.id === body.taskId);
      if (!task) return errorResponse('任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
      const actions = Array.isArray(body.actions) ? body.actions : [];
      if (actions.length === 0) {
        return errorResponse('请至少勾选一项要补拉或处理的文件', 400, { errorCode: 'REPAIR_NO_ACTIONS' });
      }
      const allForget = actions.every((a) => String(a.action || '') === 'forget');
      if (!allForget) {
        const rConflict = findDemoDirConflict(
          this.tasks,
          task.id,
          task.targetDir,
          task.includePrivateAlbum || task.includePrivateNotes ? task.privateEffectivePath : '',
        );
        if (rConflict) {
          return errorResponse(
            `目标目录或私密目录与任务「${rConflict.name}」存在路径重叠，请先调整为独立目录后再补拉`,
            409,
            { errorCode: 'TASK_DIR_CONFLICT' },
          );
        }
      }
      const forgetIds = new Set(
        actions
          .filter((a) => String(a.action || '') === 'forget')
          .map((a) => String(a.itemId || ''))
          .filter(Boolean),
      );
      const actedIds = new Set(actions.map((a) => String(a.itemId || '')).filter(Boolean));
      const repairedCount = Math.max(0, actedIds.size - forgetIds.size);
      const existing = this.verifyReports.get(task.id);
      if (existing && Array.isArray(existing.items)) {
        const prevItems = existing.items as Array<Record<string, unknown>>;
        const removedForgetCount = prevItems.filter((it) => forgetIds.has(String(it.itemId || ''))).length;
        const remaining = prevItems.filter((it) => !actedIds.has(String(it.itemId || '')));
        const missingCount = remaining.filter((it) => it.status === 'missing').length;
        const mismatchCount = remaining.filter((it) => it.status === 'size_mismatch' || it.status === 'sha1_mismatch').length;
        const suspectedCorruptedCount = remaining.filter((it) => Boolean(it.suspectedCorrupted)).length;
        const unreadableCount = remaining.filter((it) => it.status === 'unreadable').length;
        const totalChecked = Math.max(0, Number(existing.totalChecked || 0) - removedForgetCount);
        const prunedDeletedCount = Number(existing.prunedDeletedCount || 0) + removedForgetCount;
        const updated = {
          ...existing,
          items: remaining,
          totalChecked,
          prunedDeletedCount,
          missingCount,
          mismatchCount,
          suspectedCorruptedCount,
          unreadableCount,
          okCount: Math.max(0, totalChecked - missingCount - mismatchCount - unreadableCount),
        };
        this.verifyReports.set(task.id, updated);
        const { items: _omit2, ...summary } = updated;
        void _omit2;
        task.lastVerifySummary = summary;
      }
      const now = Math.floor(Date.now() / 1000);
      this.runs.unshift({
        runId: this.allocateRunId(),
        taskId: task.id,
        accountId: task.accountId,
        taskName: task.name,
        triggerType: 'repair',
        status: 'succeeded',
        startedAt: now - 4,
        finishedAt: now,
        downloadedCount: repairedCount,
        skippedCount: forgetIds.size,
        failedCount: 0,
        bytesTransferred: repairedCount * 4 * 1024 * 1024,
        message:
          forgetIds.size > 0
            ? `异常补拉完成：成功 ${repairedCount}，跳过 ${forgetIds.size}，失败 0（已清理失效记录 ${forgetIds.size} 项）`
            : `异常补拉完成：成功 ${repairedCount}，跳过 0，失败 0`,
      });
      return jsonResponse({ ok: true, queued: true, taskId: task.id, mode: 'repair' });
    }

    if (m === 'POST' && (p === '/api/tasks/run' || p === '/api/tasks/retry-failed')) {
      const body = req.bodyJson<{ taskId?: string }>();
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
      const now = Math.floor(Date.now() / 1000);
      task.lastRunAt = now;
      task.lastRunStatus = 'succeeded';
      if (p === '/api/tasks/retry-failed') {
        this.failedByTask.set(task.id, []);
        task.failedCount = 0;
        task.lastRunMessage = '失败项重试完成：全部已恢复';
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
        downloadedCount: p.includes('retry') ? 1 : 3,
        skippedCount: p.includes('retry') ? 0 : 12,
        failedCount: 0,
        bytesTransferred: 18 * 1024 * 1024,
        message: task.lastRunMessage,
      });
      return jsonResponse({ ok: true, queued: true, taskId: task.id });
    }

    if (m === 'POST' && p === '/api/tasks/stop') {
      return jsonResponse({ ok: true, stopped: true });
    }

    if (m === 'GET' && p === '/api/tasks/failed') {
      const taskId = req.searchParams.get('taskId') || '';
      return jsonResponse({ ok: true, taskId, items: this.failedByTask.get(taskId) || [] });
    }

    if (m === 'POST' && p === '/api/tasks/clear-failed') {
      const body = req.bodyJson<{ taskId?: string }>();
      if (body.taskId) {
        this.failedByTask.set(body.taskId, []);
        const task = this.tasks.find((t) => t.id === body.taskId);
        if (task) task.failedCount = 0;
      }
      return jsonResponse({ ok: true, cleared: 1 });
    }

    if (m === 'GET' && p === '/api/runs') {
      return jsonResponse({ ok: true, runs: this.runs });
    }

    return errorResponse(`Unsupported micloudbackup endpoint: ${m} ${p}`, 404);
  }
}
