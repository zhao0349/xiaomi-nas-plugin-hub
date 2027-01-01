import assert from 'node:assert/strict';
import test from 'node:test';
import {
  applyMiCloudReadFailure,
  applyMiCloudReadSuccess,
  createEmptyMiCloudReadErrors,
  deriveMiCloudWorkbenchViewState,
  getActiveMiCloudReadError,
  resolveMiCloudRetryScope,
} from './workbenchViewState.ts';
import type { MiCloudAccountSummary, MiCloudRunRecord, MiCloudTaskSummary } from './types.ts';

const sampleAccount = { accountId: 'acct-1' } as MiCloudAccountSummary;
const sampleTask = { id: 'task-1' } as MiCloudTaskSummary;
const sampleRun = { runId: 'run-1' } as MiCloudRunRecord;
const sampleRun2 = { runId: 'run-2' } as MiCloudRunRecord;

test('deriveMiCloudWorkbenchViewState keeps toolbar neutral and hides tab counts during initial loading', () => {
  const view = deriveMiCloudWorkbenchViewState({
    state: null,
    loading: true,
    error: '',
  });

  assert.deepEqual(view, {
    panelMode: 'loading',
    showTabCounts: false,
    showTopErrorAlert: false,
    canManageTasks: false,
    canCreateTask: false,
    canAddAccount: false,
    taskPrimaryCtaMode: 'create_task',
    taskPrimaryCtaLabel: '新建备份任务',
  });
});

test('deriveMiCloudWorkbenchViewState enters load_error mode with neutral toolbar and no duplicate top alert on initial load failure', () => {
  const view = deriveMiCloudWorkbenchViewState({
    state: null,
    loading: false,
    error: '无法连接到小米云备份服务（504 Gateway Timeout）',
  });

  assert.deepEqual(view, {
    panelMode: 'load_error',
    showTabCounts: false,
    showTopErrorAlert: false,
    canManageTasks: false,
    canCreateTask: false,
    canAddAccount: false,
    taskPrimaryCtaMode: 'create_task',
    taskPrimaryCtaLabel: '新建备份任务',
  });
});

test('deriveMiCloudWorkbenchViewState never falls through to ready when state is null and error is empty', () => {
  const view = deriveMiCloudWorkbenchViewState({
    state: null,
    loading: false,
    error: '   ',
  });

  assert.equal(view.panelMode, 'loading');
  assert.equal(view.showTabCounts, false);
  assert.equal(view.canCreateTask, false);
  assert.equal(view.canAddAccount, false);
  assert.equal(view.taskPrimaryCtaMode, 'create_task');
});

test('deriveMiCloudWorkbenchViewState preserves loaded content and shows top alert on background refresh error', () => {
  const view = deriveMiCloudWorkbenchViewState({
    state: {
      accounts: [sampleAccount],
      tasks: [sampleTask],
      recentRuns: [sampleRun],
    },
    loading: false,
    error: '后台轮询超时',
  });

  assert.deepEqual(view, {
    panelMode: 'ready',
    showTabCounts: true,
    showTopErrorAlert: true,
    canManageTasks: true,
    canCreateTask: true,
    canAddAccount: true,
    taskPrimaryCtaMode: 'create_task',
    taskPrimaryCtaLabel: '新建备份任务',
  });
});

test('deriveMiCloudWorkbenchViewState enables add_account_first CTA only when state loaded with zero accounts', () => {
  const view = deriveMiCloudWorkbenchViewState({
    state: {
      accounts: [],
      tasks: [],
      recentRuns: [],
    },
    loading: false,
    error: '',
  });

  assert.deepEqual(view, {
    panelMode: 'ready',
    showTabCounts: true,
    showTopErrorAlert: false,
    canManageTasks: false,
    canCreateTask: true,
    canAddAccount: true,
    taskPrimaryCtaMode: 'add_account_first',
    taskPrimaryCtaLabel: '先添加小米账号',
  });
});

test('deriveMiCloudWorkbenchViewState handles loaded accounts with zero tasks', () => {
  const view = deriveMiCloudWorkbenchViewState({
    state: {
      accounts: [sampleAccount],
      tasks: [],
      recentRuns: [],
    },
    loading: false,
    error: '',
  });

  assert.deepEqual(view, {
    panelMode: 'ready',
    showTabCounts: true,
    showTopErrorAlert: false,
    canManageTasks: false,
    canCreateTask: true,
    canAddAccount: true,
    taskPrimaryCtaMode: 'create_task',
    taskPrimaryCtaLabel: '新建备份任务',
  });
});

test('deriveMiCloudWorkbenchViewState enables all toolbar actions for populated ready state', () => {
  const view = deriveMiCloudWorkbenchViewState({
    state: {
      accounts: [sampleAccount],
      tasks: [sampleTask],
      recentRuns: [sampleRun],
    },
    loading: false,
    error: '',
  });

  assert.deepEqual(view, {
    panelMode: 'ready',
    showTabCounts: true,
    showTopErrorAlert: false,
    canManageTasks: true,
    canCreateTask: true,
    canAddAccount: true,
    taskPrimaryCtaMode: 'create_task',
    taskPrimaryCtaLabel: '新建备份任务',
  });
});

test('200 -> background state 503 -> manual full state 200 clears stale top error alert', () => {
  let errors = createEmptyMiCloudReadErrors();
  const initialState = {
    accounts: [sampleAccount],
    tasks: [sampleTask],
    recentRuns: [sampleRun],
  };

  // Step 1: initial 200 loaded with 1 run
  let view = deriveMiCloudWorkbenchViewState({
    state: initialState,
    loading: false,
    error: getActiveMiCloudReadError(errors)?.message ?? '',
  });
  assert.equal(view.panelMode, 'ready');
  assert.equal(view.showTopErrorAlert, false);

  // Step 2: background state poll returns 503
  errors = applyMiCloudReadFailure(errors, 'state', 'HTTP 503 Service Unavailable');
  view = deriveMiCloudWorkbenchViewState({
    state: initialState,
    loading: false,
    error: getActiveMiCloudReadError(errors)?.message ?? '',
  });
  assert.equal(view.panelMode, 'ready');
  assert.equal(view.showTopErrorAlert, true);
  assert.equal(getActiveMiCloudReadError(errors)?.scope, 'state');

  // Step 3: manual refresh on runs tab fetches full state (200) with 2 runs
  const updatedState = {
    accounts: [sampleAccount],
    tasks: [sampleTask],
    recentRuns: [sampleRun, sampleRun2],
  };
  errors = applyMiCloudReadSuccess(errors, 'state');
  view = deriveMiCloudWorkbenchViewState({
    state: updatedState,
    loading: false,
    error: getActiveMiCloudReadError(errors)?.message ?? '',
  });
  assert.equal(view.panelMode, 'ready');
  assert.equal(view.showTopErrorAlert, false);
  assert.equal(getActiveMiCloudReadError(errors), null);
});

test('partial tab refresh success only clears its own error and keeps unresolved state/other-tab errors', () => {
  let errors = createEmptyMiCloudReadErrors();

  // Background full state read fails
  errors = applyMiCloudReadFailure(errors, 'state', 'state 503');
  // Partial tasks refresh succeeds -> must NOT clear state error
  errors = applyMiCloudReadSuccess(errors, 'tasks');
  assert.deepEqual(getActiveMiCloudReadError(errors), {
    scope: 'state',
    message: 'state 503',
  });

  // Accounts partial refresh fails while state error exists
  errors = applyMiCloudReadFailure(errors, 'accounts', 'accounts 503');
  assert.deepEqual(getActiveMiCloudReadError(errors), {
    scope: 'accounts',
    message: 'accounts 503',
  });

  // Accounts partial refresh recovers -> clears accounts error, falls back to remaining state error
  errors = applyMiCloudReadSuccess(errors, 'accounts');
  assert.deepEqual(getActiveMiCloudReadError(errors), {
    scope: 'state',
    message: 'state 503',
  });

  // Full state refresh recovers -> clears everything
  errors = applyMiCloudReadSuccess(errors, 'state');
  assert.equal(getActiveMiCloudReadError(errors), null);
});

test('manual partial tab refresh failure persists error and clears when that tab recovers', () => {
  let errors = createEmptyMiCloudReadErrors();
  const loadedState = {
    accounts: [sampleAccount],
    tasks: [sampleTask],
    recentRuns: [sampleRun],
  };

  errors = applyMiCloudReadFailure(errors, 'tasks', '刷新备份任务失败（503）');
  const failedView = deriveMiCloudWorkbenchViewState({
    state: loadedState,
    loading: false,
    error: getActiveMiCloudReadError(errors)?.message ?? '',
  });
  assert.equal(failedView.panelMode, 'ready');
  assert.equal(failedView.showTopErrorAlert, true);

  // Unrelated partial accounts refresh does not clear tasks error
  errors = applyMiCloudReadSuccess(errors, 'accounts');
  assert.deepEqual(getActiveMiCloudReadError(errors), {
    scope: 'tasks',
    message: '刷新备份任务失败（503）',
  });

  // Tasks refresh succeeds -> clears tasks error
  errors = applyMiCloudReadSuccess(errors, 'tasks');
  const recoveredView = deriveMiCloudWorkbenchViewState({
    state: loadedState,
    loading: false,
    error: getActiveMiCloudReadError(errors)?.message ?? '',
  });
  assert.equal(recoveredView.showTopErrorAlert, false);
  assert.equal(getActiveMiCloudReadError(errors), null);
});

test('resolveMiCloudRetryScope retries full state for state errors or cross-tab errors, and current tab for same-tab errors', () => {
  assert.equal(resolveMiCloudRetryScope({ scope: 'state', message: '503' }, 'tasks', false), 'state');
  assert.equal(resolveMiCloudRetryScope({ scope: 'state', message: '503' }, 'tasks', true), 'state');
  assert.equal(resolveMiCloudRetryScope({ scope: 'tasks', message: '503' }, 'tasks', true), 'tasks');
  assert.equal(resolveMiCloudRetryScope({ scope: 'tasks', message: '503' }, 'accounts', true), 'state');
  assert.equal(resolveMiCloudRetryScope({ scope: 'accounts', message: '503' }, 'accounts', true), 'accounts');
  assert.equal(resolveMiCloudRetryScope({ scope: 'accounts', message: '503' }, 'runs', true), 'state');
});
