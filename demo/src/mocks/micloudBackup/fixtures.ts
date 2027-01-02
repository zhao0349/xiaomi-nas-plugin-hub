import type { MockAccount, MockTask, RebuildEntry } from './types';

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

export const DEMO_TWOFA_METHODS = [
  { channel: 'device_push', label: '其他小米设备确认', maskedTarget: 'Xiaomi 14 Pro (演示)', devices: ['Xiaomi 14 Pro (演示)'] },
  { channel: 'phone', label: '手机短信验证码', maskedTarget: '138****0000', devices: [] },
  { channel: 'email', label: '邮箱验证码', maskedTarget: 'd***@example.com', devices: [] },
] as const;

// Synthetic demo challenge only: never requests or solves Xiaomi's real CAPTCHA.
export function demoCaptchaImage(code: string): string {
  return (
    'data:image/svg+xml;base64,' +
    btoa(
      '<svg xmlns="http://www.w3.org/2000/svg" width="128" height="44" viewBox="0 0 128 44">' +
        '<rect width="128" height="44" rx="6" fill="#eef2f5"/>' +
        '<path d="M5 35L123 9M5 13L123 29" stroke="#b7c4cf"/>' +
        '<text x="64" y="30" font-size="23" font-family="monospace" text-anchor="middle" fill="#203040">' +
        code +
        '</text></svg>',
    )
  );
}

export function buildInitialDirs(): Set<string> {
  return new Set<string>([
    `${DEMO_DATA_ROOT}/小米云相册`,
    `${DEMO_DATA_ROOT}/小米云相册/备用`,
    `${DEMO_DATA_ROOT}/小米云录音`,
    `${DEMO_DATA_ROOT}/小米云盘`,
    `${DEMO_DATA_ROOT}/我的照片`,
    `${DEMO_DATA_ROOT}/原位重建演示目录`,
  ]);
}

export function buildInitialNonEmptyDirs(): string[] {
  return [
    `${DEMO_DATA_ROOT}/小米云相册`,
    `${DEMO_DATA_ROOT}/小米云录音`,
    `${DEMO_DATA_ROOT}/小米云盘`,
    `${DEMO_DATA_ROOT}/我的照片`,
    `${DEMO_DATA_ROOT}/原位重建演示目录`,
  ];
}

export function buildInitialAccounts(now: number): MockAccount[] {
  return [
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
}

export function buildInitialTasks(now: number): MockTask[] {
  return [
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
}

export function buildInitialFailedByTask(now: number): Map<string, Array<Record<string, unknown>>> {
  return new Map([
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
}

export function buildInitialRuns(now: number): Array<Record<string, unknown>> {
  return [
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

export const DEMO_ALBUMS_RESPONSE = {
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
};

export const DEMO_RECORDER_SUMMARY_RESPONSE = {
  ok: true,
  cached: false,
  totalCount: 110,
  categories: [
    { category: 'recorder', label: '普通录音', count: 12 },
    { category: 'phonecall', label: '通话录音', count: 86 },
    { category: 'fm', label: 'FM 录音', count: 3 },
    { category: 'app', label: '应用录音', count: 9 },
  ],
};

export function buildDemoDriveFoldersResponse(now: number) {
  return {
    ok: true,
    cached: false,
    folders: [
      { folderId: 'drv_demo_work', name: '工作文档', modifyTime: now - 3600 },
      { folderId: 'drv_demo_books', name: '电子书', modifyTime: now - 86400 },
      { folderId: 'drv_demo_arch', name: '资料归档', modifyTime: now - 86400 * 7 },
    ],
    rootFileCount: 6,
    totalRootCount: 9,
  };
}

export const DEMO_NOTE_SUMMARY_RESPONSE = {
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
};
