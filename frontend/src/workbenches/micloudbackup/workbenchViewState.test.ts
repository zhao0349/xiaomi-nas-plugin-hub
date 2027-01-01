import assert from 'node:assert/strict';
import test from 'node:test';
import { deriveMiCloudWorkbenchViewState } from './workbenchViewState.ts';
import type { MiCloudAccountSummary, MiCloudRunRecord, MiCloudTaskSummary } from './types.ts';

const sampleAccount = { accountId: 'acct-1' } as MiCloudAccountSummary;
const sampleTask = { id: 'task-1' } as MiCloudTaskSummary;
const sampleRun = { runId: 'run-1' } as MiCloudRunRecord;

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
