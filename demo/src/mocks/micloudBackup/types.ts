import {
  computeDirectoryConflicts,
  normalizeLogicalPath,
  pathsOverlap,
} from '../../../../frontend/src/workbenches/micloudbackup/overlap';
import type { MiCloudTaskSummary } from '../../../../frontend/src/workbenches/micloudbackup/types';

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

export interface DemoPasswordFlow {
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

export interface MiCloudBackupState {
  accounts: MockAccount[];
  tasks: MockTask[];
  runs: Array<Record<string, unknown>>;
  runHistoryLimit: 30 | 50 | 100;
  failedByTask: Map<string, Array<Record<string, unknown>>>;
  verifyReports: Map<string, Record<string, unknown>>;
  dirs: Set<string>;
  nonEmptyDirs: string[];
  rebuildJobs: Map<string, RebuildJob>;
  rebuildReports: Map<string, string>;
  qrFlows: Map<string, { polls: number; createdAt: number; reloginId?: string }>;
  passwordFlows: Map<string, DemoPasswordFlow>;
  seq: number;
  readonly rebuildEntries: readonly RebuildEntry[];
  readonly onNotify?: (payload: Record<string, unknown>) => void;
  readonly onRemoveNotice?: (id: string) => void;
}

export function sameDemoPath(a: string, b: string): boolean {
  const na = normalizeLogicalPath(a);
  const nb = normalizeLogicalPath(b);
  if (!na && !nb) return true;
  if (!na || !nb) return false;
  return pathsOverlap(`${a}/__a__`, `${b}/__a__`) && pathsOverlap(`${a}/__b__`, `${b}/__b__`);
}

export function isDemoDirNonEmpty(state: MiCloudBackupState, targetPath: string): boolean {
  if (!normalizeLogicalPath(targetPath)) return false;
  return state.nonEmptyDirs.some((dir) => sameDemoPath(dir, targetPath));
}

export function findDemoTaskDirConflict(
  tasks: MockTask[],
  excludeId: string,
  targetDir: string,
  privEff: string,
): MockTask | null {
  const conflicts = computeDirectoryConflicts(
    {
      id: excludeId || undefined,
      taskType: 'gallery',
      accountId: '',
      targetDir,
      dirPreset: 'album_flat',
      selectedAlbumIds: [],
      selectedSharedAlbumIds: [],
      includePrivateAlbum: Boolean(privEff),
      privateEffectivePath: privEff,
    },
    tasks as unknown as MiCloudTaskSummary[],
  );
  return (conflicts[0]?.task as unknown as MockTask) ?? null;
}

export function decorateDemoTask(
  task: MockTask,
  allTasks: MockTask[],
): MockTask & { blockedCode: string; blockedReason: string } {
  const privEff = task.includePrivateAlbum || task.includePrivateNotes ? task.privateEffectivePath : '';
  const conflict = findDemoTaskDirConflict(allTasks, task.id, task.targetDir, privEff);
  if (conflict) {
    return {
      ...task,
      blockedCode: 'TASK_DIR_CONFLICT',
      blockedReason: `目录与任务「${conflict.name}」存在重叠，已暂停自动与写入型备份；请修改为互不嵌套的独立目录后自动恢复（不会自动移动或删除历史文件）`,
    };
  }
  return { ...task, blockedCode: '', blockedReason: '' };
}

export function formatDemoAccount(state: MiCloudBackupState, acct: MockAccount): MockAccount {
  const hasRt = state.tasks.some(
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

export function allocateTaskId(state: MiCloudBackupState): string {
  let candidate = `task_demo_${state.seq++}`;
  while (state.tasks.some((t) => t.id === candidate)) {
    candidate = `task_demo_${state.seq++}`;
  }
  return candidate;
}

export function allocateRunId(state: MiCloudBackupState): string {
  let candidate = `run_demo_${state.seq++}`;
  while (state.runs.some((r) => r.runId === candidate)) {
    candidate = `run_demo_${state.seq++}`;
  }
  return candidate;
}

export function clearTaskRecords(state: MiCloudBackupState, taskId: string): void {
  state.failedByTask.delete(taskId);
  state.verifyReports.delete(taskId);
  state.rebuildJobs.delete(taskId);
  state.runs = state.runs.filter((run) => run.taskId !== taskId);
  const retainedRuns = new Set(state.runs.map((run) => run.runId));
  for (const runId of state.rebuildReports.keys()) {
    if (!retainedRuns.has(runId)) state.rebuildReports.delete(runId);
  }
  state.onRemoveNotice?.(`micloudbackup:task:${taskId}:local-only`);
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
