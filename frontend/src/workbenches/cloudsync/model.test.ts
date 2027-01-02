import test from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { resolveTaskProgressPresentation } from '../../lib/pluginWorkbenches.ts';
import {
  createInitialCloudSyncState,
  executeCloudLogoutRecoveryAction,
  formatCloudSyncBytes,
  formatCloudSyncHistoryTimestamp,
  formatCloudSyncTaskRuleSummary,
  getActiveAccountTasks,
  getCloudExceptionPresentation,
  getCloudLogoutModalPresentation,
  normalizeCloudSyncExtensions,
  normalizeCloudSyncTaskHistoryPayload,
  openChangeAppIdFlow,
  openCloudLogoutModal,
  parseCloudSyncRuleList,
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
  const sLog = openCloudLogoutModal(populatedBase);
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

test('CloudSync filter parsing, byte formatting, and task rule summary helpers', () => {
  assert.deepEqual(
    parseCloudSyncRuleList('*.tmp\n.DS_Store, @eaDir/**，*.tmp\n  '),
    ['*.tmp', '.DS_Store', '@eaDir/**'],
  );
  assert.deepEqual(
    normalizeCloudSyncExtensions('tmp, .LOG, *.part, .tmp'),
    ['.tmp', '.log', '.part'],
  );
  assert.equal(formatCloudSyncBytes(0), '0 B');
  assert.equal(formatCloudSyncBytes(512), '512 B');
  assert.equal(formatCloudSyncBytes(1536), '1.5 KB');
  assert.equal(formatCloudSyncBytes(5 * 1024 * 1024), '5.0 MB');
  assert.equal(formatCloudSyncBytes(2 * 1024 * 1024 * 1024), '2.00 GB');

  const chips = formatCloudSyncTaskRuleSummary({
    id: 't1',
    accountId: 'a1',
    name: 'Bidirectional Photos',
    direction: 'bidirectional',
    nasPath: '/nas/pool0/u10001/data/Photos',
    cloudPath: '/Photos',
    schedule: '6h',
    percent: 100,
    serverConfirmedCompleted: true,
    status: 'completed',
    lastRunText: 'ok',
    conflictPolicy: 'prefer_local',
    filters: {
      excludeGlobs: ['.DS_Store'],
      excludeExtensions: ['.tmp', '.part'],
      maxFileSizeBytes: 500 * 1024 * 1024,
    },
    uploadLimitKbps: 1024,
    downloadLimitKbps: 2048,
  });
  assert.deepEqual(chips, [
    '双向 · 本地优先',
    '排除 3 项',
    '单文件 ≤ 500.0 MB',
    '限速 ↑1024 / ↓2048 KB/s',
  ]);
});

test('CloudSync cross-layer history contract: real Python get_task_history() 21 entries -> frontend parser & timestamp formatter', async () => {
  const { execFileSync } = await import('node:child_process');
  const pyScript = `
import json, tempfile
from pathlib import Path
from hub.services.cloudsync_service import CloudSyncBackend, CloudProviderGateway

class _StubGw(CloudProviderGateway):
    def verify_and_start_device_auth(self, provider_id, app_id):
        return {"qrCodeToken": "q1", "qrUrl": "https://example.invalid/q1", "expiresInSec": 300}
    def poll_device_auth(self, provider_id, app_id, qr_code_token):
        return {"status": "authorized", "accountId": "acct-21", "accountName": "U21", "accessToken": "t", "refreshToken": "r"}
    def probe_account_health(self, provider_id, app_id, access_token):
        return {"ok": True}
    def execute_resumable_sync(self, **kw):
        return {"completed": True, "transferredBytes": 0}

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    pool = root / "nas" / "pool0"
    (pool / "u10001" / "data" / "Sync21").mkdir(parents=True)
    ts = [1775989000]
    b = CloudSyncBackend(
        provider_id="115sync",
        state_dir=root / "state",
        pool_mount=pool,
        owner_id="u10001",
        gateway=_StubGw(),
        wall_clock=lambda: ts[0],
        start_workers=False,
        require_pool_ready=False,
        require_pool_mount=False,
    )
    try:
        b.verify_and_save_app_id("app-21")
        b.poll_qr_session()
        t = b.create_task(
            name="CrossLayer21",
            direction="bidirectional",
            nas_path="/nas/pool0/u10001/data/Sync21",
            cloud_path="/Sync21",
            schedule="manual",
        )
        for i in range(21):
            ts[0] = 1775989000 + i * 60
            b._append_task_history(
                "acct-21",
                t["id"],
                path=f"dir/item-{i:02d}.bin",
                direction="bidirectional",
                status="transferred" if i % 2 == 0 else "skipped",
                bytes_count=1024 * (i + 1),
                reason="" if i % 2 == 0 else "命中排除规则",
            )
        p1 = b.get_task_history(task_id=t["id"], page=1, page_size=20)
        p2 = b.get_task_history(task_id=t["id"], page=2, page_size=20)
        print(json.dumps({"p1": p1, "p2": p2}, ensure_ascii=False))
    finally:
        b.close()
`;
  const rawJson = execFileSync('python3', ['-X', 'utf8', '-c', pyScript], {
    cwd: process.cwd(),
    encoding: 'utf-8',
  });
  const { p1: rawP1, p2: rawP2 } = JSON.parse(rawJson) as { p1: unknown; p2: unknown };

  const page1 = normalizeCloudSyncTaskHistoryPayload(rawP1, 1);
  assert.ok(page1);
  assert.equal(page1.entries.length, 20);
  assert.equal(page1.total, 21);
  assert.equal(page1.page, 1);
  assert.equal(page1.totalPages, 2);
  assert.equal(page1.hasMore, true);
  assert.equal(page1.page < page1.totalPages, true);
  assert.equal(page1.entries[0].path, 'dir/item-20.bin');
  const formatted1 = formatCloudSyncHistoryTimestamp(page1.entries[0].timestamp);
  assert.match(formatted1, /^2026\//);

  const page2 = normalizeCloudSyncTaskHistoryPayload(rawP2, 2);
  assert.ok(page2);
  assert.equal(page2.entries.length, 1);
  assert.equal(page2.total, 21);
  assert.equal(page2.page, 2);
  assert.equal(page2.totalPages, 2);
  assert.equal(page2.hasMore, false);
  assert.equal(page2.page >= page2.totalPages, true);
  assert.equal(page2.entries[0].path, 'dir/item-00.bin');
  const formatted2 = formatCloudSyncHistoryTimestamp(page2.entries[0].timestamp);
  assert.match(formatted2, /^2026\//);
});
