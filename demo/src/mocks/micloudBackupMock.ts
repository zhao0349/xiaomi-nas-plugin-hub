import { errorResponse, jsonResponse, type DemoEndpointHandler, type DemoRequestContext } from './types';
import { isRebuildConflict, type RebuildDecision, type RebuildEntry, type RebuildSnapshot } from '../../../frontend/src/workbenches/micloudbackup/rebuildState';

interface DemoRebuild {
  task: Record<string, unknown>;
  snapshot: RebuildSnapshot;
  polls: number;
  finishing?: boolean;
}
const REBUILD_ENTRY_FIXTURE: readonly RebuildEntry[] = [
  { relPath: '演示目录/已对应.txt', status: 'identical', hasLocal: true },
  { relPath: '演示目录/云端新增.txt', status: 'cloud_only', hasLocal: false },
  { relPath: '演示目录/本地独有.txt', status: 'local_only', hasLocal: true },
  { relPath: '演示目录/版本不同.txt', status: 'different', hasLocal: true,
    allowedDecisions: ['keep_cloud', 'keep_local', 'keep_both'], reason: '本地与云端摘要不同（合成样本）' },
  { relPath: '演示目录/无云端摘要.json', status: 'unknown', hasLocal: true,
    allowedDecisions: ['keep_local'], reason: '云端没有可验证的摘要，不能判为内容相同' },
  { relPath: '演示目录/同名项目', status: 'type_conflict', hasLocal: true,
    allowedDecisions: ['keep_local'], reason: '本地目录与云端文件同名' },
];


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
  rebuildReviewRequired?: boolean;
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
  if (task.rebuildReviewRequired) {
    return { ...task, blockedCode: 'REBUILD_REVIEW_REQUIRED', blockedReason: '原位重建离线样板任务：保持停用，不能启动真实同步。' };
  }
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

// Synthetic demo challenge only: never requests or solves Xiaomi's real CAPTCHA.
function demoCaptchaImage(code: string): string {
  return 'data:image/svg+xml;base64,' + btoa(
    '<svg xmlns="http://www.w3.org/2000/svg" width="128" height="44" viewBox="0 0 128 44">' +
    '<rect width="128" height="44" rx="6" fill="#eef2f5"/>' +
    '<path d="M5 35L123 9M5 13L123 29" stroke="#b7c4cf"/>' +
    '<text x="64" y="30" font-size="23" font-family="monospace" text-anchor="middle" fill="#203040">' +
    code + '</text></svg>',
  );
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

interface DemoPasswordFlow {
  account: string;
  code: string;
  updatedAt: number;
  reloginId?: string;
  phase: 'captcha' | 'twofa';
  channel?: 'device_push' | 'device_code' | 'phone' | 'email';
  sent?: boolean;
  pushPolls?: number;
  followup?: boolean;
  cooldowns?: Partial<Record<'phone' | 'email', number>>;
}

const demoTwofaMethods = [
  { channel: 'device_push', label: '其他小米设备确认', maskedTarget: 'Xiaomi 14 Pro (演示)', devices: ['Xiaomi 14 Pro (演示)'] },
  { channel: 'phone', label: '手机短信验证码', maskedTarget: '138****0000', devices: [] },
  { channel: 'email', label: '邮箱验证码', maskedTarget: 'd***@example.com', devices: [] },
] as const;

function demoChallenge(flowId: string, flow: DemoPasswordFlow) {
  const availableChannels = demoTwofaMethods.filter((item) => !flow.followup || item.channel === 'email');
  const active = availableChannels.find((item) => item.channel === flow.channel) || availableChannels[0];
  const until = active.channel === 'device_push' ? 0 : flow.cooldowns?.[active.channel] || 0;
  const seconds = Math.ceil((until - Date.now()) / 1000);
  return {
    ok: true, status: 'twofa_required', flowId, ...active, challengeSent: !!flow.sent, availableChannels,
    ...(flow.sent && seconds > 0 ? { resendCooldownSec: seconds } : {}),
  };
}

// An explicit synthetic account fixture keeps the ordinary one-step demo intact.
function nextDemoChallenge(flowId: string, flow: DemoPasswordFlow) {
  if (flow.followup || !flow.account.toLowerCase().includes('2fa-chain')) return null;
  flow.followup = true;
  flow.sent = false;
  flow.channel = 'email';
  flow.cooldowns = {};
  flow.updatedAt = Date.now();
  return demoChallenge(flowId, flow);
}

export class MiCloudBackupMock implements DemoEndpointHandler {
  private accounts: MockAccount[] = [];
  private tasks: MockTask[] = [];
  private runs: Array<Record<string, unknown>> = [];
  private runHistoryLimit: 30 | 50 | 100 = 30;
  private failedByTask = new Map<string, Array<Record<string, unknown>>>();
  private verifyReports = new Map<string, Record<string, unknown>>();
  private dirs = new Set<string>();
  private nonEmptyDirs = new Set<string>();
  private rebuild: DemoRebuild | null = null;
  private qrFlows = new Map<string, { polls: number; createdAt: number; reloginId?: string }>();
  private passwordFlows = new Map<string, DemoPasswordFlow>();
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
    this.runHistoryLimit = 30;
    this.qrFlows.clear();
    this.passwordFlows.clear();
    this.rebuild = null;
    this.dirs = new Set<string>([
      `${DEMO_DATA_ROOT}/小米云相册`,
      `${DEMO_DATA_ROOT}/小米云相册/备用`,
      `${DEMO_DATA_ROOT}/小米云录音`,
      `${DEMO_DATA_ROOT}/小米云盘`,
      `${DEMO_DATA_ROOT}/我的照片`,
      `${DEMO_DATA_ROOT}/原位重建演示目录`,
    ]);
    this.nonEmptyDirs = new Set<string>([
      normalizeDemoPathKey(`${DEMO_DATA_ROOT}/小米云相册`),
      normalizeDemoPathKey(`${DEMO_DATA_ROOT}/小米云录音`),
      normalizeDemoPathKey(`${DEMO_DATA_ROOT}/小米云盘`),
      normalizeDemoPathKey(`${DEMO_DATA_ROOT}/我的照片`),
      normalizeDemoPathKey(`${DEMO_DATA_ROOT}/原位重建演示目录`),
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
    return this.handleRequest(req, 'normal');
  }

  private async rebuildRoute(req: DemoRequestContext): Promise<Response> {
    const action = req.path.slice('/api/tasks/rebuild/'.length);
    const body = req.bodyJson<Record<string, unknown>>();
    const snapshotResponse = (sample: DemoRebuild) => jsonResponse({ ok: true, ...sample.snapshot });
    const taskRequest = (task: Record<string, unknown>): DemoRequestContext => ({
      ...req, path: '/api/tasks/save', method: 'POST', bodyJson: <T>() => task as T,
    });
    const validate = async (task: Record<string, unknown>) => {
      const account = this.accounts.find(a => a.accountId === task.accountId && a.status === 'ok');
      const root = typeof task.targetDir === 'string' ? normalizeDemoPathKey(task.targetDir) : '';
      if (!account || !this.nonEmptyDirs.has(root) || task.id || task.includePrivateNotes || task.includePrivateAlbum ||
          !['gallery', 'recorder', 'drive'].includes(String(task.taskType))) {
        return errorResponse('离线样板仅支持已连接账号名下的单个非空普通目标目录', 409, { errorCode: 'REBUILD_UNSUPPORTED' });
      }
      return this.handleRequest(taskRequest(task), 'preview');
    };
    if (action === 'preview' && req.method === 'POST') {
      if (!body.task || typeof body.task !== 'object' || Array.isArray(body.task)) {
        return errorResponse('缺少新建任务配置', 400);
      }
      const task = JSON.parse(JSON.stringify(body.task)) as Record<string, unknown>;
      const checked = await validate(task);
      if (!checked.ok) return checked;
      if (this.rebuild && ['scanning', 'applying'].includes(this.rebuild.snapshot.state)) {
        return errorResponse('已有原位重建正在进行，请稍后重试', 409, { errorCode: 'REBUILD_BUSY' });
      }
      const previewId = `rebuild_demo_${this.seq++}`;
      const sample: DemoRebuild = { task, polls: 0, snapshot: { previewId, state: 'scanning',
        progress: { scanned: 0, total: REBUILD_ENTRY_FIXTURE.length } } };
      this.rebuild = sample;
      return snapshotResponse(sample);
    }
    const previewId = String(req.method === 'GET' ? req.searchParams.get('previewId') ?? '' : body.previewId ?? '');
    const sample = this.rebuild;
    if (!sample || sample.snapshot.previewId !== previewId) {
      return errorResponse('预览已过期，请重新扫描', 409, { errorCode: 'REBUILD_PREVIEW_EXPIRED' });
    }
    if (sample.snapshot.state === 'ready' && (sample.snapshot.expiresAt ?? 0) <= Math.floor(Date.now() / 1000)) {
      sample.snapshot = { previewId, state: 'expired' };
    }
    if (action === 'status' && req.method === 'GET') {
      if (sample.snapshot.state === 'scanning' && ++sample.polls >= 2) {
        sample.snapshot = { ...sample.snapshot, state: 'ready', complete: true, expiresAt: Math.floor(Date.now() / 1000) + 900,
          evidenceStatus: 'none', entries: [...REBUILD_ENTRY_FIXTURE], issues: [],
          progress: { scanned: REBUILD_ENTRY_FIXTURE.length, total: REBUILD_ENTRY_FIXTURE.length } };
      } else if (sample.snapshot.state === 'scanning') {
        sample.snapshot.progress = { scanned: 3, total: REBUILD_ENTRY_FIXTURE.length };
      } else if (sample.snapshot.state === 'applying' && !sample.finishing && ++sample.polls >= 2) {
        sample.finishing = true;
        const checked = await validate(sample.task);
        if (!checked.ok) {
          sample.snapshot = { ...sample.snapshot, state: 'expired', error: '任务归属或目标目录已变化，请重新扫描' };
        } else {
          // Only this private simulated execution can create a disabled sample
          // in the existing folder. Ordinary tasks/save never bypasses its guard.
          const config = { ...sample.task, enabled: false, schedule: 'manual', realtimeEnabled: false };
          const saved = await this.handleRequest(taskRequest(config), 'confirm');
          if (!saved.ok) {
            sample.snapshot = { ...sample.snapshot, state: 'failed', error: '离线样板未能创建任务' };
          } else {
            const { task } = (await saved.json()) as { task: MockTask };
            const retainedCount = REBUILD_ENTRY_FIXTURE.filter(entry => entry.status === 'local_only' || isRebuildConflict(entry.status)).length;
            sample.snapshot = { ...sample.snapshot, state: 'completed', taskId: task.id, retainedCount,
              progress: { scanned: REBUILD_ENTRY_FIXTURE.length, total: REBUILD_ENTRY_FIXTURE.length } };
          }
        }
      } else if (sample.snapshot.state === 'applying') {
        sample.snapshot.progress = { scanned: 3, total: REBUILD_ENTRY_FIXTURE.length };
      }
      return snapshotResponse(sample);
    }
    if (action === 'cancel' && req.method === 'POST' && !sample.finishing && ['scanning','ready','applying'].includes(sample.snapshot.state)) {
      sample.snapshot = { ...sample.snapshot, state: 'cancelled' };
      return snapshotResponse(sample);
    }
    if (action === 'confirm' && req.method === 'POST') {
      if (sample.snapshot.state !== 'ready' || sample.snapshot.complete !== true) {
        return errorResponse('当前预览无法确认，请重新扫描', 409, { errorCode: 'REBUILD_CHANGED' });
      }
      const raw = body.decisions;
      if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return errorResponse('必须提供冲突处理方式', 400);
      const choices = raw as Record<string, RebuildDecision>;
      const conflicts = REBUILD_ENTRY_FIXTURE.filter(entry => isRebuildConflict(entry.status));
      if (Object.keys(choices).some(key => key !== '*' && !conflicts.some(entry => entry.relPath === key)) ||
          Object.values(choices).some(value => !['keep_cloud','keep_local','keep_both'].includes(value)) ||
          conflicts.some(entry => !entry.allowedDecisions?.includes(choices[entry.relPath] ?? choices['*']))) {
        return errorResponse('冲突处理方式不完整或与扫描结果不匹配', 400, { errorCode: 'REBUILD_INVALID_DECISIONS' });
      }
      const checked = await validate(sample.task);
      if (!checked.ok) {
        sample.snapshot = { ...sample.snapshot, state: 'expired' };
        return errorResponse('目录或账号状态已变化，请重新扫描', 409, { errorCode: 'REBUILD_CHANGED' });
      }
      if (this.rebuild !== sample || sample.snapshot.state !== 'ready') return errorResponse('预览已被确认或取消', 409, { errorCode: 'REBUILD_CHANGED' });
      sample.polls = 0;
      sample.snapshot = { previewId, state: 'applying', progress: { scanned: 0, total: REBUILD_ENTRY_FIXTURE.length } };
      return snapshotResponse(sample);
    }
    return errorResponse('当前状态不允许该重建操作', 409, { errorCode: 'REBUILD_CHANGED' });
  }

  private async handleRequest(req: DemoRequestContext, mode: 'normal' | 'preview' | 'confirm'): Promise<Response> {
    const p = req.path;
    const m = req.method;
    if (p.startsWith('/api/tasks/rebuild/')) return this.rebuildRoute(req);

    if (m === 'GET' && p === '/api/state') {
      const active = this.tasks.find((t) => t.runtimeState === 'running');
      const accounts = this.accounts.map((acct) => this.formatAccount(acct));
      return jsonResponse({
        ok: true,
        defaultDataRoot: DEMO_DATA_ROOT,
        inPlaceRebuildAvailable: true,
        runHistoryLimit: this.runHistoryLimit,
        queue: { activeTaskId: active?.id ?? null, queuedTaskIds: [] },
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

    if (m === 'POST' && p === '/api/accounts/login-password/captcha-refresh') {
      const body = req.bodyJson<{ flowId?: string }>();
      const flowId = String(body.flowId || '').trim();
      const flow = this.passwordFlows.get(flowId);
      if (!flow || flow.phase !== 'captcha' || Date.now() - flow.updatedAt > 600000) {
        this.passwordFlows.delete(flowId);
        return errorResponse('登录验证会话已失效，请重新登录', 404, { errorCode: 'LOGIN_FLOW_NOT_FOUND' });
      }
      flow.code = `D${String(this.seq++).padStart(3, '0')}`;
      flow.updatedAt = Date.now();
      return jsonResponse({ ok: true, flowId, captchaDataUrl: demoCaptchaImage(flow.code) });
    }

    if (m === 'POST' && p === '/api/accounts/login-password/cancel') {
      const body = req.bodyJson<{ flowId?: string }>();
      if (body.flowId) this.passwordFlows.delete(String(body.flowId).trim());
      return jsonResponse({ ok: true, cancelled: true });
    }

    if (m === 'POST' && p === '/api/accounts/login-password/twofa-select') {
      const body = req.bodyJson<{ flowId?: string; channel?: string }>();
      const flowId = String(body.flowId || '').trim();
      const channel = String(body.channel || '').trim() as 'device_push' | 'phone' | 'email';
      const flow = this.passwordFlows.get(flowId);
      if (!flow || flow.phase !== 'twofa' || Date.now() - flow.updatedAt > 600000) {
        this.passwordFlows.delete(flowId);
        return errorResponse('登录验证会话已失效，请重新登录', 404, { errorCode: 'LOGIN_FLOW_NOT_FOUND' });
      }
      if (!demoChallenge(flowId, flow).availableChannels.some((c) => c.channel === channel)) {
        return errorResponse('所选二次验证方式不可用', 400, { errorCode: 'LOGIN_INVALID_INPUT' });
      }
      const priorTicket = flow.sent === true && (flow.channel === 'phone' || flow.channel === 'email');
      flow.updatedAt = Date.now();
      if (channel === 'phone' || channel === 'email') {
        flow.cooldowns ??= {};
        const remaining = Math.ceil(((flow.cooldowns[channel] || 0) - flow.updatedAt) / 1000);
        if (remaining > 0) {
          const error = `二次验证码发送过于频繁，请等待 ${remaining} 秒后重试`;
          if (priorTicket) {
            return jsonResponse({
              ...demoChallenge(flowId, flow),
              ...(flow.channel !== channel ? { sendError: error + '。可尝试输入此前收到的验证码' } : {}),
            });
          }
          flow.channel = channel;
          flow.sent = false;
          flow.pushPolls = 0;
          return errorResponse(error, 429, { errorCode: 'LOGIN_2FA_SEND_FAILED' });
        }
        flow.cooldowns[channel] = flow.updatedAt + 30_000;
      }
      flow.channel = channel;
      flow.sent = true;
      flow.pushPolls = 0;
      return jsonResponse(demoChallenge(flowId, flow));
    }

    if (m === 'GET' && p === '/api/accounts/login-password/twofa-status') {
      const flowId = (req.searchParams.get('flowId') || '').trim();
      const flow = this.passwordFlows.get(flowId);
      if (!flow || flow.phase !== 'twofa' || Date.now() - flow.updatedAt > 600000) {
        this.passwordFlows.delete(flowId);
        return errorResponse('登录验证会话已失效，请重新登录', 404, { errorCode: 'LOGIN_FLOW_NOT_FOUND' });
      }
      if (flow.followup && !flow.sent) {
        return jsonResponse({ ok: true, flowId, channel: flow.channel, status: 'twofa_required', challenge: demoChallenge(flowId, flow), error: null, account: null });
      }
      if (!flow.sent || flow.channel !== 'device_push') {
        return jsonResponse({ ok: true, flowId, channel: flow.channel, status: 'idle', error: null, account: null });
      }
      flow.pushPolls = (flow.pushPolls || 0) + 1;
      if (flow.pushPolls < 2) {
        return jsonResponse({ ok: true, flowId, channel: flow.channel || 'device_push', status: 'waiting', error: null, account: null });
      }
      const next = nextDemoChallenge(flowId, flow);
      if (next) return jsonResponse({ ok: true, flowId, channel: flow.channel, status: 'twofa_required', challenge: next, error: null, account: null });
      const reloginId = flow.reloginId;
      this.passwordFlows.delete(flowId);
      const now = Math.floor(Date.now() / 1000);
      const existingIdx = reloginId ? this.accounts.findIndex((a) => a.accountId === reloginId) : -1;
      let savedAcct: MockAccount;
      if (existingIdx >= 0) {
        savedAcct = { ...this.accounts[existingIdx], status: 'ok', loginMethod: 'password', lastCheckAt: now, lastError: '' };
        this.accounts[existingIdx] = savedAcct;
      } else {
        savedAcct = {
          accountId: `mi_demo_${this.seq++}`,
          maskedUserId: '***7777',
          nickname: '密码登录账号（演示）',
          status: 'ok',
          loginMethod: 'password',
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
      return jsonResponse({ ok: true, flowId, channel: 'device_push', status: 'completed', error: null, account: this.formatAccount(savedAcct) });
    }

    if (m === 'POST' && p === '/api/accounts/login-password/verify') {
      const body = req.bodyJson<{ flowId?: string; code?: string }>();
      const flowId = String(body.flowId || '').trim();
      const flow = this.passwordFlows.get(flowId);
      if (!flow || flow.phase !== 'twofa' || Date.now() - flow.updatedAt > 600000) {
        this.passwordFlows.delete(flowId);
        return errorResponse('登录验证会话已失效，请重新登录', 404, { errorCode: 'LOGIN_FLOW_NOT_FOUND' });
      }
      if (!flow.sent || flow.channel === 'device_push') {
        return errorResponse('请先选择验证方式并发送验证码', 400, { errorCode: 'LOGIN_INVALID_INPUT' });
      }
      if (String(body.code || '').trim() !== '123456') {
        return errorResponse('二次验证码错误或已过期，请核对后重试（演示验证码：123456）', 400, {
          errorCode: 'LOGIN_2FA_WRONG',
        });
      }
      const next = nextDemoChallenge(flowId, flow);
      if (next) return jsonResponse(next);
      const reloginId = flow.reloginId;
      this.passwordFlows.delete(flowId);
      const now = Math.floor(Date.now() / 1000);
      const existingIdx = reloginId ? this.accounts.findIndex((a) => a.accountId === reloginId) : -1;
      let savedAcct: MockAccount;
      if (existingIdx >= 0) {
        savedAcct = { ...this.accounts[existingIdx], status: 'ok', loginMethod: 'password', lastCheckAt: now, lastError: '' };
        this.accounts[existingIdx] = savedAcct;
      } else {
        savedAcct = {
          accountId: `mi_demo_${this.seq++}`,
          maskedUserId: '***7777',
          nickname: '密码登录账号（演示）',
          status: 'ok',
          loginMethod: 'password',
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

    if (m === 'POST' && (p === '/api/accounts/login-password/start' || p === '/api/accounts/import-credentials')) {
      const body = req.bodyJson<{
        reloginAccountId?: string;
        account?: string;
        password?: string;
        flowId?: string;
        captchaCode?: string;
      }>();
      const loginMethod = p.includes('import') ? 'import' : 'password';
      let reloginId = body.reloginAccountId;
      if (loginMethod === 'password') {
        const account = String(body.account || '').trim();
        if (!account || !body.password) {
          return errorResponse('请输入小米账号和密码', 400, { errorCode: 'LOGIN_INVALID_INPUT' });
        }
        for (const [fid, candidate] of this.passwordFlows) {
          if (Date.now() - candidate.updatedAt > 600000) this.passwordFlows.delete(fid);
        }
        const suppliedFlowId = String(body.flowId || '').trim();
        if (!suppliedFlowId) {
          // Demo always exposes the optional CAPTCHA UI; no actual credentials
          // are sent or saved and the password need not be a real password.
          const flowId = `demo_pw_${this.seq++}`;
          const code = `D${String(this.seq++).padStart(3, '0')}`;
          if (this.passwordFlows.size >= 32) {
            const oldest = this.passwordFlows.keys().next().value;
            if (oldest) this.passwordFlows.delete(oldest);
          }
          this.passwordFlows.set(flowId, { account, code, updatedAt: Date.now(), reloginId, phase: 'captcha' });
          return jsonResponse({ ok: true, status: 'captcha_required', flowId, captchaDataUrl: demoCaptchaImage(code) });
        }
        const flow = this.passwordFlows.get(suppliedFlowId);
        if (!flow || flow.phase !== 'captcha' || flow.account !== account || flow.reloginId !== reloginId) {
          return errorResponse('登录验证会话已失效，请重新登录', 404, { errorCode: 'LOGIN_FLOW_NOT_FOUND' });
        }
        if (String(body.captchaCode || '').trim() !== flow.code) {
          flow.code = `D${String(this.seq++).padStart(3, '0')}`;
          flow.updatedAt = Date.now();
          return jsonResponse({ ok: true, status: 'captcha_required', flowId: suppliedFlowId, captchaDataUrl: demoCaptchaImage(flow.code) });
        }
        if (account.toLowerCase().includes('2fa')) {
          flow.phase = 'twofa';
          flow.channel = 'device_push';
          flow.sent = false;
          flow.pushPolls = 0;
          flow.updatedAt = Date.now();
          return jsonResponse(demoChallenge(suppliedFlowId, flow));
        }
        reloginId = flow.reloginId;
        this.passwordFlows.delete(suppliedFlowId);
      }
      const now = Math.floor(Date.now() / 1000);
      const existingIdx = reloginId
        ? this.accounts.findIndex((a) => a.accountId === reloginId)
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
      const id = (typeof body.id === 'string' ? body.id.trim() : '') || (mode === 'preview' ? 'rebuild-preview-only' : this.allocateTaskId());
      const idx = this.tasks.findIndex((t) => t.id === id);
      const prevTask = idx >= 0 ? this.tasks[idx] : null;
      if (prevTask?.rebuildReviewRequired) {
        return errorResponse('离线样板不能编辑或启用普通同步', 409, { errorCode: 'REBUILD_REVIEW_REQUIRED' });
      }
      if (prevTask && prevTask.taskType !== taskType) {
        return errorResponse('编辑已有备份任务时不支持更换任务类型', 400, { errorCode: 'TASK_TYPE_IMMUTABLE' });
      }
      if (prevTask && prevTask.accountId !== accountId && this.accounts.some((a) => a.accountId === prevTask.accountId)) {
        return errorResponse('编辑已有备份任务时不支持更换所属小米账号', 400, { errorCode: 'TASK_ACCOUNT_IMMUTABLE' });
      }

      // Parse each scope once. Both the running-state guard and the saved task
      // below consume these effective values, including the default scope.
      const ids = (value: unknown): string[] =>
        Array.isArray(value) ? [...new Set(value.map(String).map((x) => x.trim()).filter(Boolean))].sort() : [];
      const differ = (a: string[], b: string[]) => JSON.stringify(ids(a)) !== JSON.stringify(ids(b));
      const validCats = ['recorder', 'phonecall', 'fm', 'app'] as const;
      const selectedCats = body.selectedCategories == null
        ? [...validCats]
        : validCats.filter((c) => ids(body.selectedCategories).includes(c));
      if (isRecorder && body.selectedCategories != null &&
          (!Array.isArray(body.selectedCategories) || ids(body.selectedCategories).some((c) => !selectedCats.includes(c as typeof validCats[number])))) {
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
      const selectedAlbums = ids(body.selectedAlbumIds).filter((id) => id !== '1000');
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
        ? String(body.driveSyncMode) as MockTask['driveSyncMode']
        : 'smart';
      const rawRet = body.contactSnapshotRetention;
      const retention = rawRet === undefined || rawRet === null || rawRet === '' ? 0 : Number(rawRet);
      if (isContact && (typeof rawRet === 'boolean' || !Number.isInteger(retention) || retention < 0 || retention > 365)) {
        return errorResponse('历史快照保留数量范围为 0 至 365', 400, { errorCode: 'TASK_INVALID_RETENTION' });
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
      const privChanged = includePrivate !== wasPrivate ||
        (includePrivate && !samePath(privateEffectivePath, prevTask?.privateEffectivePath || ''));
      const includeTodo = isNote && Boolean(body.includeTodo ?? true);
      const smsIncludeLocked = isSms && Boolean(body.smsIncludeLocked ?? true);
      if (prevTask?.runtimeState === 'running') {
        let scopeChanged = false;
        if (isDrive) {
          scopeChanged = driveScope !== prevTask.driveScope ||
            differ(selectedDriveFolderIds, prevTask.driveScope === 'selected' ? prevTask.selectedDriveFolderIds : []) ||
            includeDriveRootFiles !== (prevTask.driveScope === 'all' || prevTask.includeDriveRootFiles);
        } else if (isRecorder) {
          scopeChanged = differ(selectedCats, prevTask.selectedCategories) || preset !== (prevTask.dirPreset || 'category_ym');
        } else if (isGallery) {
          scopeChanged = differ(selectedAlbums, prevTask.selectedAlbumIds) ||
            differ(selectedShared, prevTask.selectedSharedAlbumIds) ||
            mediaFilter !== (prevTask.mediaFilter || 'all') || preset !== (prevTask.dirPreset || 'album_flat');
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
      if (includePrivate && privChanged && this.nonEmptyDirs.has(normalizeDemoPathKey(privateEffectivePath))) {
        return errorResponse(`私密${isNote ? '笔记' : '相册'}目录非空，须选择空目录或尚未创建的目录`, 409, {
          errorCode: 'TASK_DIR_NOT_EMPTY',
        });
      }

      if (mode === 'preview') return jsonResponse({ ok: true });
      const prevFilter = prevTask?.mediaFilter || 'all';
      const cursorReset = Boolean(isGallery && prevTask && prevFilter !== 'all' && prevFilter !== mediaFilter);
      const task: MockTask = {
        id,
        name: String(body.name || (isGallery ? '未命名任务' : isRecorder ? '未命名录音任务' : isDrive ? '未命名云盘任务' : `未命名${taskType}任务`)),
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
        contactSnapshotRetention: isContact ? retention : 0,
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
        speedLimitKBps: isGallery || isRecorder || isDrive || isNote ? Number(body.speedLimitKBps || 0) : 0,
        exifBackfillJpeg: isGallery && Boolean(body.exifBackfillJpeg),
        realtimeEnabled: !isRecorder && !isCalllog && Boolean(body.realtimeEnabled),
        enabled: mode === 'confirm' ? false : Boolean(body.enabled ?? true),
        rebuildReviewRequired: mode === 'confirm',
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
      if (task.rebuildReviewRequired) {
        return errorResponse('离线样板禁止真实同步或修复', 409, { errorCode: 'REBUILD_REVIEW_REQUIRED' });
      }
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
      if (this.runs.length > this.runHistoryLimit) {
        this.runs.length = this.runHistoryLimit;
      }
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
      if (task.rebuildReviewRequired) {
        return errorResponse('离线样板禁止真实同步或修复', 409, { errorCode: 'REBUILD_REVIEW_REQUIRED' });
      }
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
      if (this.runs.length > this.runHistoryLimit) {
        this.runs.length = this.runHistoryLimit;
      }
      return jsonResponse({ ok: true, queued: true, taskId: task.id, mode: 'repair' });
    }

    if (m === 'POST' && (p === '/api/tasks/run' || p === '/api/tasks/retry-failed')) {
      const body = req.bodyJson<{ taskId?: string }>();
      const task = this.tasks.find((t) => t.id === body.taskId);
      if (!task) return errorResponse('任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
      if (task.rebuildReviewRequired) {
        return errorResponse('离线样板禁止真实同步或修复', 409, { errorCode: 'REBUILD_REVIEW_REQUIRED' });
      }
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
      if (this.runs.length > this.runHistoryLimit) {
        this.runs.length = this.runHistoryLimit;
      }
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
