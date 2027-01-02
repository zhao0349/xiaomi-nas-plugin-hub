import { useEffect, useRef } from 'react';
import { computeChallengeRemainingSec } from './pluginWorkbenches';
import type { IntervalTimerAdapter } from './usePendingApprovalCountdown';

export const DEFAULT_CHALLENGE_COUNTDOWN_INTERVAL_MS = 200;

export interface ChallengeCountdownTick {
  nowMs: number;
  remainingSec: number;
  expired: boolean;
}

export interface ChallengeModalCountdownState {
  open: boolean;
  invalidated: boolean;
  expired: boolean;
  countdownRemainingSec: number;
  error: string | null;
}

/**
 * Pure state transition for modal-backed confirmation challenges (request/revoke).
 * Preserves reference identity when nothing changed and retains any existing error.
 */
export function applyChallengeCountdownTick<T extends ChallengeModalCountdownState>(
  prev: T,
  tick: Pick<ChallengeCountdownTick, 'remainingSec' | 'expired'>,
  expiredErrorMessage: string,
): T {
  if (!prev.open || prev.invalidated || prev.expired) {
    return prev;
  }
  if (tick.expired) {
    return {
      ...prev,
      expired: true,
      countdownRemainingSec: 0,
      error: prev.error ?? expiredErrorMessage,
    };
  }
  if (prev.countdownRemainingSec === tick.remainingSec) {
    return prev;
  }
  return { ...prev, countdownRemainingSec: tick.remainingSec };
}

export interface StartChallengeCountdownOptions {
  countdownEndMs: number;
  expireAtMs: number;
  onTick: (tick: ChallengeCountdownTick) => void;
  intervalMs?: number;
  immediate?: boolean;
  now?: () => number;
  timer?: IntervalTimerAdapter;
}

export function startChallengeCountdown(options: StartChallengeCountdownOptions): () => void {
  const {
    countdownEndMs,
    expireAtMs,
    onTick,
    intervalMs = DEFAULT_CHALLENGE_COUNTDOWN_INTERVAL_MS,
    immediate = true,
    now = () => Date.now(),
    timer = {
      setInterval: (callback, delayMs) => window.setInterval(callback, delayMs),
      clearInterval: (timerId) => window.clearInterval(timerId),
    },
  } = options;

  const syncTick = () => {
    const nowMs = now();
    onTick({
      nowMs,
      remainingSec: computeChallengeRemainingSec(nowMs, countdownEndMs),
      expired: nowMs >= expireAtMs,
    });
  };

  if (immediate) {
    syncTick();
  }
  const timerId = timer.setInterval(syncTick, intervalMs);
  return () => timer.clearInterval(timerId);
}

export interface UseChallengeCountdownOptions {
  active: boolean;
  countdownEndMs: number;
  expireAtMs: number;
  onTick: (tick: ChallengeCountdownTick) => void;
  intervalMs?: number;
  immediate?: boolean;
  resetKey?: unknown;
}

/**
 * Drives periodic challenge countdown and expiry ticks while a confirmation dialog is active.
 */
export function useChallengeCountdown({
  active,
  countdownEndMs,
  expireAtMs,
  onTick,
  intervalMs = DEFAULT_CHALLENGE_COUNTDOWN_INTERVAL_MS,
  immediate = true,
  resetKey,
}: UseChallengeCountdownOptions): void {
  const onTickRef = useRef(onTick);
  onTickRef.current = onTick;

  useEffect(() => {
    if (typeof window === 'undefined' || !active) {
      return undefined;
    }
    return startChallengeCountdown({
      countdownEndMs,
      expireAtMs,
      intervalMs,
      immediate,
      onTick: (tick) => onTickRef.current(tick),
    });
  }, [active, countdownEndMs, expireAtMs, immediate, intervalMs, resetKey]);
}
