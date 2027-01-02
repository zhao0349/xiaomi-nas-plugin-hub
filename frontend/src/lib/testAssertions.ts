import assert from 'node:assert/strict';

export function assertNoDemoComparisonCopy(html: string, label: string): void {
  for (const term of ['真实设备模式', '演示', '伪造', '演练']) {
    assert.ok(!html.includes(term), `${label} live HTML leaked demo-comparison term: ${term}`);
  }
}
