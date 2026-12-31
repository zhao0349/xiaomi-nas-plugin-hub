import assert from 'node:assert/strict';
import test from 'node:test';
import {
  collectRetryableBatchTargets,
  computeBatchOverallPercent,
  defaultSelectedTargets,
  formatBatchTerminalToast,
  formatIgnoreRuleLabel,
  formatSingleCheckToast,
  formatUpdateSummaryText,
  isBatchActive,
  isHubDisconnectError,
  partitionUpdateItems,
  resolveFocusedBatchStatus,
  type BatchUpdateSnapshot,
  type UpdateCenterSnapshot,
} from './updateCenterState';

function makeSnapshot(overrides: Partial<UpdateCenterSnapshot> = {}): UpdateCenterSnapshot {
  return {
    checking: false,
    lastCheckedAt: 1760000000,
    badgeCount: 2,
    sourceError: null,
    hub: {
      targetKey: 'hub',
      id: 'hub',
      name: 'Hub 本体',
      currentVersion: '1.5.0',
      latestVersion: '1.5.1',
      status: 'available',
      message: '',
      hasUpdate: true,
      ignored: false,
      ignoreRule: null,
      eligible: true,
      ineligibleReason: '',
      canCheck: true,
    },
    plugins: [
      {
        targetKey: 'plugin:nvr',
        id: 'nvr',
        name: 'NVR 录像',
        icon: 'icons/nvr.png',
        categoryLabel: '影音',
        installedVersion: '1.1.0',
        latestVersion: '1.2.0',
        sourceId: 'official',
        sourceName: '内置第一方源',
        hasUpdate: true,
        ignored: false,
        ignoreRule: null,
        eligible: true,
        ineligibleReason: '',
        canCheck: true,
      },
      {
        targetKey: 'plugin:webdav',
        id: 'webdav',
        name: 'WebDAV',
        icon: 'icons/webdav.png',
        categoryLabel: '文件',
        installedVersion: '0.2.0',
        latestVersion: '0.3.0',
        sourceId: 'third',
        sourceName: '第三方源',
        hasUpdate: true,
        ignored: true,
        ignoreRule: { mode: 'version', version: '0.3.0' },
        eligible: true,
        ineligibleReason: '',
        canCheck: true,
      },
      {
        targetKey: 'plugin:songloft',
        id: 'songloft',
        name: '小爱点歌台',
        icon: 'icons/songloft.png',
        categoryLabel: '影音',
        installedVersion: '0.1.11',
        latestVersion: '0.1.11',
        sourceId: 'official',
        sourceName: '内置第一方源',
        hasUpdate: false,
        ignored: false,
        ignoreRule: null,
        eligible: false,
        ineligibleReason: '',
        canCheck: true,
      },
    ],
    batch: null,
    auto: null,
    ...overrides,
  };
}

test('partitionUpdateItems separates pending, ignored, and up-to-date items', () => {
  const snap = makeSnapshot();
  const { pendingUpdates, ignoredItems, upToDateItems } = partitionUpdateItems(snap);
  assert.deepEqual(
    pendingUpdates.map((e) => e.item.targetKey),
    ['hub', 'plugin:nvr'],
  );
  assert.deepEqual(
    ignoredItems.map((e) => e.item.targetKey),
    ['plugin:webdav'],
  );
  assert.deepEqual(
    upToDateItems.map((e) => e.item.targetKey),
    ['plugin:songloft'],
  );
  assert.deepEqual(defaultSelectedTargets(pendingUpdates), ['hub', 'plugin:nvr']);
});

test('formatSingleCheckToast reports ignored version accurately', () => {
  assert.equal(
    formatSingleCheckToast({
      kind: 'ignored_version',
      targetKey: 'plugin:nvr',
      targetName: 'NVR 录像',
      latestVersion: '1.2.0',
      ignoredVersion: '1.2.0',
      message: '最新版本为 1.2.0，已配置为忽略该版本',
    }),
    '最新版本为 1.2.0，已配置为忽略该版本',
  );
  assert.equal(
    formatSingleCheckToast({
      kind: 'installing',
      targetKey: 'hub',
      targetName: 'Hub 本体',
      latestVersion: '1.5.1',
      ignoredVersion: null,
      message: 'Hub 更新正在进行中',
    }),
    'Hub 更新正在进行中',
  );
  assert.equal(formatIgnoreRuleLabel({ mode: 'all' }), '已永久忽略更新');
  assert.equal(formatIgnoreRuleLabel({ mode: 'version', version: '1.2.0' }), '已忽略 1.2.0');
});

test('isHubDisconnectError distinguishes gateway disconnect from structured backend errors', () => {
  assert.equal(isHubDisconnectError(502, null), true);
  assert.equal(isHubDisconnectError(503, undefined), true);
  assert.equal(isHubDisconnectError(504, {}), true);
  assert.equal(
    isHubDisconnectError(503, {
      ok: false,
      errorCode: 'UPDATE_SERVICE_UNAVAILABLE',
      error: '当前环境未启用 NAS 系统更新服务。',
    }),
    false,
  );
  assert.equal(
    isHubDisconnectError(503, { ok: false, error: '更新中心未启用' }),
    false,
  );
  assert.equal(isHubDisconnectError(409, null), false);
  assert.equal(isHubDisconnectError(500, null), false);
});

test('batch progress, summary text, and terminal toast', () => {
  const batch: BatchUpdateSnapshot = {
    batchId: 'b1',
    status: 'running',
    createdAt: 1,
    updatedAt: 2,
    finishedAt: null,
    cancelRequested: false,
    currentTarget: 'plugin:nvr',
    hubFromVersion: '1.5.0',
    hubTargetVersion: '1.5.1',
    items: [
      {
        targetKey: 'hub',
        targetType: 'hub',
        targetId: 'hub',
        name: 'Hub 本体',
        sourceId: 'official',
        sourceName: '内置第一方源',
        fromVersion: '1.5.0',
        toVersion: '1.5.1',
        status: 'succeeded',
        stage: '已完成',
        detail: '',
        percent: 100,
        progressMode: 'determinate',
      },
      {
        targetKey: 'plugin:nvr',
        targetType: 'plugin',
        targetId: 'nvr',
        name: 'NVR',
        sourceId: 'official',
        sourceName: '内置第一方源',
        fromVersion: '1.1.0',
        toVersion: '1.2.0',
        status: 'running',
        stage: '正在下载',
        detail: '',
        percent: 50,
        progressMode: 'determinate',
      },
    ],
  };

  assert.equal(isBatchActive(batch), true);
  assert.equal(formatUpdateSummaryText(makeSnapshot({ batch })), '正在批量更新（2/2）');
  const prog = computeBatchOverallPercent(batch);
  assert.equal(prog.mode, 'determinate');
  assert.equal(prog.percent, 75);
  assert.equal(prog.doneCount, 1);

  assert.equal(
    formatBatchTerminalToast({
      ...batch,
      status: 'completed',
      items: [batch.items[0], { ...batch.items[1], status: 'failed' }],
    }),
    '批量更新结束（成功 1 项，失败 1 项）',
  );
  assert.equal(
    formatBatchTerminalToast({
      ...batch,
      status: 'cancelled',
      items: [batch.items[0], { ...batch.items[1], status: 'cancelled' }],
    }),
    '批量更新已取消：已完成 1 项，已取消 1 项',
  );
});

test('collectRetryableBatchTargets filters failed/interrupted eligible items and enforces requiresHubUpgrade', () => {
  assert.deepEqual(collectRetryableBatchTargets(null), []);
  assert.deepEqual(collectRetryableBatchTargets(makeSnapshot({ batch: null })), []);

  const makeBatchItem = (
    targetKey: string,
    status: BatchUpdateSnapshot['items'][number]['status'],
  ): BatchUpdateSnapshot['items'][number] => ({
    targetKey,
    targetType: targetKey === 'hub' ? 'hub' : 'plugin',
    targetId: targetKey === 'hub' ? 'hub' : targetKey.replace('plugin:', ''),
    name: targetKey,
    sourceId: 'official',
    sourceName: '内置第一方源',
    fromVersion: '1.0.0',
    toVersion: '1.1.0',
    status,
    stage: status,
    detail: '',
    percent: null,
    progressMode: 'indeterminate',
    error: status === 'failed' ? '网络超时' : null,
  });

  const baseBatch: BatchUpdateSnapshot = {
    batchId: 'b-retry',
    status: 'failed',
    createdAt: 1,
    updatedAt: 2,
    finishedAt: 3,
    cancelRequested: false,
    currentTarget: null,
    hubFromVersion: '1.5.0',
    hubTargetVersion: '1.5.1',
    items: [
      makeBatchItem('hub', 'succeeded'),
      makeBatchItem('plugin:nvr', 'failed'),
      makeBatchItem('plugin:webdav', 'failed'), // ignored in makeSnapshot()
      makeBatchItem('plugin:songloft', 'interrupted'), // up-to-date in makeSnapshot()
    ],
  };

  // Only plugin:nvr is failed + pending + eligible
  assert.deepEqual(collectRetryableBatchTargets(makeSnapshot({ batch: baseBatch })), ['plugin:nvr']);

  // Exclude requiresHubUpgrade plugin when hub is NOT in the retry list
  const snapRequiringHub = makeSnapshot({
    plugins: makeSnapshot().plugins.map((p) =>
      p.targetKey === 'plugin:nvr' ? { ...p, requiresHubUpgrade: true } : p,
    ),
    batch: baseBatch,
  });
  assert.deepEqual(collectRetryableBatchTargets(snapRequiringHub), []);

  // Include requiresHubUpgrade plugin when hub IS in the retry list
  const snapWithFailedHub = makeSnapshot({
    plugins: makeSnapshot().plugins.map((p) =>
      p.targetKey === 'plugin:nvr' ? { ...p, requiresHubUpgrade: true } : p,
    ),
    batch: {
      ...baseBatch,
      items: [
        makeBatchItem('hub', 'interrupted'),
        makeBatchItem('plugin:nvr', 'failed'),
      ],
    },
  });
  assert.deepEqual(collectRetryableBatchTargets(snapWithFailedHub), ['hub', 'plugin:nvr']);

  // Exclude ineligible failed items
  const snapIneligible = makeSnapshot({
    plugins: makeSnapshot().plugins.map((p) =>
      p.targetKey === 'plugin:nvr' ? { ...p, eligible: false } : p,
    ),
    batch: baseBatch,
  });
  assert.deepEqual(collectRetryableBatchTargets(snapIneligible), []);

  // Guard against retrying a different batch when expectedBatchId is specified
  assert.deepEqual(collectRetryableBatchTargets(makeSnapshot({ batch: baseBatch }), 'b-retry'), ['plugin:nvr']);
  assert.deepEqual(collectRetryableBatchTargets(makeSnapshot({ batch: baseBatch }), 'b-older-A'), []);
});

test('resolveFocusedBatchStatus detects matched vs stale batch notifications', () => {
  const batchB: BatchUpdateSnapshot = {
    batchId: 'batch-B',
    status: 'failed',
    createdAt: 10,
    updatedAt: 20,
    finishedAt: 30,
    cancelRequested: false,
    currentTarget: null,
    hubFromVersion: null,
    hubTargetVersion: null,
    items: [],
  };

  const snapWithB = makeSnapshot({ batch: batchB });
  const snapWithoutBatch = makeSnapshot({ batch: null });

  assert.equal(resolveFocusedBatchStatus(snapWithB, null), 'none');
  assert.equal(resolveFocusedBatchStatus(snapWithB, ''), 'none');
  assert.equal(resolveFocusedBatchStatus(null, 'batch-A'), 'none');
  assert.equal(resolveFocusedBatchStatus(snapWithB, 'batch-B'), 'matched');
  assert.equal(resolveFocusedBatchStatus(snapWithB, '  batch-B  '), 'matched');
  assert.equal(resolveFocusedBatchStatus(snapWithB, 'batch-A'), 'stale');
  assert.equal(resolveFocusedBatchStatus(snapWithoutBatch, 'batch-A'), 'stale');

  // Failed / in-flight verification must never match against a stale cached snapshot
  const snapWithCachedA = makeSnapshot({ batch: { ...batchB, batchId: 'batch-A' } });
  assert.equal(resolveFocusedBatchStatus(snapWithCachedA, 'batch-A', 'checking'), 'checking');
  assert.equal(resolveFocusedBatchStatus(snapWithCachedA, 'batch-A', 'unverified'), 'unverified');
  assert.equal(resolveFocusedBatchStatus(null, 'batch-A', 'unverified'), 'unverified');
  assert.equal(resolveFocusedBatchStatus(snapWithCachedA, 'batch-A', 'verified'), 'matched');
  assert.equal(resolveFocusedBatchStatus(snapWithB, 'batch-A', 'verified'), 'stale');
});
