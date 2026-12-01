import test from 'node:test';
import assert from 'node:assert/strict';
import {
  SLIDER_POSITION_SPRING,
  SLIDER_WIDTH_SPRING,
  clampSlidingThumbBounds,
  computeVelocityStretch,
  isSpringSettled,
  stepSpring1D,
  type SpringState,
} from './springPhysics';

test('SLIDER_POSITION_SPRING exhibits controlled ~5% underdamped overshoot and settles quickly', () => {
  let state: SpringState = { position: 0, velocity: 0 };
  const target = 100;
  const dt = 1 / 120;
  let peak = 0;
  let settledTime = -1;

  for (let step = 1; step <= 180; step += 1) {
    state = stepSpring1D(state, target, dt, SLIDER_POSITION_SPRING);
    if (state.position > peak) {
      peak = state.position;
    }
    if (settledTime < 0 && isSpringSettled(state, target, 0.1)) {
      settledTime = step * dt;
    }
  }

  assert.ok(peak > 103.5 && peak < 106.5, `Expected ~5% overshoot in [103.5, 106.5], got ${peak}`);
  assert.ok(settledTime > 0 && settledTime < 0.55, `Expected settle < 0.55s, got ${settledTime}`);
  assert.ok(Math.abs(state.position - target) < 0.08);
});

test('stepSpring1D supports seamless mid-flight target reversal inheriting position and velocity', () => {
  let state: SpringState = { position: 0, velocity: 0 };
  const dt = 1 / 60;
  for (let i = 0; i < 4; i += 1) {
    state = stepSpring1D(state, 200, dt, SLIDER_POSITION_SPRING);
  }
  const midPos = state.position;
  const midVel = state.velocity;
  assert.ok(midPos > 0 && midPos < 200);
  assert.ok(midVel > 0);

  // Reverse target mid-flight; next frame must remain continuous near midPos
  const reversed = stepSpring1D(state, 40, dt, SLIDER_WIDTH_SPRING);
  assert.ok(Math.abs(reversed.position - midPos) < 40);

  state = reversed;
  for (let i = 0; i < 90; i += 1) {
    state = stepSpring1D(state, 40, dt, SLIDER_WIDTH_SPRING);
  }
  assert.ok(isSpringSettled(state, 40, 0.1));
});

test('computeVelocityStretch scales monotonically and caps at maxStretch', () => {
  assert.equal(computeVelocityStretch(0), 1);
  assert.equal(computeVelocityStretch(Number.NaN), 1);
  const slow = computeVelocityStretch(180);
  const medium = computeVelocityStretch(450);
  const fast = computeVelocityStretch(5000);
  assert.ok(slow > 1 && medium > slow);
  assert.equal(fast, 1.055);
  assert.equal(computeVelocityStretch(-5000), 1.055);
});

test('clampSlidingThumbBounds keeps full leftmost-to-rightmost overshoot inside track edges', () => {
  const minEdge = 2;
  const maxEdge = 322;
  const leftX = 4;
  const rightX = 240;
  const thumbW = 80;
  const dt = 1 / 120;

  let xState: SpringState = { position: leftX, velocity: 0 };
  let wState: SpringState = { position: thumbW, velocity: 0 };
  for (let i = 0; i < 120; i += 1) {
    xState = stepSpring1D(xState, rightX, dt, SLIDER_POSITION_SPRING);
    wState = stepSpring1D(wState, thumbW, dt, SLIDER_WIDTH_SPRING);
    const stretch = computeVelocityStretch(xState.velocity);
    const clamped = clampSlidingThumbBounds(xState.position, wState.position, stretch, minEdge, maxEdge);
    assert.ok(clamped.x >= minEdge, `Left edge overflow: ${clamped.x} < ${minEdge}`);
    assert.ok(clamped.x + clamped.width <= maxEdge + 1e-9, `Right edge overflow: ${clamped.x + clamped.width} > ${maxEdge}`);
  }

  xState = { position: rightX, velocity: 0 };
  wState = { position: thumbW, velocity: 0 };
  for (let i = 0; i < 120; i += 1) {
    xState = stepSpring1D(xState, leftX, dt, SLIDER_POSITION_SPRING);
    wState = stepSpring1D(wState, thumbW, dt, SLIDER_WIDTH_SPRING);
    const stretch = computeVelocityStretch(xState.velocity);
    const clamped = clampSlidingThumbBounds(xState.position, wState.position, stretch, minEdge, maxEdge);
    assert.ok(clamped.x >= minEdge, `Left edge overflow on return: ${clamped.x} < ${minEdge}`);
    assert.ok(clamped.x + clamped.width <= maxEdge + 1e-9, `Right edge overflow on return: ${clamped.x + clamped.width} > ${maxEdge}`);
  }
});
