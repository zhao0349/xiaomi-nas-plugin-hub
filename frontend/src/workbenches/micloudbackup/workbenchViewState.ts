import type { MiCloudStateResponse } from './types';

export type MiCloudWorkbenchPanelMode = 'loading' | 'load_error' | 'ready';

export type MiCloudTaskPrimaryCtaMode = 'create_task' | 'add_account_first';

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
