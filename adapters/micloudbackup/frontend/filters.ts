import { runStatusMeta } from './recoveryGuidance';
import type {
  MiCloudAccountSummary,
  MiCloudRunRecord,
  MiCloudStateResponse,
  MiCloudTaskSummary,
} from './types';

export interface MiCloudAccountFilterOption {
  value: string;
  label: string;
  description?: string;
}

export interface MiCloudAccountFilterState {
  showPicker: boolean;
  effectiveAccountId: string;
  isFilteredToSingleOfMany: boolean;
  triggerText: string;
  options: MiCloudAccountFilterOption[];
}

export function deriveAccountFilterState(
  accounts: readonly MiCloudAccountSummary[],
  rawAccountFilter: string,
): MiCloudAccountFilterState {
  if (accounts.length === 0) {
    return {
      showPicker: false,
      effectiveAccountId: 'all',
      isFilteredToSingleOfMany: false,
      triggerText: '全部账号',
      options: [],
    };
  }
  if (accounts.length === 1) {
    const acct = accounts[0];
    const displayName = acct.nickname || acct.maskedUserId;
    return {
      showPicker: true,
      effectiveAccountId: acct.accountId,
      isFilteredToSingleOfMany: false,
      triggerText: displayName,
      options: [
        {
          value: acct.accountId,
          label: acct.nickname,
          description: `ID：${acct.maskedUserId}`,
        },
      ],
    };
  }
  const matched =
    rawAccountFilter !== 'all'
      ? accounts.find((a) => a.accountId === rawAccountFilter) ?? null
      : null;
  const effectiveAccountId = matched ? matched.accountId : 'all';
  return {
    showPicker: true,
    effectiveAccountId,
    isFilteredToSingleOfMany: matched !== null,
    triggerText: matched ? matched.nickname || matched.maskedUserId : '全部账号',
    options: [
      {
        value: 'all',
        label: '全部小米账号',
        description: `共 ${accounts.length} 个账号`,
      },
      ...accounts.map((a) => ({
        value: a.accountId,
        label: a.nickname,
        description: `ID：${a.maskedUserId}`,
      })),
    ],
  };
}

export function filterTasksByAccount(
  tasks: readonly MiCloudTaskSummary[],
  accounts: readonly MiCloudAccountSummary[],
  effectiveAccountId: string,
): MiCloudTaskSummary[] {
  if (effectiveAccountId === 'all') {
    return [...tasks];
  }
  if (accounts.length === 1) {
    const knownAccountId = accounts[0].accountId;
    return tasks.filter((t) => t.accountId === effectiveAccountId || t.accountId !== knownAccountId);
  }
  return tasks.filter((t) => t.accountId === effectiveAccountId);
}

export function filterRunsByAccount(
  runs: readonly MiCloudRunRecord[],
  accounts: readonly MiCloudAccountSummary[],
  effectiveAccountId: string,
): MiCloudRunRecord[] {
  if (effectiveAccountId === 'all') {
    return [...runs];
  }
  if (accounts.length === 1) {
    const knownAccountId = accounts[0].accountId;
    return runs.filter((r) => r.accountId === effectiveAccountId || r.accountId !== knownAccountId);
  }
  return runs.filter((r) => r.accountId === effectiveAccountId);
}

export type MiCloudRunStatusFilter = 'all' | 'completed' | 'error';
export type MiCloudRunHistoryLimit = 30 | 50 | 100;
export const MICLOUD_RUN_HISTORY_LIMITS = [30, 50, 100] as const;

export function normalizeRunHistoryLimit(raw: unknown): MiCloudRunHistoryLimit {
  if (raw === 50) return 50;
  if (raw === 100) return 100;
  return 30;
}

export function classifyRunStatusBucket(
  run: Pick<MiCloudRunRecord, 'status' | 'failedCount'>,
): 'completed' | 'error' | 'other' {
  const failedCount = typeof run.failedCount === 'number' && Number.isFinite(run.failedCount) ? run.failedCount : 0;
  if (
    run.status === 'failed' ||
    run.status === 'interrupted' ||
    run.status === 'partial' ||
    run.status === 'auth_expired' ||
    run.status === 'e2ee_required' ||
    failedCount > 0
  ) {
    return 'error';
  }
  if (run.status === 'succeeded') {
    return 'completed';
  }
  return 'other';
}

export function filterRunsByStatus(
  runs: readonly MiCloudRunRecord[],
  statusFilter: MiCloudRunStatusFilter,
): MiCloudRunRecord[] {
  if (statusFilter === 'all') {
    return [...runs];
  }
  return runs.filter((r) => classifyRunStatusBucket(r) === statusFilter);
}

export function shouldAllowRunMessageExpand(message: string | null | undefined): boolean {
  const trimmed = (message || '').trim();
  return trimmed.length > 0 && (trimmed.includes('\n') || trimmed.length > 36);
}

export type MiCloudBatchTaskAction = 'run' | 'retry_failed' | 'verify_quick' | 'verify_deep' | 'delete';

export interface MiCloudRetryFailedResponse {
  queued?: boolean;
  alreadyRunning?: boolean;
  alreadyQueued?: boolean;
  rebuildPending?: boolean;
  skipped?: boolean;
  reason?: string;
  mode?: string;
}

export type MiCloudBatchRetryFailedOutcome =
  | { outcome: 'queued' }
  | { outcome: 'skipped_rebuild_pending' }
  | { outcome: 'skipped_active' }
  | { outcome: 'failed'; message: string };

export function classifyBatchRetryFailedResponse(
  resp: MiCloudRetryFailedResponse | null | undefined,
): MiCloudBatchRetryFailedOutcome {
  if (resp?.queued === true && resp.mode === 'retry_failed') {
    return { outcome: 'queued' };
  }
  if (resp?.queued === false && (resp.rebuildPending || resp.reason === 'rebuild_pending')) {
    return { outcome: 'skipped_rebuild_pending' };
  }
  if (resp?.queued === false && (resp.alreadyRunning || resp.alreadyQueued)) {
    return { outcome: 'skipped_active' };
  }
  if (resp?.queued === true) {
    return {
      outcome: 'failed',
      message: '后端未按普通失败项重试入队，请刷新任务状态后检查是否已转为待重建',
    };
  }
  return {
    outcome: 'failed',
    message: '未能加入失败项重试队列',
  };
}

export function resolveBatchTaskStatusMeta(
  task: Pick<MiCloudTaskSummary, 'runtimeState' | 'lastRunStatus' | 'failedCount'>,
): { label: string; tone: 'success' | 'primary' | 'warning' | 'danger' | 'neutral' } {
  const idle = task.runtimeState === 'idle';
  if (idle && task.lastRunStatus === 'succeeded' && task.failedCount > 0) {
    return { label: '上次运行成功', tone: 'warning' };
  }
  return runStatusMeta(idle ? task.lastRunStatus : task.runtimeState);
}

export function toggleTaskSelection(selectedIds: readonly string[], taskId: string): string[] {
  if (selectedIds.includes(taskId)) {
    return selectedIds.filter((id) => id !== taskId);
  }
  return [...selectedIds, taskId];
}

export function invertTaskSelection(
  allTaskIds: readonly string[],
  selectedIds: readonly string[],
): string[] {
  const selectedSet = new Set(selectedIds);
  return allTaskIds.filter((id) => !selectedSet.has(id));
}

export function pruneTaskSelection(
  allTaskIds: readonly string[],
  selectedIds: readonly string[],
): string[] {
  const validSet = new Set(allTaskIds);
  return selectedIds.filter((id) => validSet.has(id));
}

export function formatBatchTaskActionToast(
  action: MiCloudBatchTaskAction,
  summary: {
    succeeded: number;
    skippedActive: number;
    failed: number;
    skippedNoFailed?: number;
    skippedRebuildPending?: number;
  },
): string {
  const {
    succeeded,
    skippedActive,
    failed,
    skippedNoFailed = 0,
    skippedRebuildPending = 0,
  } = summary;
  if (action === 'delete') {
    if (succeeded > 0 && failed === 0) {
      return `已删除 ${succeeded} 个备份任务（NAS 已备份文件保持不变）`;
    }
    if (succeeded > 0 && failed > 0) {
      return `已删除 ${succeeded} 个备份任务，${failed} 个删除失败`;
    }
    return `删除失败（${failed} 个任务未能删除）`;
  }
  const label =
    action === 'retry_failed'
      ? '失败项重试队列'
      : action === 'verify_deep'
        ? '深度校验队列'
        : action === 'verify_quick'
          ? '快速校验队列'
          : '备份队列';
  const parts: string[] = [];
  if (succeeded > 0) {
    parts.push(`已将 ${succeeded} 个任务加入${label}`);
  }
  if (skippedActive > 0) {
    parts.push(`${skippedActive} 个已在运行或排队中`);
  }
  if (skippedNoFailed > 0) {
    parts.push(`${skippedNoFailed} 个无失败项已跳过`);
  }
  if (skippedRebuildPending > 0) {
    parts.push(`${skippedRebuildPending} 个待完成重建已跳过`);
  }
  if (failed > 0) {
    parts.push(`${failed} 个失败`);
  }
  return parts.length > 0 ? parts.join('，') : '未执行任何任务操作';
}

export type MiCloudBatchToolbarMode = 'full' | 'collapse-left' | 'collapse-both' | 'stack-compact';

export interface MiCloudBatchToolbarMetrics {
  fullLeftWidth: number;
  compactLeftWidth: number;
  fullRightWidth: number;
  compactRightWidth?: number;
  minGap: number;
}

export function resolveBatchToolbarMode(
  availableWidth: number,
  metrics: MiCloudBatchToolbarMetrics,
): MiCloudBatchToolbarMode {
  if (!Number.isFinite(availableWidth) || availableWidth <= 0) {
    return 'full';
  }
  if (availableWidth >= metrics.fullLeftWidth + metrics.fullRightWidth + metrics.minGap) {
    return 'full';
  }
  if (availableWidth >= metrics.compactLeftWidth + metrics.fullRightWidth + metrics.minGap) {
    return 'collapse-left';
  }
  if (
    typeof metrics.compactRightWidth === 'number' &&
    Number.isFinite(metrics.compactRightWidth) &&
    availableWidth < metrics.compactLeftWidth + metrics.compactRightWidth + metrics.minGap
  ) {
    return 'stack-compact';
  }
  return 'collapse-both';
}

export type MiCloudTaskPrimaryCtaMode = 'create_task' | 'add_account_first';

export interface MiCloudToolbarState {
  showTabCounts: boolean;
  canManageTasks: boolean;
  canCreateTask: boolean;
  canAddAccount: boolean;
  taskPrimaryCtaMode: MiCloudTaskPrimaryCtaMode;
  taskPrimaryCtaLabel: '新建备份任务' | '先添加小米账号';
}

export function deriveMiCloudToolbarState(
  state: Pick<MiCloudStateResponse, 'accounts' | 'tasks' | 'recentRuns'> | null,
): MiCloudToolbarState {
  if (!state) {
    return {
      showTabCounts: false,
      canManageTasks: false,
      canCreateTask: false,
      canAddAccount: false,
      taskPrimaryCtaMode: 'create_task',
      taskPrimaryCtaLabel: '新建备份任务',
    };
  }

  const needsAccountFirst = state.accounts.length === 0;
  return {
    showTabCounts: true,
    canManageTasks: state.tasks.length > 0,
    canCreateTask: true,
    canAddAccount: true,
    taskPrimaryCtaMode: needsAccountFirst ? 'add_account_first' : 'create_task',
    taskPrimaryCtaLabel: needsAccountFirst ? '先添加小米账号' : '新建备份任务',
  };
}
