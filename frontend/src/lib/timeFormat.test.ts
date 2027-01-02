import assert from 'node:assert/strict';
import test from 'node:test';
import { formatAutoUpdateTimestamp } from './autoUpdateState';
import { formatDurationHms } from '../../../adapters/nvr/frontend/lib/nvrState';
import { formatInstalledTime } from './pluginCardState';
import { formatCloudSyncBytes, formatCloudSyncHistoryTimestamp } from '../workbenches/cloudsync/presentationModel';
import { formatClockDuration, formatUnixTimestamp } from './timeFormat';
import {
  formatCompactTimestamp as formatMiCloudCompactTimestamp,
  formatTimestamp as formatMiCloudTimestamp,
} from '../../../adapters/micloudbackup/frontend/types';
import { formatMediaClock } from '../../../adapters/nvr/frontend/components/NvrPlayerControls';

test('formatUnixTimestamp preserves date boundaries, negative/pre-epoch option, out-of-range NaN behavior, and type guards', () => {
  assert.equal(formatUnixTimestamp(null, { invalidFallback: '未记录' }), '未记录');
  assert.equal(formatUnixTimestamp(undefined, { invalidFallback: '从未' }), '从未');
  assert.equal(formatUnixTimestamp(0, { invalidFallback: '暂无记录' }), '暂无记录');
  assert.equal(formatUnixTimestamp(-0, { allowNegative: true, invalidFallback: '从未' }), '从未');
  assert.equal(formatUnixTimestamp(-86400, { invalidFallback: '—' }), '—');
  assert.equal(formatUnixTimestamp(Number.NaN, { invalidFallback: '—' }), '—');
  assert.equal(formatUnixTimestamp(Number.POSITIVE_INFINITY, { invalidFallback: '—' }), '—');
  assert.equal(formatUnixTimestamp(Number.NEGATIVE_INFINITY, { invalidFallback: '—' }), '—');
  assert.equal(
    formatUnixTimestamp('1700000000' as unknown as number, { invalidFallback: '从未', allowNegative: true }),
    '从未',
  );

  // Finite negative (pre-epoch) timestamp when allowNegative is enabled
  const preEpochSec = -86400;
  const expectedPreEpochZh = new Date(preEpochSec * 1000).toLocaleString('zh-CN', { hour12: false });
  assert.equal(
    formatUnixTimestamp(preEpochSec, { allowNegative: true, invalidFallback: '从未', nanFallback: '—' }),
    expectedPreEpochZh,
  );

  // Out-of-range finite timestamps: opt-in nanFallback vs native Date formatting
  assert.equal(
    formatUnixTimestamp(1e13, { invalidFallback: '从未', nanFallback: '—' }),
    '—',
  );
  assert.equal(
    formatUnixTimestamp(-1e13, { allowNegative: true, invalidFallback: '从未', nanFallback: '—' }),
    '—',
  );
  assert.equal(
    formatUnixTimestamp(1e13, { invalidFallback: '未记录' }),
    new Date(1e13 * 1000).toLocaleString('zh-CN', { hour12: false }),
  );
  assert.equal(
    formatUnixTimestamp(1e13, { style: 'ymdhm', invalidFallback: '暂无记录' }),
    'NaN-NaN-NaN NaN:NaN',
  );

  // Max valid JS Date boundary (±8.64e12 sec)
  const maxValidSec = 8.64e12;
  assert.equal(
    formatUnixTimestamp(maxValidSec, { invalidFallback: '—', nanFallback: '—' }),
    new Date(maxValidSec * 1000).toLocaleString('zh-CN', { hour12: false }),
  );

  // Formatting styles and year boundary for compact style
  const epochSec = Math.floor(new Date(2026, 3, 5, 8, 9, 0).getTime() / 1000);
  assert.equal(formatUnixTimestamp(epochSec, { style: 'ymdhm' }), '2026-04-05 08:09');

  const sameYearNow = new Date(2026, 6, 1).getTime();
  const nextYearNow = new Date(2027, 0, 1).getTime();
  assert.equal(
    formatUnixTimestamp(epochSec, { style: 'compact', nowMs: sameYearNow }),
    '04-05 08:09',
  );
  assert.equal(
    formatUnixTimestamp(epochSec, { style: 'compact', nowMs: nextYearNow }),
    '2026-04-05 08:09',
  );

  const expectedZh = new Date(epochSec * 1000).toLocaleString('zh-CN', { hour12: false });
  assert.equal(formatUnixTimestamp(epochSec), expectedZh);
});

test('migrated timestamp callers preserve their exact legacy output contracts and boundaries', () => {
  const preEpochSec = -86400;
  const expectedPreEpochZh = new Date(preEpochSec * 1000).toLocaleString('zh-CN', { hour12: false });
  const preEpochDate = new Date(preEpochSec * 1000);
  const pad2 = (n: number) => String(n).padStart(2, '0');
  const expectedPreEpochCompact = `${preEpochDate.getFullYear()}-${pad2(preEpochDate.getMonth() + 1)}-${pad2(preEpochDate.getDate())} ${pad2(preEpochDate.getHours())}:${pad2(preEpochDate.getMinutes())}`;
  const now2026 = new Date(2026, 5, 1).getTime();

  // MiCloud: finite negative/pre-epoch timestamps format dates; 0/null/undefined/non-finite/non-number -> '从未'; out-of-range -> '—'
  assert.equal(formatMiCloudTimestamp(preEpochSec), expectedPreEpochZh);
  assert.equal(formatMiCloudCompactTimestamp(preEpochSec, now2026), expectedPreEpochCompact);
  assert.equal(formatMiCloudTimestamp(0), '从未');
  assert.equal(formatMiCloudTimestamp(null), '从未');
  assert.equal(formatMiCloudTimestamp(undefined), '从未');
  assert.equal(formatMiCloudTimestamp(Number.NaN), '从未');
  assert.equal(formatMiCloudTimestamp('1700000000' as unknown as number), '从未');
  assert.equal(formatMiCloudTimestamp(1e13), '—');
  assert.equal(formatMiCloudTimestamp(-1e13), '—');
  assert.equal(formatMiCloudCompactTimestamp(0, now2026), '从未');
  assert.equal(formatMiCloudCompactTimestamp(1e13, now2026), '—');
  assert.equal(formatMiCloudCompactTimestamp(-1e13, now2026), '—');

  // CloudSync: <= 0 or non-number -> '—'; out-of-range -> '—'
  assert.equal(formatCloudSyncHistoryTimestamp(preEpochSec), '—');
  assert.equal(formatCloudSyncHistoryTimestamp(0), '—');
  assert.equal(formatCloudSyncHistoryTimestamp(1e13), '—');
  assert.equal(formatCloudSyncHistoryTimestamp('1700000000' as unknown as number), '—');

  // PluginCard: <= 0 or non-number -> '未记录'; extreme finite out-of-range preserves native Date output
  assert.equal(formatInstalledTime(preEpochSec), '未记录');
  assert.equal(formatInstalledTime(0), '未记录');
  assert.equal(formatInstalledTime(null), '未记录');
  assert.equal(formatInstalledTime('1700000000' as unknown as number), '未记录');
  assert.equal(
    formatInstalledTime(1e13),
    new Date(1e13 * 1000).toLocaleString('zh-CN', { hour12: false }),
  );

  // AutoUpdate: <= 0 or non-number -> '暂无记录'; extreme finite out-of-range preserves legacy NaN parts
  assert.equal(formatAutoUpdateTimestamp(preEpochSec), '暂无记录');
  assert.equal(formatAutoUpdateTimestamp(0), '暂无记录');
  assert.equal(formatAutoUpdateTimestamp(null), '暂无记录');
  assert.equal(formatAutoUpdateTimestamp('1700000000' as unknown as number), '暂无记录');
  assert.equal(formatAutoUpdateTimestamp(1e13), 'NaN-NaN-NaN NaN:NaN');
});

test('formatClockDuration and NVR clock callers reject non-number inputs without coercion', () => {
  const validCases: Array<[number, string]> = [
    [0, '00:00'],
    [0.9, '00:00'],
    [59.9, '00:59'],
    [60, '01:00'],
    [65, '01:05'],
    [3599, '59:59'],
    [3600, '01:00:00'],
    [3661, '01:01:01'],
    [360000, '100:00:00'],
  ];
  for (const [input, expected] of validCases) {
    assert.equal(formatClockDuration(input), expected);
    assert.equal(formatDurationHms(input), expected);
    assert.equal(formatMediaClock(input), expected);
  }

  const invalidOrNonNumberInputs: unknown[] = [
    -10,
    -0.5,
    Number.NaN,
    Number.POSITIVE_INFINITY,
    Number.NEGATIVE_INFINITY,
    null,
    undefined,
    '90',
    '3661',
    true,
    false,
    [65],
    {},
  ];
  for (const input of invalidOrNonNumberInputs) {
    assert.equal(formatClockDuration(input as number), '00:00');
    assert.equal(formatDurationHms(input as number), '00:00');
    assert.equal(formatMediaClock(input as number), '00:00');
  }
});

test('formatCloudSyncBytes preserves legacy unit boundaries and invalid fallbacks', () => {
  assert.equal(formatCloudSyncBytes(0), '0 B');
  assert.equal(formatCloudSyncBytes(-1), '0 B');
  assert.equal(formatCloudSyncBytes(Number.NaN), '0 B');
  assert.equal(formatCloudSyncBytes('1024' as unknown as number), '0 B');
  assert.equal(formatCloudSyncBytes(512), '512 B');
  assert.equal(formatCloudSyncBytes(1023.6), '1024 B');
  assert.equal(formatCloudSyncBytes(1024), '1.0 KB');
  assert.equal(formatCloudSyncBytes(1024 * 1024), '1.0 MB');
  assert.equal(formatCloudSyncBytes(1024 * 1024 * 1024), '1.00 GB');
  assert.equal(formatCloudSyncBytes(2.5 * 1024 * 1024 * 1024 * 1024), '2560.00 GB');
});
