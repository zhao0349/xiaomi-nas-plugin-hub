export type RebuildDecision = 'keep_cloud' | 'keep_local' | 'keep_both';

export interface RebuildEntry {
  relPath: string;
  status: 'identical' | 'cloud_only' | 'local_only' | 'different' | 'unknown' | 'type_conflict';
  allowedDecisions?: RebuildDecision[];
  reason?: string;
}

export interface RebuildJob {
  mode: 'rebuild_sync' | 'resolve_conflicts';
  actions?: Map<string, RebuildDecision>;
  polls: number;
}

export const REBUILD_ENTRY_FIXTURE: readonly RebuildEntry[] = [
  { relPath: '演示目录/已对应.txt', status: 'identical' },
  { relPath: '演示目录/云端新增.txt', status: 'cloud_only' },
  { relPath: '演示目录/本地独有.txt', status: 'local_only' },
  {
    relPath: '演示目录/版本不同.txt',
    status: 'different',
    allowedDecisions: ['keep_cloud', 'keep_local', 'keep_both'],
    reason: '本地与云端摘要不同（合成样本）',
  },
  {
    relPath: '演示目录/无云端摘要.json',
    status: 'unknown',
    allowedDecisions: ['keep_local'],
    reason: '云端没有可验证的摘要，不能判为内容相同',
  },
  {
    relPath: '演示目录/同名项目',
    status: 'type_conflict',
    allowedDecisions: ['keep_local'],
    reason: '本地目录与云端文件同名',
  },
];

export interface MockAccount {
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

export interface MockTask {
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
  rebuildPending?: boolean;
  progress: {
    phase: string;
    mode?: 'rebuild_sync' | 'resolve_conflicts';
    currentFile: string;
    downloaded: number;
    skipped: number;
    failed: number;
    bytes: number;
    processed?: number;
    reused?: number;
    conflicts?: number;
    totalItems?: number | null;
    percent?: number | null;
  } | null;
}

export const DEMO_DATA_ROOT = '/nas/pool0/u10001/data';

export const DEMO_QR_SVG =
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

export function unicodeCasefoldDemo(text: string): string {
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

export function normalizeDemoPathKey(p: string): string {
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

export function demoPathsOverlap(a: string, b: string): boolean {
  const na = normalizeDemoPathKey(a);
  const nb = normalizeDemoPathKey(b);
  if (!na || !nb) return false;
  if (na === '/' || nb === '/') return true;
  return na === nb || na.startsWith(`${nb}/`) || nb.startsWith(`${na}/`);
}

export function checkDemoIntraTaskPrivateConflict(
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

export function findDemoDirConflict(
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

export function decorateDemoTask(
  task: MockTask,
  allTasks: MockTask[],
): MockTask & { blockedCode: string; blockedReason: string } {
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

export function parseDemoStrictBool(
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

export function validateDemoPrivateFolder(
  parent: string,
  folderName: string,
  hideDot: boolean,
): { ok: true; effectivePath: string } | { ok: false; error: string; code: string } {
  if (!folderName) return { ok: false, code: 'PRIVATE_FOLDER_INVALID', error: '私密相册子文件夹名称不能为空' };
  if (folderName !== folderName.trim()) {
    return { ok: false, code: 'PRIVATE_FOLDER_INVALID', error: '子文件夹名称首尾不能包含空白字符' };
  }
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

export function createInitialMiCloudBackupState(now: number): {
  dirs: Set<string>;
  nonEmptyDirs: Set<string>;
  accounts: MockAccount[];
  tasks: MockTask[];
  failedByTask: Map<string, Array<Record<string, unknown>>>;
  runs: Array<Record<string, unknown>>;
} {
  return {
    dirs: new Set<string>([
      `${DEMO_DATA_ROOT}/小米云相册`,
      `${DEMO_DATA_ROOT}/小米云相册/备用`,
      `${DEMO_DATA_ROOT}/小米云录音`,
      `${DEMO_DATA_ROOT}/小米云盘`,
      `${DEMO_DATA_ROOT}/我的照片`,
      `${DEMO_DATA_ROOT}/原位重建演示目录`,
    ]),
    nonEmptyDirs: new Set<string>([
      normalizeDemoPathKey(`${DEMO_DATA_ROOT}/小米云相册`),
      normalizeDemoPathKey(`${DEMO_DATA_ROOT}/小米云录音`),
      normalizeDemoPathKey(`${DEMO_DATA_ROOT}/小米云盘`),
      normalizeDemoPathKey(`${DEMO_DATA_ROOT}/我的照片`),
      normalizeDemoPathKey(`${DEMO_DATA_ROOT}/原位重建演示目录`),
    ]),
    accounts: [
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
    ],
    tasks: [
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
    ],
    failedByTask: new Map([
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
    ]),
    runs: [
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
    ],
  };
}
