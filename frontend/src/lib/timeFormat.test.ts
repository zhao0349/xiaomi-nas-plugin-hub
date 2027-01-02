import assert from 'node:assert/strict';
import test from 'node:test';
import { formatClockDuration, formatUnixTimestamp } from './timeFormat';

test('formatUnixTimestamp handles invalid inputs, overflow NaN dates, and formatting styles', () => {
  assert.equal(formatUnixTimestamp(null, { invalidFallback: '未记录' }), '未记录');
  assert.equal(formatUnixTimestamp(undefined, { invalidFallback: '从未' }), '从未');
  assert.equal(formatUnixTimestamp(0, { invalidFallback: '暂无记录' }), '暂无记录');
  assert.equal(formatUnixTimestamp(-5, { invalidFallback: '—' }), '—');
  assert.equal(formatUnixTimestamp(Number.NaN, { invalidFallback: '—' }), '—');
  assert.equal(
    formatUnixTimestamp(1e20, { invalidFallback: '从未', nanFallback: '—' }),
    '—',
  );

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

test('formatClockDuration formats MM:SS and HH:MM:SS and clamps invalid or negative values', () => {
  assert.equal(formatClockDuration(0), '00:00');
  assert.equal(formatClockDuration(59.9), '00:59');
  assert.equal(formatClockDuration(65), '01:05');
  assert.equal(formatClockDuration(3661), '01:01:01');
  assert.equal(formatClockDuration(-10), '00:00');
  assert.equal(formatClockDuration(Number.NaN), '00:00');
  assert.equal(formatClockDuration(null), '00:00');
  assert.equal(formatClockDuration(undefined), '00:00');
});
