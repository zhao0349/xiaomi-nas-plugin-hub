import assert from 'node:assert/strict';
import test from 'node:test';
import {
  SWITCH_THUMB_TRAVEL_PX,
  resolveSwitchDragCommit,
  resolveSwitchDragPosition,
} from './HyperGlassSwitch';

test('resolveSwitchDragPosition clamps travel bounds from unchecked and checked origins', () => {
  assert.equal(resolveSwitchDragPosition(false, -15), 0);
  assert.equal(resolveSwitchDragPosition(false, 8), 8);
  assert.equal(resolveSwitchDragPosition(false, 42), SWITCH_THUMB_TRAVEL_PX);

  assert.equal(resolveSwitchDragPosition(true, 10), SWITCH_THUMB_TRAVEL_PX);
  assert.equal(resolveSwitchDragPosition(true, -7), SWITCH_THUMB_TRAVEL_PX - 7);
  assert.equal(resolveSwitchDragPosition(true, -50), 0);
  assert.equal(resolveSwitchDragPosition(true, Number.NaN), SWITCH_THUMB_TRAVEL_PX);
});

test('resolveSwitchDragCommit snaps at the midpoint threshold', () => {
  const mid = SWITCH_THUMB_TRAVEL_PX / 2;
  assert.equal(resolveSwitchDragCommit(0), false);
  assert.equal(resolveSwitchDragCommit(mid - 0.1), false);
  assert.equal(resolveSwitchDragCommit(mid), true);
  assert.equal(resolveSwitchDragCommit(SWITCH_THUMB_TRAVEL_PX), true);
  assert.equal(resolveSwitchDragCommit(Number.NaN), false);
});
