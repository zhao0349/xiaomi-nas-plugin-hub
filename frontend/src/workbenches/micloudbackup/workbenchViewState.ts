import type { MiCloudStateResponse } from './types';

export type MiCloudWorkbenchPanelMode = 'loading' | 'load_error' | 'ready';

export type MiCloudTaskPrimaryCtaMode = 'create_task' | 'add_account_first';

export type MiCloudReadErrorScope = 'state' | 'tasks' | 'accounts';

export interface MiCloudReadErrorState {
  state: string;
  tasks: string;
  accounts: string;
  lastScope: MiCloudReadErrorScope | null;
}

export interface MiCloudActiveReadError {
  scope: MiCloudReadErrorScope;
  message: string;
}

export function createEmptyMiCloudReadErrors(): MiCloudReadErrorState {
  return {
    state: '',
    tasks: '',
    accounts: '',
    lastScope: null,
  };
}

export function applyMiCloudReadFailure(
  prev: MiCloudReadErrorState,
  scope: MiCloudReadErrorScope,
  message: string,
): MiCloudReadErrorState {
  const normalized = message.trim() || '无法读取小米云备份状态';
  return {
    ...prev,
    [scope]: normalized,
    lastScope: scope,
  };
}

export function applyMiCloudReadSuccess(
  prev: MiCloudReadErrorState,
  scope: MiCloudReadErrorScope,
): MiCloudReadErrorState {
  if (scope === 'state') {
    return createEmptyMiCloudReadErrors();
  }
  const next: MiCloudReadErrorState = {
    ...prev,
    [scope]: '',
  };
  if (next.lastScope === scope) {
    next.lastScope = next.state
      ? 'state'
      : next.tasks
        ? 'tasks'
        : next.accounts
          ? 'accounts'
          : null;
  }
  return next;
}

export function getActiveMiCloudReadError(
  errors: MiCloudReadErrorState,
): MiCloudActiveReadError | null {
  if (errors.lastScope) {
    const lastMsg = errors[errors.lastScope].trim();
    if (lastMsg.length > 0) {
      return { scope: errors.lastScope, message: lastMsg };
    }
  }
  for (const scope of ['state', 'tasks', 'accounts'] as const) {
    const msg = errors[scope].trim();
    if (msg.length > 0) {
      return { scope, message: msg };
    }
  }
  return null;
}

export function resolveMiCloudRetryScope(
  activeError: MiCloudActiveReadError | null,
  currentTab: 'tasks' | 'accounts' | 'runs',
  hasState: boolean,
): MiCloudReadErrorScope {
  if (!hasState || !activeError) return 'state';
  if (activeError.scope === 'state') return 'state';
  if (activeError.scope === currentTab) return activeError.scope;
  return 'state';
}

export interface MiCloudWorkbenchViewStateInput {
  state: Pick<MiCloudStateResponse, 'accounts' | 'tasks' | 'recentRuns'> | null;
  loading: boolean;
  error: string;
}

export interface MiCloudWorkbenchViewState {
  panelMode: MiCloudWorkbenchPanelMode;
  showTabCounts: boolean;
  showTopErrorAlert: boolean;
  canManageTasks: boolean;
  canCreateTask: boolean;
  canAddAccount: boolean;
  taskPrimaryCtaMode: MiCloudTaskPrimaryCtaMode;
  taskPrimaryCtaLabel: '新建备份任务' | '先添加小米账号';
}

export function deriveMiCloudWorkbenchViewState(
  input: MiCloudWorkbenchViewStateInput,
): MiCloudWorkbenchViewState {
  const { state, loading, error } = input;
  const hasError = error.trim().length > 0;

  if (!state) {
    const panelMode: MiCloudWorkbenchPanelMode = !loading && hasError ? 'load_error' : 'loading';
    return {
      panelMode,
      showTabCounts: false,
      showTopErrorAlert: false,
      canManageTasks: false,
      canCreateTask: false,
      canAddAccount: false,
      taskPrimaryCtaMode: 'create_task',
      taskPrimaryCtaLabel: '新建备份任务',
    };
  }

  const needsAccountFirst = state.accounts.length === 0;
  return {
    panelMode: 'ready',
    showTabCounts: true,
    showTopErrorAlert: hasError,
    canManageTasks: state.tasks.length > 0,
    canCreateTask: true,
    canAddAccount: true,
    taskPrimaryCtaMode: needsAccountFirst ? 'add_account_first' : 'create_task',
    taskPrimaryCtaLabel: needsAccountFirst ? '先添加小米账号' : '新建备份任务',
  };
}
