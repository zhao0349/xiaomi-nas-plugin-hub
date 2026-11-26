/**
 * Second-order underdamped spring integrator for segmented/pill slider thumbs.
 * Uses semi-implicit Euler with bounded sub-stepping for smooth frame-rate-independent motion.
 */

export interface SpringState {
  position: number;
  velocity: number;
}

export interface SpringConfig {
  stiffness: number;
  damping: number;
}

/** Crisp ~5.0% discrete step overshoot with fast <0.55s settling under semi-implicit Euler. */
export const SLIDER_POSITION_SPRING: SpringConfig = {
  stiffness: 490,
  damping: 28.5,
};

/** Slightly tighter damping for width morphing so label length transitions stay taut. */
export const SLIDER_WIDTH_SPRING: SpringConfig = {
  stiffness: 500,
  damping: 34,
};

const MAX_DT_SECONDS = 0.032;
const SUB_STEP_SECONDS = 0.008;

/**
 * Advances a 1D damped harmonic oscillator toward `target` over `dtSeconds`.
 */
export function stepSpring1D(
  state: SpringState,
  target: number,
  dtSeconds: number,
  config: SpringConfig,
): SpringState {
  if (!Number.isFinite(dtSeconds) || dtSeconds <= 0) {
    return state;
  }
  let remaining = Math.min(dtSeconds, MAX_DT_SECONDS);
  let position = state.position;
  let velocity = state.velocity;
  const { stiffness, damping } = config;

  while (remaining > 1e-6) {
    const h = Math.min(remaining, SUB_STEP_SECONDS);
    const displacement = position - target;
    const acceleration = -stiffness * displacement - damping * velocity;
    velocity += acceleration * h;
    position += velocity * h;
    remaining -= h;
  }

  return { position, velocity };
}

/**
 * Returns true when both displacement and velocity are below the settling threshold.
 */
export function isSpringSettled(
  state: SpringState,
  target: number,
  epsilon = 0.08,
): boolean {
  return Math.abs(target - state.position) < epsilon && Math.abs(state.velocity) < epsilon;
}

/**
 * Computes horizontal liquid stretch factor from instantaneous thumb velocity.
 */
export function computeVelocityStretch(
  velocityPxPerSec: number,
  maxStretch = 0.055,
): number {
  if (!Number.isFinite(velocityPxPerSec) || velocityPxPerSec === 0) {
    return 1;
  }
  const extra = Math.min(Math.max(0, maxStretch), Math.abs(velocityPxPerSec) / 9000);
  return 1 + extra;
}
