import type {
  MiCloudAccountSummary,
  MiCloudRunRecord,
  MiCloudTaskSummary,
  MiCloudTaskType,
  MiCloudVerifySummary,
} from './types';

export type RunRowPrimaryAction = 'verify' | 'failed_items' | 'relogin' | 'unlock_e2ee' | null;

export interface RunRowActionState {
  taskExists: boolean;
  primaryAction: RunRowPrimaryAction;
}

export function countVerifyAnomalies(
  summary: MiCloudVerifySummary | null | undefined,
): number {
  if (!summary) return 0;
  return (
    (summary.missingCount || 0) +
    (summary.mismatchCount || 0) +
    (summary.unreadableCount || 0)
  );
}

export function hasUnmatchedRunTaskIds(
  runs: readonly Pick<MiCloudRunRecord, 'taskId'>[],
  tasks: readonly Pick<MiCloudTaskSummary, 'id'>[],
): boolean {
  const knownTaskIds = new Set(tasks.map((t) => t.id));
  return runs.some((r) => Boolean(r.taskId) && !knownTaskIds.has(r.taskId));
}

export function resolveRunRowActionState(
  run: Pick<MiCloudRunRecord, 'status' | 'triggerType'>,
  task: Pick<MiCloudTaskSummary, 'failedCount' | 'lastVerifySummary'> | undefined,
  account:
    | Pick<
        MiCloudAccountSummary,
        'accountId' | 'status' | 'realtimeStatus' | 'e2eeStatus' | 'e2eeUnlocked'
      >
    | undefined,
): RunRowActionState {
  if (!task) {
    return { taskExists: false, primaryAction: null };
  }
  if (run.status === 'auth_expired') {
    const needsRelogin = Boolean(
      account &&
        (account.status === 'auth_expired' || account.realtimeStatus === 'auth_expired'),
    );
    return { taskExists: true, primaryAction: needsRelogin ? 'relogin' : null };
  }
  if (run.status === 'e2ee_required') {
    const needsUnlock = Boolean(
      account && account.e2eeStatus === 'open' && !account.e2eeUnlocked,
    );
    return { taskExists: true, primaryAction: needsUnlock ? 'unlock_e2ee' : null };
  }
  if (run.status === 'partial' || run.status === 'failed') {
    if (run.triggerType === 'verify' || run.triggerType === 'repair') {
      return {
        taskExists: true,
        primaryAction: countVerifyAnomalies(task.lastVerifySummary) > 0 ? 'verify' : null,
      };
    }
    if (task.failedCount > 0) {
      return { taskExists: true, primaryAction: 'failed_items' };
    }
  }
  return { taskExists: true, primaryAction: null };
}

export interface LocateTaskFilterContext {
  effectiveAccountId: string;
  accountCount: number;
  taskTypeFilter: 'all' | MiCloudTaskType;
}

export interface LocateTaskFilterUpdates {
  clearAccountFilter: boolean;
  clearTaskTypeFilter: boolean;
}

export function computeLocateTaskFilterUpdates(
  task: Pick<MiCloudTaskSummary, 'accountId' | 'taskType'>,
  ctx: LocateTaskFilterContext,
): LocateTaskFilterUpdates {
  const clearAccountFilter =
    ctx.accountCount > 1 &&
    ctx.effectiveAccountId !== 'all' &&
    task.accountId !== ctx.effectiveAccountId;
  const clearTaskTypeFilter =
    ctx.taskTypeFilter !== 'all' &&
    (task.taskType || 'gallery') !== ctx.taskTypeFilter;
  return { clearAccountFilter, clearTaskTypeFilter };
}

export function resolveVerifyModalTriggerElementId(
  sourceRunId: string | null | undefined,
  actionSubmitted: boolean,
): string | undefined {
  if (!sourceRunId) return undefined;
  return actionSubmitted
    ? `mcb-run-locate-btn-${sourceRunId}`
    : `mcb-run-verify-btn-${sourceRunId}`;
}

export interface VerifyModalSessionIdentity {
  sessionId: number;
  sourceRunId: string | null;
}

export function shouldMarkVerifySessionSubmitted(
  activeSession: VerifyModalSessionIdentity,
  callbackSession: VerifyModalSessionIdentity,
): boolean {
  return (
    Boolean(callbackSession.sourceRunId) &&
    activeSession.sessionId === callbackSession.sessionId &&
    activeSession.sourceRunId === callbackSession.sourceRunId
  );
}
