import test from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { resolveTaskProgressPresentation } from '../../lib/pluginWorkbenches.ts';
import {
  createInitialCloudSyncState,
  executeCloudLogoutRecoveryAction,
  getActiveAccountTasks,
  getCloudExceptionPresentation,
  getCloudLogoutModalPresentation,
  openChangeAppIdFlow,
  openCloudLogoutModal,
  resolveVerifyAppIdFailure,
  setCloudLogoutWipeOption,
  startVerifyAppId,
} from './model.ts';
import { CloudSyncWorkbench, hasActiveCloudSyncTasks } from '../CloudSyncWorkbench.tsx';

function assertNoDemoComparisonCopy(html: string, label: string) {
  for (const term of ['真实设备模式', '演示', '伪造', '演练']) {
    assert.ok(!html.includes(term), `${label} live HTML leaked demo-comparison term: ${term}`);
  }
}

test('CloudSync App ID verify, live isolation, dual-level logout recovery, and exception routing', () => {
  const live115 = createInitialCloudSyncState('115sync');
  assert.equal(live115.phase, 'unconfigured');
  assert.equal(live115.activeAccount, null);
  assert.deepEqual(getActiveAccountTasks(live115), []);
  const cloudLiveHtml = renderToStaticMarkup(React.createElement(CloudSyncWorkbench, { providerId: '115sync' }));
  assert.ok(cloudLiveHtml.includes('data-testid="cloudsync-workbench-115sync"'));
  assertNoDemoComparisonCopy(cloudLiveHtml, 'CloudSyncWorkbench');
  assert.equal(hasActiveCloudSyncTasks([]), false);
  assert.equal(hasActiveCloudSyncTasks([{ status: 'queued' }]), true);
  assert.equal(hasActiveCloudSyncTasks([{ status: 'transferring' }]), true);
  assert.equal(hasActiveCloudSyncTasks([{ status: 'confirming' }]), true);
  assert.equal(
    hasActiveCloudSyncTasks([{ status: 'completed' }, { status: 'paused' }, { status: 'failed' }]),
    false,
  );

  let state = createInitialCloudSyncState('115sync');
  const origApp = state.savedAppId;
  state = resolveVerifyAppIdFailure(startVerifyAppId(openChangeAppIdFlow(state), 'bad'), 'invalid_app_id');
  assert.equal(state.savedAppId, origApp);
  assert.equal(startVerifyAppId(state, '115-open-999999').isVerifyingAppId, true);

  // Dual-level logout modal & multi-account isolation
  const populatedBase = {
    ...createInitialCloudSyncState('115sync'),
    phase: 'connected' as const,
    savedAppId: '115-open-999999',
    activeAccount: {
      accountId: '115-acct-main',
      accountName: '主账号',
      quotaUsedText: '1.20 TB',
      quotaTotalText: '5.00 TB',
      completedPaths: [{ side: 'NAS' as const, path: '/nas/pool0/u10001/data/Photos' }],
    },
    knownAccounts: {
      '115-acct-main': {
        accountId: '115-acct-main',
        accountName: '主账号',
        quotaUsedText: '1.20 TB',
        quotaTotalText: '5.00 TB',
        completedPaths: [{ side: 'NAS' as const, path: '/nas/pool0/u10001/data/Photos' }],
      },
      '115-acct-studio': {
        accountId: '115-acct-studio',
        accountName: '工作室账号',
        quotaUsedText: '200 GB',
        quotaTotalText: '5.00 TB',
        completedPaths: [],
      },
    },
    tasksByAccountId: {
      '115-acct-main': [
        {
          id: 'cs-1',
          accountId: '115-acct-main',
          name: '家庭相册上云',
          direction: 'upload' as const,
          nasPath: '/nas/pool0/u10001/data/Photos',
          cloudPath: '/Photos',
          schedule: '6h' as const,
          percent: 100,
          serverConfirmedCompleted: true,
          status: 'completed' as const,
          lastRunText: '已完成',
        },
        {
          id: 'cs-2',
          accountId: '115-acct-main',
          name: '影视归档',
          direction: 'upload' as const,
          nasPath: '/nas/pool0/u10001/data/Media',
          cloudPath: '/Media',
          schedule: '24h' as const,
          percent: 60,
          serverConfirmedCompleted: false,
          status: 'transferring' as const,
          lastRunText: '进行中',
        },
      ],
      '115-acct-studio': [],
    },
  };
  let sLog = openCloudLogoutModal(populatedBase);
  assert.equal(getCloudLogoutModalPresentation(sLog).primaryButtonLabel, '退出账号');
  const lv2 = getCloudLogoutModalPresentation(setCloudLogoutWipeOption(sLog, true));
  assert.equal(lv2.primaryButtonLabel, '清理并退出');
  assert.equal(lv2.primaryButtonTone, 'danger');
  assert.equal(lv2.showCompletedPaths, true);
  const logoutResult = executeCloudLogoutRecoveryAction(
    { ...setCloudLogoutWipeOption(sLog, false), logoutFailure: 'timeout_unknown' as const },
    'refresh_status',
    { reconciliationStatus: 'confirmed_logged_out' },
  );
  assert.equal(logoutResult.state.phase, 'qr_connecting');
  assert.equal(logoutResult.state.activeAccount, null);
  assert.equal(getActiveAccountTasks(logoutResult.state).length, 0);

  // Recovery actions (timeout_unknown, cleanup_incomplete, pause_failed)
  const unkState = { ...setCloudLogoutWipeOption(openCloudLogoutModal(populatedBase), true), logoutFailure: 'timeout_unknown' as const };
  assert.equal(executeCloudLogoutRecoveryAction(unkState, 'refresh_status').outcome, 'reconciliation_unavailable');
  assert.equal(executeCloudLogoutRecoveryAction(unkState, 'refresh_status', { reconciliationStatus: 'confirmed_connected' }).state.logoutFailure, null);
  assert.equal(executeCloudLogoutRecoveryAction(unkState, 'refresh_status', { reconciliationStatus: 'confirmed_logged_out' }).state.phase, 'qr_connecting');
  assert.equal(executeCloudLogoutRecoveryAction({ ...unkState, logoutFailure: 'cleanup_incomplete' }, 'continue_cleanup').outcome, 'blocked_backend_unconfirmed');
  assert.equal(executeCloudLogoutRecoveryAction({ ...unkState, logoutFailure: 'cleanup_incomplete' }, 'continue_cleanup', { serverConfirmedLoggedOut: true }).outcome, 'cleanup_completed');

  assert.equal(getCloudExceptionPresentation('aliyundrivesync', 'app_id_invalid', 'Cloud').primaryButtonLabel, '更换 App ID');
  assert.equal(getCloudExceptionPresentation('aliyundrivesync', 'auth_expired', 'Cloud').primaryButtonLabel, '重新扫码');
  assert.equal(getCloudExceptionPresentation('aliyundrivesync', 'network_unreachable', 'Cloud').primaryButtonLabel, '↻ 重试');
  assert.equal(resolveTaskProgressPresentation(40, false, 'error').tone, 'danger');
});

