import type { TaskOverlapDraft } from '../workbenches/micloudbackup/overlap.ts';
import type {
  MiCloudAccountSummary,
  MiCloudRunRecord,
  MiCloudTaskSummary,
  MiCloudVerifySummary,
} from '../workbenches/micloudbackup/types.ts';

export function makeMiCloudAccount(
  overrides: Partial<MiCloudAccountSummary> = {},
): MiCloudAccountSummary {
  return {
    accountId: 'a1',
    nickname: '主力账号',
    maskedUserId: '***1001',
    status: 'ok',
    loginMethod: 'qr',
    quotaUsedBytes: 0,
    quotaTotalBytes: 100,
    quotaLevel: '',
    quotaStatus: 'none',
    e2eeStatus: 'closed',
    e2eeUnlocked: false,
    maxAppKeyVersion: null,
    localMaxAppKeyVersion: null,
    lastCheckAt: null,
    lastError: '',
    ...overrides,
  };
}

export function makeMiCloudTask(
  overrides: Partial<MiCloudTaskSummary> = {},
): MiCloudTaskSummary {
  return {
    id: 't1',
    name: '默认任务',
    accountId: 'a1',
    accountLabel: '账号1',
    taskType: 'gallery',
    targetDir: '/nas/pool0/u10001/data/Photos',
    selectedAlbumIds: [],
    selectedSharedAlbumIds: [],
    includePrivateAlbum: false,
    includePrivateNotes: false,
    privateParentPath: '',
    privateFolderName: '',
    privateHideDot: true,
    privateEffectivePath: '',
    dirPreset: 'album_flat',
    schedule: 'manual',
    dailyTime: '03:00',
    speedLimitKBps: 0,
    exifBackfillJpeg: false,
    enabled: true,
    syncedCount: 0,
    failedCount: 0,
    lastRunAt: null,
    lastRunStatus: '',
    lastRunMessage: '',
    runtimeState: 'idle',
    progress: null,
    ...overrides,
  };
}

export function makeMiCloudRun(
  overrides: Partial<MiCloudRunRecord> = {},
): MiCloudRunRecord {
  return {
    runId: 'run_1',
    taskId: 'task_1',
    accountId: 'acct_1',
    taskName: '相册',
    triggerType: 'manual',
    status: 'succeeded',
    startedAt: 1700000300,
    finishedAt: 1700000305,
    downloadedCount: 0,
    skippedCount: 0,
    failedCount: 0,
    bytesTransferred: 0,
    message: '',
    ...overrides,
  };
}

export function makeOverlapDraft(
  overrides: Partial<TaskOverlapDraft> = {},
): TaskOverlapDraft {
  return {
    taskType: 'note',
    accountId: 'a1',
    targetDir: '/nas/pool0/u10001/data/Notes',
    dirPreset: 'album_flat',
    selectedAlbumIds: [],
    selectedSharedAlbumIds: [],
    includePrivateAlbum: false,
    privateEffectivePath: '',
    ...overrides,
  };
}

export function makeVerifySummary(
  overrides: Partial<MiCloudVerifySummary> = {},
): MiCloudVerifySummary {
  return {
    taskId: 'task_1',
    mode: 'quick',
    status: 'succeeded',
    checkedAt: 1700000100,
    totalChecked: 10,
    okCount: 7,
    missingCount: 1,
    mismatchCount: 2,
    suspectedCorruptedCount: 1,
    unreadableCount: 0,
    truncated: false,
    ...overrides,
  };
}

export function makeMetaDocument(tags: Record<string, string>): Document {
  return {
    querySelector: (selector: string) => {
      const match = selector.match(/meta\[name="([^"]+)"\]/);
      return match && match[1] in tags ? { content: tags[match[1]] } : null;
    },
  } as unknown as Document;
}
