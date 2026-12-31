import assert from 'node:assert/strict';
import test from 'node:test';
import {
  computeLocateTaskFilterUpdates,
  resolveRunRowActionState,
} from './runRecovery.ts';

test('resolveRunRowActionState routes verify, failed_items, relogin, unlock_e2ee, and deleted task states', () => {
  const taskWithFailures = { failedCount: 1 };
  const taskWithoutFailures = { failedCount: 0 };
  const account = { accountId: 'mi_demo_main' };

  assert.deepEqual(
    resolveRunRowActionState({ status: 'partial', triggerType: 'schedule' }, taskWithFailures, account),
    { taskExists: true, primaryAction: 'failed_items' },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'failed', triggerType: 'manual' }, taskWithFailures, account),
    { taskExists: true, primaryAction: 'failed_items' },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'partial', triggerType: 'schedule' }, taskWithoutFailures, account),
    { taskExists: true, primaryAction: null },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'partial', triggerType: 'verify' }, taskWithoutFailures, account),
    { taskExists: true, primaryAction: 'verify' },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'failed', triggerType: 'verify' }, taskWithFailures, account),
    { taskExists: true, primaryAction: 'verify' },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'succeeded', triggerType: 'verify' }, taskWithFailures, account),
    { taskExists: true, primaryAction: null },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'auth_expired', triggerType: 'schedule' }, taskWithFailures, account),
    { taskExists: true, primaryAction: 'relogin' },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'auth_expired', triggerType: 'schedule' }, taskWithFailures, undefined),
    { taskExists: true, primaryAction: null },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'e2ee_required', triggerType: 'manual' }, taskWithoutFailures, account),
    { taskExists: true, primaryAction: 'unlock_e2ee' },
  );
  assert.deepEqual(
    resolveRunRowActionState({ status: 'partial', triggerType: 'schedule' }, undefined, account),
    { taskExists: false, primaryAction: null },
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
