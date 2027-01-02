import assert from 'node:assert/strict';
import test from 'node:test';
import {
  formatClockDuration,
  formatUnixTimestamp,
  formatZhDuration,
} from './timeFormat';

test('formatUnixTimestamp handles invalid inputs and formatting styles', () => {
  assert.equal(formatUnixTimestamp(null, { invalidFallback: '未记录' }), '未记录');
  assert.equal(formatUnixTimestamp(0, { invalidFallback: '暂无记录' }), '暂无记录');
  assert.equal(formatUnixTimestamp(Number.NaN, { invalidFallback: '—' }), '—');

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
});

test('formatClockDuration formats HMS and Chinese MM:SS styles', () => {
  assert.equal(formatClockDuration(0), '00:00');
  assert.equal(formatClockDuration(65), '01:05');
  assert.equal(formatClockDuration(3661), '01:01:01');
  assert.equal(formatClockDuration(-10), '00:00');
  assert.equal(formatClockDuration(Number.NaN), '00:00');

  assert.equal(formatClockDuration(null, { style: 'mmss-zh' }), '00 分 00 秒');
  assert.equal(formatClockDuration(125, { style: 'mmss-zh' }), '02 分 05 秒');
});

test('formatZhDuration formats uptime, compact uptime, and remaining styles', () => {
  assert.equal(formatZhDuration(null, 'uptime'), '不可用');
  assert.equal(formatZhDuration(300, 'uptime'), '5 分钟');
  assert.equal(formatZhDuration(3900, 'uptime'), '1 小时 5 分');
  assert.equal(formatZhDuration(90060, 'uptime'), '1 天 1 小时 1 分');

  assert.equal(formatZhDuration(-1, 'uptime-compact'), null);
  assert.equal(formatZhDuration(20, 'uptime-compact'), '1 分钟');
  assert.equal(formatZhDuration(7200, 'uptime-compact'), '2 小时');
  assert.equal(formatZhDuration(7500, 'uptime-compact'), '2 小时 5 分钟');
  assert.equal(formatZhDuration(86400 * 2, 'uptime-compact'), '2 天');
  assert.equal(formatZhDuration(86400 * 2 + 3600 * 3, 'uptime-compact'), '2 天 3 小时');

  assert.equal(formatZhDuration(undefined, 'remaining'), '估算中');
  assert.equal(formatZhDuration(45, 'remaining'), '约 45 秒');
  assert.equal(formatZhDuration(125, 'remaining'), '约 3 分钟');
  assert.equal(formatZhDuration(3665, 'remaining'), '约 1 小时 2 分钟');
});
