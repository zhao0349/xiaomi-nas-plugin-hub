import assert from 'node:assert/strict';
import test from 'node:test';
import {
  SHEET_MAX_BLUR_PX,
  SHEET_SETTLE_BEZIER,
  buildNonLinearBackdropKeyframes,
  computeSheetBackdropVisual,
  computeSheetDragOffset,
  computeSheetFlightDurationMs,
  shouldDismissSheetDrag,
} from './bottomSheetDrag';

test('computeSheetDragOffset tracks 1:1 downward and rubber-bands upward', () => {
  assert.equal(computeSheetDragOffset(0), 0);
  assert.equal(computeSheetDragOffset(42), 42);
  assert.equal(computeSheetDragOffset(240), 240);

  const upSmall = computeSheetDragOffset(-40);
  const upLarge = computeSheetDragOffset(-400);
  assert.ok(upSmall < 0 && upSmall > -10, `expected subtle upward pull, got ${upSmall}`);
  assert.ok(upLarge < upSmall && upLarge > -28, `expected asymptotic clamp above -28, got ${upLarge}`);
});

test('computeSheetBackdropVisual decays blur non-linearly (gentle near top, fast near bottom)', () => {
  const v0 = computeSheetBackdropVisual(0, 0.48);
  const v20 = computeSheetBackdropVisual(0.2, 0.48);
  const v25 = computeSheetBackdropVisual(0.25, 0.48);
  const v50 = computeSheetBackdropVisual(0.5, 0.48);
  const v75 = computeSheetBackdropVisual(0.75, 0.48);
  const v100 = computeSheetBackdropVisual(1, 0.48);

  assert.equal(v0.blurPx, SHEET_MAX_BLUR_PX);
  assert.equal(v0.alpha, 0.48);
  assert.equal(v100.blurPx, 0);
  assert.equal(v100.alpha, 0);

  // Near top (0..25%): blur weakens by < 2% of total
  const earlyDropFraction = (v0.blurPx - v25.blurPx) / SHEET_MAX_BLUR_PX;
  // Near bottom (75..100%): blur weakens by > 55% of total
  const lateDropFraction = (v75.blurPx - v100.blurPx) / SHEET_MAX_BLUR_PX;

  assert.ok(v20.blurPx >= 9.9, `expected minimal weakening at 20%, got ${v20.blurPx}`);
  assert.ok(v50.blurPx >= 8.7 && v50.blurPx <= 8.8, `expected cubic retention at 50%, got ${v50.blurPx}`);
  assert.ok(earlyDropFraction < 0.02, `expected early drop < 2%, got ${earlyDropFraction}`);
  assert.ok(lateDropFraction > 0.55, `expected late drop > 55%, got ${lateDropFraction}`);
  assert.ok(!('opacity' in v50), 'backdrop visual must never fade backdrop opacity');
});

test('buildNonLinearBackdropKeyframes matches endpoints and decreases monotonically on dismiss', () => {
  const frames = buildNonLinearBackdropKeyframes({
    fromY: 120,
    toY: 400,
    sheetHeight: 400,
    baseAlpha: 0.48,
    bezier: SHEET_SETTLE_BEZIER,
    steps: 12,
  });

  assert.equal(frames.length, 13);
  const expectedStart = computeSheetBackdropVisual(120 / 400, 0.48);
  const expectedEnd = computeSheetBackdropVisual(1, 0.48);
  assert.equal(frames[0].backdropFilter, expectedStart.backdropFilter);
  assert.equal(frames[0].backgroundColor, expectedStart.backgroundColor);
  assert.equal(frames[12].backdropFilter, expectedEnd.backdropFilter);
  assert.equal(frames[12].backgroundColor, expectedEnd.backgroundColor);

  const blurs = frames.map((frame) => {
    const match = String(frame.backdropFilter).match(/blur\(([\d.]+)px\)/);
    assert.ok(match, `missing blur in ${String(frame.backdropFilter)}`);
    return Number(match[1]);
  });
  for (let i = 1; i < blurs.length; i += 1) {
    assert.ok(blurs[i] <= blurs[i - 1] + 1e-6, `expected monotonic decrease at ${i}: ${blurs[i - 1]} -> ${blurs[i]}`);
  }
});

test('shouldDismissSheetDrag honors flick, distance threshold, upward reversal, and cancel', () => {
  assert.equal(
    shouldDismissSheetDrag({ offsetY: 36, sheetHeight: 400, velocityPxPerMs: 0.85, cancelled: false }),
    true,
  );
  assert.equal(
    shouldDismissSheetDrag({ offsetY: 130, sheetHeight: 400, velocityPxPerMs: 0, cancelled: false }),
    true,
  );
  assert.equal(
    shouldDismissSheetDrag({ offsetY: 130, sheetHeight: 400, velocityPxPerMs: -0.5, cancelled: false }),
    false,
  );
  assert.equal(
    shouldDismissSheetDrag({ offsetY: 50, sheetHeight: 400, velocityPxPerMs: 0.2, cancelled: false }),
    false,
  );
  assert.equal(
    shouldDismissSheetDrag({ offsetY: 200, sheetHeight: 400, velocityPxPerMs: 1.2, cancelled: true }),
    false,
  );
});

test('computeSheetFlightDurationMs bounds durations and speeds up for shorter/faster flights', () => {
  const shortDismiss = computeSheetFlightDurationMs({
    remainingPx: 60,
    sheetHeight: 400,
    velocityPxPerMs: 1.1,
    mode: 'dismiss',
  });
  const fullDismiss = computeSheetFlightDurationMs({
    remainingPx: 400,
    sheetHeight: 400,
    velocityPxPerMs: 0.1,
    mode: 'dismiss',
  });
  assert.ok(shortDismiss >= 140 && shortDismiss <= 260);
  assert.ok(fullDismiss >= 140 && fullDismiss <= 260);
  assert.ok(shortDismiss < fullDismiss);

  const shortSnap = computeSheetFlightDurationMs({
    remainingPx: 20,
    sheetHeight: 400,
    velocityPxPerMs: 0,
    mode: 'snap-back',
  });
  const fullSnap = computeSheetFlightDurationMs({
    remainingPx: 400,
    sheetHeight: 400,
    velocityPxPerMs: 0,
    mode: 'snap-back',
  });
  assert.ok(shortSnap >= 170 && shortSnap <= 280);
  assert.ok(fullSnap >= 170 && fullSnap <= 280);
  assert.ok(shortSnap < fullSnap);
});
