import assert from 'node:assert/strict';
import test from 'node:test';
import {
  computeLocateTaskFilterUpdates,
  countVerifyAnomalies,
  hasUnmatchedRunTaskIds,
  resolveRunRowActionState,
} from './runRecovery.ts';

const verifySummaryWithAnomaly = {
  taskId: 't1',
  mode: 'quick' as const,
  status: 'succeeded',
  checkedAt: 1700000000,
  totalChecked: 10,
  okCount: 8,
  missingCount: 1,
  mismatchCount: 1,
  suspectedCorruptedCount: 0,
  unreadableCount: 0,
  truncated: false,
};

const verifySummaryClean = {
  ...verifySummaryWithAnomaly,
  okCount: 10,
  missingCount: 0,
  mismatchCount: 0,
  unreadableCount: 0,
};

test('resolveRunRowActionState gates recovery actions on current account/task state and routes repair to verify', () => {
  const taskWithFailures = { failedCount: 1, lastVerifySummary: null };
  const taskWithoutFailures = { failedCount: 0, lastVerifySummary: null };
  const taskWithVerifyAnomaly = { failedCount: 0, lastVerifySummary: verifySummaryWithAnomaly };
  const taskWithBothFailuresAndVerifyAnomaly = {
    failedCount: 2,
    lastVerifySummary: verifySummaryWithAnomaly,
  };
  const taskWithFailuresAndCleanVerify = {
    failedCount: 2,
    lastVerifySummary: verifySummaryClean,
  };

  const healthyAccount = {
    accountId: 'mi_demo_main',
    status: 'ok',
    realtimeStatus: 'connected' as const,
    e2eeStatus: 'open',
    e2eeUnlocked: true,
  };
  const expiredAccount = {
    ...healthyAccount,
    status: 'auth_expired',
  };
  const realtimeExpiredAccount = {
    ...healthyAccount,
    status: 'ok',
    realtimeStatus: 'auth_expired' as const,
  };
  const lockedE2eeAccount = {
    ...healthyAccount,
    e2eeStatus: 'open',
    e2eeUnlocked: false,
  };
  const closedE2eeAccount = {
    ...healthyAccount,
    e2eeStatus: 'close',
    e2eeUnlocked: false,
  };

  // Ordinary sync runs use current failedCount
  assert.deepEqual(
    resolveRunRowActionState({ status: 'partial', triggerType: 'schedule' }, taskWithFailures, healthyAccount),
    { taskExists: true, primaryAction: 'failed_items' },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'failed', triggerType: 'manual' }, taskWithFailures, healthyAccount),
    { taskExists: true, primaryAction: 'failed_items' },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'partial', triggerType: 'schedule' }, taskWithoutFailures, healthyAccount),
    { taskExists: true, primaryAction: null },
  );

  // Verify and repair runs only open verify when current report still has anomalies, never ordinary failed_items
  assert.deepEqual(
    resolveRunRowActionState({ status: 'partial', triggerType: 'verify' }, taskWithVerifyAnomaly, healthyAccount),
    { taskExists: true, primaryAction: 'verify' },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'failed', triggerType: 'verify' }, taskWithFailuresAndCleanVerify, healthyAccount),
    { taskExists: true, primaryAction: null },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'partial', triggerType: 'verify' }, taskWithoutFailures, healthyAccount),
    { taskExists: true, primaryAction: null },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'partial', triggerType: 'repair' }, taskWithBothFailuresAndVerifyAnomaly, healthyAccount),
    { taskExists: true, primaryAction: 'verify' },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'partial', triggerType: 'repair' }, taskWithFailuresAndCleanVerify, healthyAccount),
    { taskExists: true, primaryAction: null },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'failed', triggerType: 'repair' }, taskWithFailures, healthyAccount),
    { taskExists: true, primaryAction: null },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'succeeded', triggerType: 'verify' }, taskWithVerifyAnomaly, healthyAccount),
    { taskExists: true, primaryAction: null },
  );

  // Historical auth_expired only prompts relogin if account still needs relogin
  assert.deepEqual(
    resolveRunRowActionState({ status: 'auth_expired', triggerType: 'schedule' }, taskWithFailures, healthyAccount),
    { taskExists: true, primaryAction: null },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'auth_expired', triggerType: 'schedule' }, taskWithFailures, expiredAccount),
    { taskExists: true, primaryAction: 'relogin' },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'auth_expired', triggerType: 'schedule' }, taskWithFailures, realtimeExpiredAccount),
    { taskExists: true, primaryAction: 'relogin' },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'auth_expired', triggerType: 'schedule' }, taskWithFailures, undefined),
    { taskExists: true, primaryAction: null },
  );

  // Historical e2ee_required only prompts unlock if account E2EE is open and still locked
  assert.deepEqual(
    resolveRunRowActionState({ status: 'e2ee_required', triggerType: 'manual' }, taskWithoutFailures, healthyAccount),
    { taskExists: true, primaryAction: null },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'e2ee_required', triggerType: 'manual' }, taskWithoutFailures, closedE2eeAccount),
    { taskExists: true, primaryAction: null },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'e2ee_required', triggerType: 'manual' }, taskWithoutFailures, lockedE2eeAccount),
    { taskExists: true, primaryAction: 'unlock_e2ee' },
  );

  // Missing task
  assert.deepEqual(
    resolveRunRowActionState({ status: 'partial', triggerType: 'schedule' }, undefined, expiredAccount),
    { taskExists: false, primaryAction: null },
  );
});

test('resolveRunRowActionState clears stale actions when a known task transitions failedCount/anomalies from 1 to 0', () => {
  const healthyAccount = {
    accountId: 'mi_demo_main',
    status: 'ok',
    realtimeStatus: 'connected' as const,
    e2eeStatus: 'open',
    e2eeUnlocked: true,
  };
  const beforeRefreshTask = {
    failedCount: 1,
    lastVerifySummary: {
      ...verifySummaryClean,
      okCount: 9,
      missingCount: 1,
    },
  };
  const afterRefreshTask = {
    failedCount: 0,
    lastVerifySummary: verifySummaryClean,
  };

  // Before refresh: known task still has failedCount=1 and 1 verify anomaly
  assert.deepEqual(
    resolveRunRowActionState({ status: 'partial', triggerType: 'schedule' }, beforeRefreshTask, healthyAccount),
    { taskExists: true, primaryAction: 'failed_items' },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'partial', triggerType: 'verify' }, beforeRefreshTask, healthyAccount),
    { taskExists: true, primaryAction: 'verify' },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'partial', triggerType: 'repair' }, beforeRefreshTask, healthyAccount),
    { taskExists: true, primaryAction: 'verify' },
  );

  // After refresh: same known task now has failedCount=0 and 0 verify anomalies
  assert.deepEqual(
    resolveRunRowActionState({ status: 'partial', triggerType: 'schedule' }, afterRefreshTask, healthyAccount),
    { taskExists: true, primaryAction: null },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'partial', triggerType: 'verify' }, afterRefreshTask, healthyAccount),
    { taskExists: true, primaryAction: null },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'partial', triggerType: 'repair' }, afterRefreshTask, healthyAccount),
    { taskExists: true, primaryAction: null },
  );
});

test('countVerifyAnomalies and hasUnmatchedRunTaskIds handle edge cases', () => {
  assert.equal(countVerifyAnomalies(null), 0);
  assert.equal(countVerifyAnomalies(verifySummaryClean), 0);
  assert.equal(countVerifyAnomalies(verifySummaryWithAnomaly), 2);

  assert.equal(
    hasUnmatchedRunTaskIds([{ taskId: 't1' }, { taskId: '' }], [{ id: 't1' }]),
    false,
  );
  assert.equal(
    hasUnmatchedRunTaskIds([{ taskId: 't1' }, { taskId: 't_new' }], [{ id: 't1' }]),
    true,
  );
});

test('computeLocateTaskFilterUpdates clears only filters that hide the target task', () => {
  const galleryTask = { accountId: 'mi_demo_main', taskType: 'gallery' as const };

  assert.deepEqual(
    computeLocateTaskFilterUpdates(galleryTask, {
      effectiveAccountId: 'all',
      accountCount: 2,
      taskTypeFilter: 'recorder',
    }),
    { clearAccountFilter: false, clearTaskTypeFilter: true },
  );

  assert.deepEqual(
    computeLocateTaskFilterUpdates(galleryTask, {
      effectiveAccountId: 'mi_demo_family',
      accountCount: 2,
      taskTypeFilter: 'gallery',
    }),
    { clearAccountFilter: true, clearTaskTypeFilter: false },
  );

  assert.deepEqual(
    computeLocateTaskFilterUpdates(galleryTask, {
      effectiveAccountId: 'mi_demo_family',
      accountCount: 2,
      taskTypeFilter: 'recorder',
    }),
    { clearAccountFilter: true, clearTaskTypeFilter: true },
  );

  assert.deepEqual(
    computeLocateTaskFilterUpdates(galleryTask, {
      effectiveAccountId: 'mi_demo_main',
      accountCount: 2,
      taskTypeFilter: 'gallery',
    }),
    { clearAccountFilter: false, clearTaskTypeFilter: false },
  );

  assert.deepEqual(
    computeLocateTaskFilterUpdates(galleryTask, {
      effectiveAccountId: 'mi_demo_family',
      accountCount: 1,
      taskTypeFilter: 'all',
    }),
    { clearAccountFilter: false, clearTaskTypeFilter: false },
  );
});
