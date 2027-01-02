import { mergeOperationDetails, mergeOverviewOperations } from '../../../adapters/dockerctl/frontend/dockerOperationState.ts';
import assert from 'node:assert/strict';
import test from 'node:test';
import {
  extractActiveOperationFromPayload,
  findConflictingOperation,
  isOperationActive,
  mergeOperationSnapshot,
  normalizeOperationList,
  normalizeOperationSnapshot,
  OPERATION_POLL_INTERVAL_MS,
} from './operationState.ts';

test('a compact overview retains session operations until the active poll reconciles them', () => {
  const oldFailure = normalizeOperationSnapshot({ operationId: 'old', operationStatus: 'failed' })!;
  const pending = normalizeOperationSnapshot({ operationId: 'pending', operationStatus: 'running' })!;
  const other = normalizeOperationSnapshot({ operationId: 'other', operationStatus: 'succeeded' })!;
  const session = new Set(['old', 'pending']);
  assert.deepEqual(mergeOverviewOperations([], [pending, oldFailure, other], session), [pending, oldFailure]);

  const polled = { ...pending, operationStatus: 'succeeded' as const };
  assert.deepEqual(mergeOverviewOperations([], [polled, oldFailure, other], session), [polled, oldFailure]);
  assert.deepEqual(mergeOverviewOperations([polled], [pending, oldFailure], session), [polled, oldFailure]);
  assert.deepEqual(mergeOverviewOperations([pending], [polled, oldFailure], session), [polled, oldFailure]);
});

test('a Docker detail poll updates only its tracked records and preserves known final states', () => {
  const op = (id: string) => normalizeOperationSnapshot({ operationId: id, operationStatus: 'running' })!;
  const active = op('tracked');
  const newlySubmitted = op('submitted-during-poll');
  const done = { ...active, operationStatus: 'succeeded' as const };
  const updates = new Map<string, typeof active | null>([[active.operationId, done], ['expired', null]]);
  const merged = mergeOperationDetails([newlySubmitted, active, op('expired')], updates);
  assert.deepEqual(merged, [newlySubmitted, done]);
  assert.deepEqual(mergeOperationDetails(merged, new Map([[active.operationId, active]])), merged);
});

test('normalizeOperationSnapshot enforces honest progressMode and preserves stages', () => {
  assert.equal(OPERATION_POLL_INTERVAL_MS, 1200);

  const det = normalizeOperationSnapshot({
    operationId: 'dk-op-1',
    kind: 'pull_image',
    target: 'alpine:3.20',
    resourceKey: 'docker:pull',
    title: '拉取镜像 alpine:3.20',
    operationStatus: 'running',
    stage: '下载镜像层',
    progressMode: 'determinate',
    percent: 42.68,
    detail: '已完成 2/5 层 · 43%',
    startedAtMs: 1000,
    updatedAtMs: 2000,
  });
  assert.ok(det);
  assert.equal(det.percent, 42.7);
  assert.equal(isOperationActive(det), true);

  // Indeterminate operations must never report fabricated numeric percentages
  const indet = normalizeOperationSnapshot({
    operationId: 'hub-op-2',
    kind: 'plugin_install',
    target: 'dockerctl',
    operationStatus: 'running',
    stage: '部署受管服务并配置路由',
    progressMode: 'indeterminate',
    percent: 88,
  });
  assert.ok(indet);
  assert.equal(indet.progressMode, 'indeterminate');
  assert.equal(indet.percent, null);

  const interrupted = normalizeOperationSnapshot({
    operationId: 'dl-op-3',
    kind: 'engine_deploy',
    operationStatus: 'interrupted',
    stage: '服务重启中断',
    error: '服务重启导致操作中断',
  });
  assert.ok(interrupted);
  assert.equal(isOperationActive(interrupted), false);
  assert.equal(interrupted.operationStatus, 'interrupted');
});

test('extractActiveOperationFromPayload and findConflictingOperation support selective UI locking', () => {
  const errPayload = {
    ok: false,
    errorCode: 'PULL_IN_PROGRESS',
    activeOperation: {
      operationId: 'dk-op-9',
      kind: 'pull_image',
      resourceKey: 'docker:pull',
      operationStatus: 'running',
      progressMode: 'determinate',
      percent: 61,
    },
  };
  const active = extractActiveOperationFromPayload(errPayload);
  assert.equal(active?.operationId, 'dk-op-9');
  assert.equal(active?.percent, 61);

  const list = normalizeOperationList([active]);
  assert.equal(
    findConflictingOperation(list, { kinds: ['pull_image'] })?.operationId,
    'dk-op-9',
  );
  assert.equal(
    findConflictingOperation(list, { kinds: ['compose_engine_install'] }),
    null,
  );

  const updated = mergeOperationSnapshot(list, {
    ...active!,
    operationStatus: 'succeeded',
    percent: 100,
  });
  assert.equal(updated.length, 1);
  assert.equal(updated[0].operationStatus, 'succeeded');
});
