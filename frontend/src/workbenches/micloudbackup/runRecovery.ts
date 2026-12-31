import type {
  MiCloudAccountSummary,
  MiCloudRunRecord,
  MiCloudTaskSummary,
  MiCloudTaskType,
} from './types';

export type RunRowPrimaryAction = 'verify' | 'failed_items' | 'relogin' | 'unlock_e2ee' | null;

export interface RunRowActionState {
  taskExists: boolean;
  primaryAction: RunRowPrimaryAction;
}

export function resolveRunRowActionState(
  run: Pick<MiCloudRunRecord, 'status' | 'triggerType'>,
  task: Pick<MiCloudTaskSummary, 'failedCount'> | undefined,
  account: Pick<MiCloudAccountSummary, 'accountId'> | undefined,
): RunRowActionState {
  if (!task) {
    return { taskExists: false, primaryAction: null };
  }
  if (run.status === 'auth_expired') {
    return { taskExists: true, primaryAction: account ? 'relogin' : null };
  }
  if (run.status === 'e2ee_required') {
    return { taskExists: true, primaryAction: account ? 'unlock_e2ee' : null };
  }
  if (run.status === 'partial' || run.status === 'failed') {
    if (run.triggerType === 'verify') {
      return { taskExists: true, primaryAction: 'verify' };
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
