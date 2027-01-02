import { useEffect, useRef, type Dispatch, type MutableRefObject, type SetStateAction } from 'react';
import {
  HOST_PRIVILEGE_PENDING_CALIBRATION_INTERVAL_MS,
  HOST_PRIVILEGE_PENDING_FOCUS_COOLDOWN_MS,
  computeHostPrivilegePendingRemainingSec,
} from './pluginWorkbenches';

export interface IntervalTimerAdapter {
  setInterval: (callback: () => void, delayMs: number) => number;
  clearInterval: (timerId: number) => void;
}

export interface PendingCalibrationDocumentAdapter {
  readonly visibilityState: string;
  addEventListener: (type: 'visibilitychange', listener: () => void) => void;
  removeEventListener: (type: 'visibilitychange', listener: () => void) => void;
}

export interface PendingCalibrationWindowAdapter {
  addEventListener: (type: 'focus', listener: () => void) => void;
  removeEventListener: (type: 'focus', listener: () => void) => void;
}

export interface StartPendingApprovalCountdownOptions {
  activeCode: string;
  deadlineMs: number;
  setPendingRemainingSec: Dispatch<SetStateAction<number>>;
  expiredSyncCodeRef: MutableRefObject<string | null>;
  onExpire: () => void;
  now?: () => number;
  timer?: IntervalTimerAdapter;
}

export function startPendingApprovalCountdown(
  options: StartPendingApprovalCountdownOptions,
): () => void {
  const {
    activeCode,
    deadlineMs,
    setPendingRemainingSec,
    expiredSyncCodeRef,
    onExpire,
    now = () => Date.now(),
    timer = {
      setInterval: (callback, delayMs) => window.setInterval(callback, delayMs),
      clearInterval: (timerId) => window.clearInterval(timerId),
    },
  } = options;

  let timerId: number | null = null;
  const syncCountdown = () => {
    const nextSec = computeHostPrivilegePendingRemainingSec(now(), deadlineMs);
    setPendingRemainingSec((prev) => (prev === nextSec ? prev : nextSec));
    if (nextSec <= 0) {
      if (timerId !== null) {
        timer.clearInterval(timerId);
        timerId = null;
      }
      if (expiredSyncCodeRef.current !== activeCode) {
        expiredSyncCodeRef.current = activeCode;
        onExpire();
      }
    }
  };

  syncCountdown();
  if (computeHostPrivilegePendingRemainingSec(now(), deadlineMs) > 0) {
    timerId = timer.setInterval(syncCountdown, 1000);
  }

  return () => {
    if (timerId !== null) {
      timer.clearInterval(timerId);
    }
  };
}

export interface StartPendingApprovalCalibrationOptions {
  inFlightSeqsRef: MutableRefObject<Set<number>>;
  lastSyncAtRef: MutableRefObject<number>;
  onSilentCalibrate: () => void;
  now?: () => number;
  timer?: IntervalTimerAdapter;
  doc?: PendingCalibrationDocumentAdapter | null;
  win?: PendingCalibrationWindowAdapter;
}

export function startPendingApprovalCalibration(
  options: StartPendingApprovalCalibrationOptions,
): () => void {
  const {
    inFlightSeqsRef,
    lastSyncAtRef,
    onSilentCalibrate,
    now = () => Date.now(),
    timer = {
      setInterval: (callback, delayMs) => window.setInterval(callback, delayMs),
      clearInterval: (timerId) => window.clearInterval(timerId),
    },
    doc = typeof document !== 'undefined' ? document : null,
    win = window,
  } = options;

  const maybeCalibrate = (minElapsedMs: number) => {
    if (doc && doc.visibilityState === 'hidden') {
      return;
    }
    if (inFlightSeqsRef.current.size > 0) {
      return;
    }
    if (now() - lastSyncAtRef.current < minElapsedMs) {
      return;
    }
    onSilentCalibrate();
  };

  const intervalId = timer.setInterval(
    () => maybeCalibrate(HOST_PRIVILEGE_PENDING_CALIBRATION_INTERVAL_MS - 1000),
    HOST_PRIVILEGE_PENDING_CALIBRATION_INTERVAL_MS,
  );
  const handleVisibilityOrFocus = () => {
    maybeCalibrate(HOST_PRIVILEGE_PENDING_FOCUS_COOLDOWN_MS);
  };
  if (doc) {
    doc.addEventListener('visibilitychange', handleVisibilityOrFocus);
  }
  win.addEventListener('focus', handleVisibilityOrFocus);

  return () => {
    timer.clearInterval(intervalId);
    if (doc) {
      doc.removeEventListener('visibilitychange', handleVisibilityOrFocus);
    }
    win.removeEventListener('focus', handleVisibilityOrFocus);
  };
}

export interface UsePendingApprovalCountdownOptions {
  isPending: boolean;
  pendingCode: string | null | undefined;
  pendingDeadlineMs: number | null;
  pendingRemainingSec: number;
  setPendingRemainingSec: Dispatch<SetStateAction<number>>;
  expiredSyncCodeRef: MutableRefObject<string | null>;
  inFlightSeqsRef: MutableRefObject<Set<number>>;
  lastSyncAtRef: MutableRefObject<number>;
  onExpire: () => void;
  onSilentCalibrate: () => void;
}

/**
 * Drives the local 1-second SSH approval countdown anchored to pendingDeadlineMs,
 * deduplicates expiry refreshes per pendingCode, and runs 30-second silent
 * calibration plus throttled visibilitychange/focus refreshes while visible.
 */
export function usePendingApprovalCountdown({
  isPending,
  pendingCode,
  pendingDeadlineMs,
  pendingRemainingSec,
  setPendingRemainingSec,
  expiredSyncCodeRef,
  inFlightSeqsRef,
  lastSyncAtRef,
  onExpire,
  onSilentCalibrate,
}: UsePendingApprovalCountdownOptions): void {
  const onExpireRef = useRef(onExpire);
  onExpireRef.current = onExpire;
  const onSilentCalibrateRef = useRef(onSilentCalibrate);
  onSilentCalibrateRef.current = onSilentCalibrate;

  // Local 1-second visual countdown anchored to snapshot receivedAtMs + pendingRemainingSec
  useEffect(() => {
    if (
      typeof window === 'undefined' ||
      !isPending ||
      !pendingCode ||
      pendingDeadlineMs === null
    ) {
      return undefined;
    }
    return startPendingApprovalCountdown({
      activeCode: pendingCode,
      deadlineMs: pendingDeadlineMs,
      setPendingRemainingSec,
      expiredSyncCodeRef,
      onExpire: () => onExpireRef.current(),
    });
  }, [expiredSyncCodeRef, isPending, pendingCode, pendingDeadlineMs, setPendingRemainingSec]);

  // Low-frequency silent calibration (30s, paused when hidden) + throttled focus/visibility sync
  const isPendingCountingDown =
    isPending &&
    Boolean(pendingCode) &&
    pendingDeadlineMs !== null &&
    pendingRemainingSec > 0;

  useEffect(() => {
    if (typeof window === 'undefined' || !isPendingCountingDown) {
      return undefined;
    }
    return startPendingApprovalCalibration({
      inFlightSeqsRef,
      lastSyncAtRef,
      onSilentCalibrate: () => onSilentCalibrateRef.current(),
    });
  }, [inFlightSeqsRef, isPendingCountingDown, lastSyncAtRef]);
}
