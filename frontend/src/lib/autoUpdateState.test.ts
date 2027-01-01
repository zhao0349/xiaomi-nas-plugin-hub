import assert from 'node:assert/strict';
import test from 'node:test';
import {
  autoUpdateHistoryStatusMeta,
  extractAutoUpdateStatusPayload,
  formatAutoUpdateTimestamp,
  formatVersionTransition,
  type AutoUpdateStatusPayload,
} from './autoUpdateState.ts';

function sampleStatus(overrides: Partial<AutoUpdateStatusPayload> = {}): AutoUpdateStatusPayload {
  return {
    config: {
      autoUpdateHub: false,
      autoUpdatePlugins: false,
      includeThirdPartySources: false,
    },
    idleProfile: {
      learning: true,
      sampleHours: 6,
      requiredSampleHours: 48,
      windowHours: [2, 3, 4],
      windowLabel: '02:00 - 05:00',
      currentlyIdle: false,
      idleReason: '等待偏好空闲时段（02:00 - 05:00）',
    },
    lastCheckAt: null,
    nextCheckAt: null,
    summary: {
      text: '自动更新未开启',
      lastOutcome: null,
    },
    pausedTargets: [],
    history: [],
    ...overrides,
  };
}

test('formatAutoUpdateTimestamp and version transitions format cleanly', () => {
  assert.equal(formatAutoUpdateTimestamp(null), '暂无记录');
  assert.equal(formatAutoUpdateTimestamp(0), '暂无记录');
  assert.match(formatAutoUpdateTimestamp(1760000000), /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/);
  assert.equal(formatVersionTransition('1.3.4', '1.3.5'), '1.3.4 → 1.3.5');
  assert.equal(formatVersionTransition('1.3.4', '1.3.4'), '1.3.4');
});

test('autoUpdateHistoryStatusMeta maps known and unknown statuses cleanly', () => {
  assert.equal(autoUpdateHistoryStatusMeta('deferred').label, '已推迟');
  assert.deepEqual(autoUpdateHistoryStatusMeta('unknown_future_status'), {
    label: '已记录',
    tone: 'neutral',
  });
});

test('extractAutoUpdateStatusPayload strips response envelope fields and rejects invalid payloads', () => {
  const base = sampleStatus({
    config: { autoUpdateHub: true, autoUpdatePlugins: false, includeThirdPartySources: true },
    lastCheckAt: 1760000100,
    nextCheckAt: 1760003700,
  });
  const extracted = extractAutoUpdateStatusPayload({
    ok: true,
    extraEnvelopeField: 'ignored',
    ...base,
    idleProfile: { ...base.idleProfile, extraIdleField: 'ignored' },
    summary: { ...base.summary, extraSummaryField: 'ignored' },
  });
  assert.ok(extracted);
  assert.equal('ok' in extracted, false);
  assert.equal('extraEnvelopeField' in extracted, false);
  assert.equal('extraIdleField' in extracted.idleProfile, false);
  assert.equal('extraSummaryField' in extracted.summary, false);
  assert.deepEqual(extracted.config, base.config);
  assert.deepEqual(extracted.idleProfile, base.idleProfile);
  assert.equal(extracted.lastCheckAt, 1760000100);
  assert.equal(extracted.nextCheckAt, 1760003700);
  assert.deepEqual(extracted.summary, base.summary);
  assert.deepEqual(extracted.pausedTargets, base.pausedTargets);
  assert.deepEqual(extracted.history, base.history);

  const normalizedTimestamps = extractAutoUpdateStatusPayload({
    ...base,
    lastCheckAt: Number.NaN,
    nextCheckAt: 'invalid',
  });
  assert.ok(normalizedTimestamps);
  assert.equal(normalizedTimestamps.lastCheckAt, null);
  assert.equal(normalizedTimestamps.nextCheckAt, null);

  assert.equal(extractAutoUpdateStatusPayload(null), null);
  assert.equal(extractAutoUpdateStatusPayload([]), null);
  assert.equal(extractAutoUpdateStatusPayload({ ok: true }), null);
  assert.equal(
    extractAutoUpdateStatusPayload({
      ...base,
      config: { autoUpdateHub: 'yes', autoUpdatePlugins: false, includeThirdPartySources: false },
    }),
    null,
  );
  assert.equal(
    extractAutoUpdateStatusPayload({
      ...base,
      idleProfile: { ...base.idleProfile, windowLabel: undefined },
    }),
    null,
  );
  assert.equal(
    extractAutoUpdateStatusPayload({
      ...base,
      idleProfile: { ...base.idleProfile, learning: 'true' },
    }),
    null,
  );
  assert.equal(
    extractAutoUpdateStatusPayload({
      ...base,
      idleProfile: { ...base.idleProfile, sampleHours: Number.NaN },
    }),
    null,
  );
  assert.equal(
    extractAutoUpdateStatusPayload({
      ...base,
      summary: { lastOutcome: null },
    }),
    null,
  );
  assert.equal(
    extractAutoUpdateStatusPayload({
      ...base,
      summary: { text: 123, lastOutcome: null },
    }),
    null,
  );
  assert.equal(
    extractAutoUpdateStatusPayload({
      ...base,
      summary: { text: 'ok', lastOutcome: 'bad' },
    }),
    null,
  );

  const sanitizedCollections = extractAutoUpdateStatusPayload({
    ...base,
    summary: { text: 'ok', lastOutcome: {} },
    pausedTargets: [
      null,
      'invalid',
      { version: '1.0.0' },
      { targetKey: 'plugin:nvr', version: '0.2.0', reason: '连续失败', pausedAt: 1760000200, extra: 1 },
    ],
    history: [
      null,
      123,
      { targetName: '缺少状态' },
      {
        timestamp: 1760000300,
        targetType: 'plugin',
        targetId: 'songloft',
        targetName: '小爱点歌台',
        fromVersion: '0.1.0',
        toVersion: '0.1.1',
        status: 'future_state',
        reason: '测试未知枚举',
        extra: true,
      },
    ],
  });
  assert.ok(sanitizedCollections);
  assert.equal(sanitizedCollections.summary.lastOutcome, null);
  assert.deepEqual(sanitizedCollections.pausedTargets, [
    {
      targetKey: 'plugin:nvr',
      targetName: 'plugin:nvr',
      version: '0.2.0',
      reason: '连续失败',
      pausedAt: 1760000200,
    },
  ]);
  assert.deepEqual(sanitizedCollections.history, [
    {
      timestamp: 1760000300,
      targetType: 'plugin',
      targetId: 'songloft',
      targetName: '小爱点歌台',
      fromVersion: '0.1.0',
      toVersion: '0.1.1',
      status: 'future_state',
      reason: '测试未知枚举',
    },
  ]);
});
