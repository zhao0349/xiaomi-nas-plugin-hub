import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import {
  activeQrImage,
  LoginRequestGate,
  passwordAttemptRecovery,
  pollQrLoginStatus,
  pollTwofaPushStatus,
  preserveTwofaCodeAfterSelect,
  startLoginStatusPolling,
  twofaChannelShortLabel,
  twofaResendDeadline,
} from './AccountModals.tsx';
import { MiCloudApiError } from './client.ts';
import {
  classifyBatchRetryFailedResponse,
  classifyRunStatusBucket,
  deriveAccountFilterState,
  filterRunsByAccount,
  filterRunsByStatus,
  filterTasksByAccount,
  formatBatchTaskActionToast,
  formatCompactTimestamp,
  formatIsoTimestamp,
  formatTimestamp,
  invertTaskSelection,
  normalizeRunHistoryLimit,
  pruneTaskSelection,
  realtimeStatusMeta,
  resolveBatchTaskStatusMeta,
  resolveBatchToolbarMode,
  runStatusMeta,
  shouldAllowRunMessageExpand,
  toggleTaskSelection,
  triggerLabel,
  type MiCloudAccountSummary,
  type MiCloudRunRecord,
  type MiCloudTaskSummary,
} from './types.ts';

test('MiCloud task cards keep the run status separate from outstanding failures', async () => {
  const { TaskRunStatus } = await import('./TaskRunStatus');
  const render = (lastRunStatus: string, failedCount: number, runtimeState: MiCloudTaskSummary['runtimeState'] = 'idle') =>
    renderToStaticMarkup(React.createElement(TaskRunStatus, {
      task: { id: 'task', lastRunStatus, failedCount, runtimeState }, onInspect: () => {},
    }));
  for (const [status, label] of [['succeeded', '上次运行成功'], ['e2ee_required', '需解锁 E2EE'],
    ['interrupted', '运行中断'], ['cancelled', '已停止']]) {
    const html = render(status, 3);
    assert.ok(html.includes(label));
    assert.match(html, /<button[^>]+>查看失败项（3 项待处理）<\/button>/);
  }
  assert.match(render('succeeded', 1, 'running'), /运行中/);
  assert.doesNotMatch(render('succeeded', 0), /待处理|<button/);
});


test('MiCloudBackup realtime trigger label and account status badges', () => {
  assert.equal(triggerLabel('realtime'), '实时');
  assert.deepEqual(realtimeStatusMeta('connected'), { label: '实时监听中', tone: 'success' });
  assert.deepEqual(realtimeStatusMeta('connecting'), { label: '实时连接中', tone: 'primary' });
  assert.deepEqual(realtimeStatusMeta('reconnecting'), { label: '实时重连中', tone: 'warning' });
  assert.deepEqual(realtimeStatusMeta('auth_expired'), { label: '实时需重登', tone: 'danger' });
  assert.equal(realtimeStatusMeta('unknown'), null);
  assert.equal(realtimeStatusMeta('disabled'), null);
  assert.equal(realtimeStatusMeta(undefined), null);
  assert.equal(formatTimestamp(1e20), '—');
});

test('MiCloudBackup account filter state handles 0/1/2+ accounts, deletion fallback, and filtering', () => {
  const mkAcct = (id: string, nickname: string, maskedUserId: string): MiCloudAccountSummary => ({
    accountId: id,
    nickname,
    maskedUserId,
    status: 'ok',
    loginMethod: 'qr',
    quotaUsedBytes: 0,
    quotaTotalBytes: 100,
    quotaLevel: '',
    quotaStatus: 'none',
    e2eeStatus: 'closed',
    e2eeUnlocked: false,
    maxAppKeyVersion: null,
    localMaxAppKeyVersion: null,
    lastCheckAt: null,
    lastError: '',
  });
  const a1 = mkAcct('a1', '主力账号', '***1001');
  const a2 = mkAcct('a2', '备用账号', '***2002');

  const zero = deriveAccountFilterState([], 'a1');
  assert.equal(zero.showPicker, false);
  assert.equal(zero.effectiveAccountId, 'all');
  assert.deepEqual(zero.options, []);

  const one = deriveAccountFilterState([a1], 'all');
  assert.equal(one.showPicker, true);
  assert.equal(one.effectiveAccountId, 'a1');
  assert.equal(one.isFilteredToSingleOfMany, false);
  assert.equal(one.triggerText, '主力账号');
  assert.deepEqual(one.options, [{ value: 'a1', label: '主力账号', description: 'ID：***1001' }]);

  const multiAll = deriveAccountFilterState([a1, a2], 'all');
  assert.equal(multiAll.showPicker, true);
  assert.equal(multiAll.effectiveAccountId, 'all');
  assert.equal(multiAll.isFilteredToSingleOfMany, false);
  assert.equal(multiAll.triggerText, '全部账号');
  assert.equal(multiAll.options.length, 3);
  assert.equal(multiAll.options[0].value, 'all');
  assert.equal(multiAll.options[0].label, '全部小米账号');
  assert.equal(multiAll.options[1].label, '主力账号');
  assert.equal(multiAll.options[1].description, 'ID：***1001');

  const multiOne = deriveAccountFilterState([a1, a2], 'a2');
  assert.equal(multiOne.effectiveAccountId, 'a2');
  assert.equal(multiOne.isFilteredToSingleOfMany, true);
  assert.equal(multiOne.triggerText, '备用账号');

  const removedFallback = deriveAccountFilterState([a1, a2], 'deleted_acct');
  assert.equal(removedFallback.effectiveAccountId, 'all');
  assert.equal(removedFallback.isFilteredToSingleOfMany, false);

  const mkTask = (id: string, accountId: string) => ({ id, accountId }) as MiCloudTaskSummary;
  const tasks = [mkTask('t1', 'a1'), mkTask('t2', 'a2'), mkTask('t_orphan', 'removed')];
  assert.deepEqual(filterTasksByAccount(tasks, [a1, a2], 'a1').map((t) => t.id), ['t1']);
  assert.deepEqual(filterTasksByAccount(tasks, [a1, a2], 'all').map((t) => t.id), ['t1', 't2', 't_orphan']);
  assert.deepEqual(filterTasksByAccount([mkTask('t1', 'a1'), mkTask('t_orphan', 'removed')], [a1], 'a1').map((t) => t.id), ['t1', 't_orphan']);

  const mkRun = (runId: string, accountId: string) => ({ runId, accountId }) as MiCloudRunRecord;
  const runs = [mkRun('r1', 'a1'), mkRun('r2', 'a2'), mkRun('r_orphan', 'removed')];
  assert.deepEqual(filterRunsByAccount(runs, [a1, a2], 'a2').map((r) => r.runId), ['r2']);
  assert.deepEqual(filterRunsByAccount(runs, [a1, a2], 'all').map((r) => r.runId), ['r1', 'r2', 'r_orphan']);
  assert.deepEqual(filterRunsByAccount([mkRun('r1', 'a1'), mkRun('r_orphan', 'removed')], [a1], 'a1').map((r) => r.runId), ['r1', 'r_orphan']);

  assert.equal(normalizeRunHistoryLimit(30), 30);
  assert.equal(normalizeRunHistoryLimit(50), 50);
  assert.equal(normalizeRunHistoryLimit(100), 100);
  assert.equal(normalizeRunHistoryLimit(75), 30);
  assert.equal(normalizeRunHistoryLimit(undefined), 30);

  const rOk = { runId: 'ok', accountId: 'a1', status: 'succeeded', failedCount: 0 } as MiCloudRunRecord;
  const rOkWithFailed = { runId: 'okf', accountId: 'a1', status: 'succeeded', failedCount: 1 } as MiCloudRunRecord;
  const rPartial = { runId: 'pt', accountId: 'a1', status: 'partial', failedCount: 2 } as MiCloudRunRecord;
  const rFail = { runId: 'fl', accountId: 'a1', status: 'failed', failedCount: 0 } as MiCloudRunRecord;
  const rCancel = { runId: 'cc', accountId: 'a1', status: 'cancelled', failedCount: 0 } as MiCloudRunRecord;
  assert.equal(classifyRunStatusBucket(rOk), 'completed');
  assert.equal(classifyRunStatusBucket(rOkWithFailed), 'error');
  assert.equal(classifyRunStatusBucket(rPartial), 'error');
  assert.equal(classifyRunStatusBucket(rFail), 'error');
  assert.equal(classifyRunStatusBucket(rCancel), 'other');
  const statusList = [rOk, rOkWithFailed, rPartial, rFail, rCancel];
  assert.deepEqual(filterRunsByStatus(statusList, 'all').map((r) => r.runId), ['ok', 'okf', 'pt', 'fl', 'cc']);
  assert.deepEqual(filterRunsByStatus(statusList, 'completed').map((r) => r.runId), ['ok']);
  assert.deepEqual(filterRunsByStatus(statusList, 'error').map((r) => r.runId), ['okf', 'pt', 'fl']);

  const nowMs = new Date(2026, 11, 27, 18, 0, 0).getTime();
  assert.equal(formatCompactTimestamp(null, nowMs), '从未');
  assert.equal(formatCompactTimestamp(undefined, nowMs), '从未');
  assert.equal(formatCompactTimestamp(Number.NaN, nowMs), '从未');
  assert.equal(formatCompactTimestamp(new Date(2026, 11, 27, 16, 8, 0).getTime() / 1000, nowMs), '12-27 16:08');
  assert.equal(formatCompactTimestamp(new Date(2025, 11, 27, 9, 5, 0).getTime() / 1000, nowMs), '2025-12-27 09:05');
  assert.equal(formatIsoTimestamp(null), null);
  assert.equal(formatIsoTimestamp(undefined), null);
  assert.equal(formatIsoTimestamp(0), null);
  assert.equal(formatIsoTimestamp(Number.NaN), null);
  assert.equal(formatIsoTimestamp(1e20), null);
  assert.equal(formatIsoTimestamp(Date.UTC(2026, 11, 27, 8, 8, 0) / 1000), '2026-12-27T08:08:00.000Z');

  assert.equal(shouldAllowRunMessageExpand(''), false);
  assert.equal(shouldAllowRunMessageExpand('   '), false);
  assert.equal(shouldAllowRunMessageExpand('备份完成：新增 2，跳过 108'), false);
  assert.equal(shouldAllowRunMessageExpand('a'.repeat(36)), false);
  assert.equal(shouldAllowRunMessageExpand('a'.repeat(37)), true);
  assert.equal(shouldAllowRunMessageExpand('第一行\n第二行'), true);

  assert.deepEqual(toggleTaskSelection(['t1'], 't2'), ['t1', 't2']);
  assert.deepEqual(toggleTaskSelection(['t1', 't2'], 't1'), ['t2']);
  assert.deepEqual(invertTaskSelection(['t1', 't2', 't3'], ['t2']), ['t1', 't3']);
  assert.deepEqual(invertTaskSelection(['t1', 't2'], []), ['t1', 't2']);
  assert.deepEqual(pruneTaskSelection(['t1', 't3'], ['t1', 't2', 't3']), ['t1', 't3']);

  assert.equal(
    formatBatchTaskActionToast('run', { succeeded: 2, skippedActive: 1, failed: 0 }),
    '已将 2 个任务加入备份队列，1 个已在运行或排队中',
  );
  assert.equal(
    formatBatchTaskActionToast('verify_quick', { succeeded: 1, skippedActive: 0, failed: 1 }),
    '已将 1 个任务加入快速校验队列，1 个失败',
  );
  assert.equal(
    formatBatchTaskActionToast('verify_deep', { succeeded: 3, skippedActive: 0, failed: 0 }),
    '已将 3 个任务加入深度校验队列',
  );
  assert.equal(
    formatBatchTaskActionToast('delete', { succeeded: 2, skippedActive: 0, failed: 0 }),
    '已删除 2 个备份任务（NAS 已备份文件保持不变）',
  );
  assert.equal(
    formatBatchTaskActionToast('delete', { succeeded: 1, skippedActive: 0, failed: 2 }),
    '已删除 1 个备份任务，2 个删除失败',
  );
  assert.equal(
    formatBatchTaskActionToast('delete', { succeeded: 0, skippedActive: 0, failed: 1 }),
    '删除失败（1 个任务未能删除）',
  );
  assert.equal(
    formatBatchTaskActionToast('retry_failed', { succeeded: 1, skippedActive: 0, failed: 0 }),
    '已将 1 个任务加入失败项重试队列',
  );
  assert.equal(
    formatBatchTaskActionToast('retry_failed', {
      succeeded: 1,
      skippedActive: 1,
      failed: 0,
      skippedNoFailed: 2,
      skippedRebuildPending: 1,
    }),
    '已将 1 个任务加入失败项重试队列，1 个已在运行或排队中，2 个无失败项已跳过，1 个待完成重建已跳过',
  );
  assert.equal(
    formatBatchTaskActionToast('retry_failed', {
      succeeded: 0,
      skippedActive: 0,
      failed: 0,
      skippedNoFailed: 2,
    }),
    '2 个无失败项已跳过',
  );

  assert.deepEqual(
    resolveBatchTaskStatusMeta({ runtimeState: 'idle', lastRunStatus: 'succeeded', failedCount: 1 }),
    { label: '上次运行成功', tone: 'warning' },
  );
  assert.deepEqual(
    resolveBatchTaskStatusMeta({ runtimeState: 'idle', lastRunStatus: 'succeeded', failedCount: 0 }),
    { label: '成功', tone: 'success' },
  );
  assert.deepEqual(
    resolveBatchTaskStatusMeta({ runtimeState: 'running', lastRunStatus: 'succeeded', failedCount: 2 }),
    { label: '运行中', tone: 'primary' },
  );
  assert.deepEqual(
    resolveBatchTaskStatusMeta({ runtimeState: 'idle', lastRunStatus: 'partial', failedCount: 1 }),
    { label: '部分失败', tone: 'warning' },
  );

  const toolbarMetrics = {
    fullLeftWidth: 215,
    compactLeftWidth: 118,
    fullRightWidth: 215,
    minGap: 12,
  };
  assert.equal(resolveBatchToolbarMode(540, toolbarMetrics), 'full');
  assert.equal(resolveBatchToolbarMode(442, toolbarMetrics), 'full');
  assert.equal(resolveBatchToolbarMode(441, toolbarMetrics), 'collapse-left');
  assert.equal(resolveBatchToolbarMode(345, toolbarMetrics), 'collapse-left');
  assert.equal(resolveBatchToolbarMode(344, toolbarMetrics), 'collapse-both');
  assert.equal(resolveBatchToolbarMode(0, toolbarMetrics), 'full');
  assert.equal(resolveBatchToolbarMode(Number.NaN, toolbarMetrics), 'full');

  const narrowToolbarMetrics = {
    fullLeftWidth: 280,
    compactLeftWidth: 159,
    fullRightWidth: 310,
    compactRightWidth: 159,
    minGap: 8,
  };
  assert.equal(resolveBatchToolbarMode(348, narrowToolbarMetrics), 'collapse-both');
  assert.equal(resolveBatchToolbarMode(326, narrowToolbarMetrics), 'collapse-both');
  assert.equal(resolveBatchToolbarMode(325, narrowToolbarMetrics), 'stack-compact');
  assert.equal(resolveBatchToolbarMode(278, narrowToolbarMetrics), 'stack-compact');

  assert.deepEqual(
    classifyBatchRetryFailedResponse({ queued: true, mode: 'retry_failed' }),
    { outcome: 'queued' },
  );
  assert.deepEqual(
    classifyBatchRetryFailedResponse({
      queued: false,
      skipped: true,
      rebuildPending: true,
      reason: 'rebuild_pending',
      mode: 'retry_failed',
    }),
    { outcome: 'skipped_rebuild_pending' },
  );
  assert.deepEqual(
    classifyBatchRetryFailedResponse({ queued: false, alreadyRunning: true }),
    { outcome: 'skipped_active' },
  );
  assert.deepEqual(
    classifyBatchRetryFailedResponse({ queued: false, alreadyQueued: true }),
    { outcome: 'skipped_active' },
  );
  assert.equal(
    classifyBatchRetryFailedResponse({ queued: true, mode: 'rebuild_sync' }).outcome,
    'failed',
  );
  assert.equal(
    classifyBatchRetryFailedResponse({ queued: true }).outcome,
    'failed',
  );
  assert.equal(
    classifyBatchRetryFailedResponse({ mode: 'retry_failed' }).outcome,
    'failed',
  );
  assert.equal(
    classifyBatchRetryFailedResponse({}).outcome,
    'failed',
  );
  assert.equal(
    classifyBatchRetryFailedResponse({ queued: false }).outcome,
    'failed',
  );
});


test('MiCloud login requests reject duplicates and ignore responses from a cancelled opening', () => {
  const gate = new LoginRequestGate();
  const first = gate.begin();
  assert.ok(first);
  assert.equal(gate.begin(), null);
  assert.equal(gate.isCurrent(first), true);
  // Changing the login method, closing the dialog or discarding a flow aborts
  // the pending request; a late result/finally must not affect the new one.
  gate.cancel();
  assert.equal(first.signal.aborted, true);
  const second = gate.begin();
  assert.ok(second);
  assert.equal(gate.isCurrent(first), false);
  assert.equal(gate.finish(first), false);
  assert.equal(gate.begin(), null);
  assert.equal(gate.isCurrent(second), true);
  assert.equal(gate.finish(second), true);
  assert.equal(gate.isCurrent(second), false);
  assert.ok(gate.begin());
  gate.cancel();
});


test('MiCloud QR images are only scannable while polling a live flow', async () => {
  for (const status of ['waiting', 'scanned']) assert.equal(activeQrImage(status, 'old QR'), 'old QR');
  for (const status of ['', 'loading', 'error', 'expired', 'cancelled', 'completed']) {
    assert.equal(activeQrImage(status, 'old QR'), '');
  }
  const missing = await pollQrLoginStatus('gone', async () => {
    throw new MiCloudApiError('会话不存在', 'QR_FLOW_NOT_FOUND', 404);
  });
  assert.equal(missing?.status, 'expired');
  assert.equal(missing?.flowId, 'gone');
  assert.equal(missing?.error, null, 'the active login tab supplies the retry instruction');
  assert.equal(await pollQrLoginStatus('live', async () => {
    throw new MiCloudApiError('网络中断', 'NETWORK_ERROR', 0);
  }), null);
});

test('MiCloud submitted password challenge resets on definitive failure, not retryable errors', () => {
  for (const stage of ['captcha', 'twofa'] as const) {
    for (const [code, status] of [
      ['LOGIN_FAILED', 401], ['LOGIN_FLOW_NOT_FOUND', 404], ['LOGIN_2FA_SEND_FAILED', 502], ['NETWORK_ERROR', 502],
    ] as const) {
      assert.equal(passwordAttemptRecovery(new MiCloudApiError('保留这个错误原因', code, status), stage), 'restart');
    }
    for (const [code, status] of [
      ['LOGIN_FLOW_BUSY', 409], ['LOGIN_INVALID_CODE', 400], ['LOGIN_2FA_WRONG', 400],
    ] as const) {
      assert.equal(passwordAttemptRecovery(new MiCloudApiError('可重试', code, status), stage), 'keep');
    }
  }
});

test('MiCloud login transport failure cannot reuse a possibly consumed CAPTCHA or two-factor ticket', () => {
  for (const [code, status] of [['NETWORK_ERROR', 0], ['TIMEOUT', 0], [null, 502]] as const) {
    const error = new MiCloudApiError('结果未知', code, status);
    assert.equal(passwordAttemptRecovery(error, 'captcha'), 'refresh');
    assert.equal(passwordAttemptRecovery(error, 'twofa'), 'check-account');
  }
});

test('MiCloud history displays recovered interrupted runs clearly', () => {
  assert.deepEqual(runStatusMeta('interrupted'), { label: '运行中断', tone: 'warning' });
  assert.equal(classifyRunStatusBucket({ status: 'interrupted', failedCount: 0 }), 'error');
});

test('MiCloud two-factor push polling and short channel labels handle expiry and transient errors', async () => {
  assert.equal(twofaChannelShortLabel('device_push'), '小米设备');
  assert.equal(twofaChannelShortLabel('device_code'), '小米设备');
  assert.equal(twofaChannelShortLabel('phone'), '手机短信');
  assert.equal(twofaChannelShortLabel('email'), '邮箱');

  const waiting = await pollTwofaPushStatus('flow-1', async () => ({
    flowId: 'flow-1',
    channel: 'device_push',
    status: 'waiting',
    error: null,
    account: null,
  }) as never);
  assert.equal(waiting?.status, 'waiting');

  const expired = await pollTwofaPushStatus('flow-2', async () => {
    throw new MiCloudApiError('expired', 'LOGIN_FLOW_NOT_FOUND', 404);
  });
  assert.equal(expired?.status, 'expired');
  assert.equal(expired?.terminal, true);

  const transient = await pollTwofaPushStatus('flow-3', async () => {
    throw new MiCloudApiError('network', 'NETWORK_ERROR', 0);
  });
  assert.equal(transient, null);
});

test('MiCloud QR and push status requests forward their cancellation signal', async () => {
  const controller = new AbortController();
  const signals: (AbortSignal | undefined)[] = [];
  for (const poll of [pollQrLoginStatus, pollTwofaPushStatus]) {
    await poll('fixture', async (_path, signal) => {
      signals.push(signal);
      throw new MiCloudApiError('network', 'NETWORK_ERROR', 0);
    }, controller.signal);
  }
  assert.deepEqual(signals, [controller.signal, controller.signal]);
});

test('MiCloud login polling is serial and ignores a response that arrives after cancellation', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  let resolve: (status: string | null) => void = () => {};
  const signals: AbortSignal[] = [];
  const statuses: string[] = [];
  const cancel = startLoginStatusPolling<string>(
    (signal) => {
      signals.push(signal);
      return new Promise((done) => { resolve = done; });
    },
    (status) => statuses.push(status),
  );
  try {
    t.mock.timers.tick(2000);
    assert.equal(signals.length, 1);
    t.mock.timers.tick(6000);
    assert.equal(signals.length, 1, 'no overlapping status requests while the first is pending');
    resolve('waiting');
    await Promise.resolve();
    assert.deepEqual(statuses, ['waiting']);
    t.mock.timers.tick(1999);
    assert.equal(signals.length, 1);
    t.mock.timers.tick(1);
    assert.equal(signals.length, 2);
    cancel();
    assert.equal(signals[1].aborted, true);
    resolve('completed');
    await Promise.resolve();
    t.mock.timers.tick(10000);
    assert.deepEqual(statuses, ['waiting'], 'late completion must not publish or restart polling');
    assert.equal(signals.length, 2);
  } finally {
    cancel();
  }
});

test('MiCloud a rejected send retains input only when the original sent channel is confirmed', () => {
  const restored = { channel: 'phone' as const, challengeSent: true, sendError: 'New send was rejected' };
  assert.equal(preserveTwofaCodeAfterSelect(restored, 'phone'), true);
  assert.equal(preserveTwofaCodeAfterSelect(restored, null), false);
  assert.equal(preserveTwofaCodeAfterSelect(restored, 'email'), false);
  assert.equal(preserveTwofaCodeAfterSelect({ ...restored, challengeSent: false }, 'phone'), false);
  assert.equal(preserveTwofaCodeAfterSelect({ ...restored, challengeSent: undefined }, 'phone'), false);
  assert.equal(preserveTwofaCodeAfterSelect({ ...restored, sendError: undefined }, 'phone'), false);
});

test('MiCloud resend uses only a bounded, positive server hint', () => {
  assert.equal(twofaResendDeadline(30, 10_000), 40_000);
  for (const wait of [undefined, 0, -1, 0.5, NaN, Infinity, 86401]) {
    assert.equal(twofaResendDeadline(wait, 10_000), 0);
  }
});


test('rebuild opens as a task-creation confirmation instead of pre-scanning directories', async () => {
  const { RebuildModal } = await import('./RebuildModal');
  const html = renderToStaticMarkup(React.createElement(RebuildModal, {
    draft: { targetDir: '/nas/pool0/u12345/data/Photos' },
    accountLabel: '合成账号', onClose: () => {}, onSubmitted: () => {},
  }));
  assert.match(html, /data-testid="mcb-rebuild-dialog"/);
  assert.match(html, /后台核对并继续同步/);
  assert.match(html, /一致文件核验后直接入库/);
  assert.match(html, /重名但内容不一致的文件原样保留/);
  assert.match(html, /type="checkbox"[^>]*data-testid="mcb-rebuild-explicit-confirm"/);
  assert.match(html, /disabled="" data-testid="mcb-rebuild-confirm"/);
  assert.doesNotMatch(html, /mcb-rebuild-scan|完整扫描|尚未取得可计算的总量/);
});

test('rebuild conflict choices submit only chosen items or a compact all-pending default with visible overrides', async () => {
  const { buildConflictRequest } = await import('./FailedItemsModal');
  const base = { albumId:'synthetic', isShared:false, fileName:'name', errorMessage:'合成数据', attempts:1, updatedAt:0 };
  const items = [
    { ...base, itemId:'media', errorCode:'REBUILD_CONFLICT', allowedDecisions:['keep_cloud','keep_local','keep_both'] as const },
    { ...base, itemId:'folder', errorCode:'REBUILD_TYPE_CONFLICT', allowedDecisions:['keep_local'] as const },
    { ...base, itemId:'ordinary', errorCode:'NETWORK_ERROR', allowedDecisions:[] as const },
  ].map(item => ({ ...item, allowedDecisions:[...item.allowedDecisions] }));
  assert.equal(buildConflictRequest('task', items, 2100, '', new Map()), null);
  assert.deepEqual(buildConflictRequest('task', items, 2100, '', new Map([['media','keep_both'], ['ordinary','keep_cloud']])),
    {taskId:'task',actions:[{itemId:'media',action:'keep_both'}]});
  assert.equal(buildConflictRequest('task', items, 2100, 'keep_cloud', new Map()), null);
  assert.deepEqual(buildConflictRequest('task', items, 2100, 'keep_cloud', new Map([['folder','keep_local']])),
    {taskId:'task',defaultAction:'keep_cloud',actions:[{itemId:'folder',action:'keep_local'}]});
  assert.deepEqual(buildConflictRequest('task', items, 2100, 'keep_local', new Map()),
    {taskId:'task',defaultAction:'keep_local',actions:[]});
});
