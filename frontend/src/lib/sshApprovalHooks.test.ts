import assert from 'node:assert/strict';
import test from 'node:test';
import {
  HOST_PRIVILEGE_PENDING_CALIBRATION_INTERVAL_MS,
  HOST_PRIVILEGE_PENDING_FOCUS_COOLDOWN_MS,
} from './pluginWorkbenches.ts';
import {
  applyChallengeCountdownTick,
  startChallengeCountdown,
  type ChallengeCountdownTick,
  type ChallengeModalCountdownState,
} from './useChallengeCountdown.ts';
import {
  startPendingApprovalCalibration,
  startPendingApprovalCountdown,
  type IntervalTimerAdapter,
  type PendingCalibrationDocumentAdapter,
  type PendingCalibrationWindowAdapter,
} from './usePendingApprovalCountdown.ts';
import {
  WARNING_BANNER_ARRIVE_ANIMATION_NAME,
  WARNING_BANNER_HIGHLIGHT_FALLBACK_MS,
  scheduleWarningBannerReveal,
  scrollBannerIntoView,
  type BannerAnimationEventLike,
  type BannerElementLike,
  type BannerRevealWindowAdapter,
  type ScrollContainerElementLike,
} from './useWarningBannerReveal.ts';

function createMockIntervalTimer() {
  let nextId = 1;
  const active = new Map<number, { delayMs: number; callback: () => void }>();
  const clearedIds: number[] = [];

  const adapter: IntervalTimerAdapter = {
    setInterval(callback, delayMs) {
      const id = nextId++;
      active.set(id, { delayMs, callback });
      return id;
    },
    clearInterval(timerId) {
      clearedIds.push(timerId);
      active.delete(timerId);
    },
  };

  const tickAll = () => {
    for (const entry of Array.from(active.values())) {
      entry.callback();
    }
  };

  return { adapter, active, clearedIds, tickAll };
}

test('startPendingApprovalCountdown ticks every 1s, clears interval on expiry, and deduplicates expiry per pendingCode', () => {
  let nowMs = 10_000;
  let remaining = 3;
  const updates: number[] = [];
  const expiredSyncCodeRef = { current: null as string | null };
  let expireCalls = 0;
  const timer = createMockIntervalTimer();

  const stop = startPendingApprovalCountdown({
    activeCode: 'CODE-1',
    deadlineMs: 12_000,
    setPendingRemainingSec: (updater) => {
      const next = typeof updater === 'function' ? updater(remaining) : updater;
      if (next !== remaining) {
        remaining = next;
        updates.push(next);
      }
    },
    expiredSyncCodeRef,
    onExpire: () => {
      expireCalls += 1;
    },
    now: () => nowMs,
    timer: timer.adapter,
  });

  // Initial sync sets remaining to 2 and arms 1000ms interval
  assert.equal(remaining, 2);
  assert.deepEqual(updates, [2]);
  assert.equal(timer.active.size, 1);
  assert.equal(Array.from(timer.active.values())[0]?.delayMs, 1000);
  assert.equal(expireCalls, 0);

  // 1s later -> remaining 1
  nowMs = 11_000;
  timer.tickAll();
  assert.equal(remaining, 1);
  assert.equal(expireCalls, 0);

  // Expiry -> remaining 0, clears interval immediately, fires onExpire once
  nowMs = 12_000;
  timer.tickAll();
  assert.equal(remaining, 0);
  assert.equal(timer.active.size, 0);
  assert.equal(expireCalls, 1);
  assert.equal(expiredSyncCodeRef.current, 'CODE-1');

  stop();

  // Re-starting with the same already-expired pendingCode must NOT fire onExpire again
  const stopDup = startPendingApprovalCountdown({
    activeCode: 'CODE-1',
    deadlineMs: 12_000,
    setPendingRemainingSec: (updater) => {
      remaining = typeof updater === 'function' ? updater(remaining) : updater;
    },
    expiredSyncCodeRef,
    onExpire: () => {
      expireCalls += 1;
    },
    now: () => nowMs,
    timer: timer.adapter,
  });
  assert.equal(expireCalls, 1);
  assert.equal(timer.active.size, 0);
  stopDup();

  // Starting with a new expired pendingCode fires onExpire once more
  const stopNewCode = startPendingApprovalCountdown({
    activeCode: 'CODE-2',
    deadlineMs: 12_000,
    setPendingRemainingSec: (updater) => {
      remaining = typeof updater === 'function' ? updater(remaining) : updater;
    },
    expiredSyncCodeRef,
    onExpire: () => {
      expireCalls += 1;
    },
    now: () => nowMs,
    timer: timer.adapter,
  });
  assert.equal(expireCalls, 2);
  assert.equal(expiredSyncCodeRef.current, 'CODE-2');
  stopNewCode();
});

test('startPendingApprovalCalibration gates periodic, visibilitychange, and focus refreshes by visibility, in-flight state, and cooldown', () => {
  let nowMs = 100_000;
  let visibilityState = 'visible';
  const docListeners = new Set<() => void>();
  const winListeners = new Set<() => void>();
  const inFlightSeqsRef = { current: new Set<number>() };
  const lastSyncAtRef = { current: nowMs };
  const timer = createMockIntervalTimer();
  let calibrateCalls = 0;

  const doc: PendingCalibrationDocumentAdapter = {
    get visibilityState() {
      return visibilityState;
    },
    addEventListener: (_type, listener) => {
      docListeners.add(listener);
    },
    removeEventListener: (_type, listener) => {
      docListeners.delete(listener);
    },
  };
  const win: PendingCalibrationWindowAdapter = {
    addEventListener: (_type, listener) => {
      winListeners.add(listener);
    },
    removeEventListener: (_type, listener) => {
      winListeners.delete(listener);
    },
  };

  const stop = startPendingApprovalCalibration({
    inFlightSeqsRef,
    lastSyncAtRef,
    onSilentCalibrate: () => {
      calibrateCalls += 1;
      lastSyncAtRef.current = nowMs;
    },
    now: () => nowMs,
    timer: timer.adapter,
    doc,
    win,
  });

  assert.equal(timer.active.size, 1);
  assert.equal(
    Array.from(timer.active.values())[0]?.delayMs,
    HOST_PRIVILEGE_PENDING_CALIBRATION_INTERVAL_MS,
  );
  assert.equal(docListeners.size, 1);
  assert.equal(winListeners.size, 1);

  // Within focus cooldown -> focus does not trigger
  nowMs += HOST_PRIVILEGE_PENDING_FOCUS_COOLDOWN_MS - 1;
  for (const fn of winListeners) fn();
  assert.equal(calibrateCalls, 0);

  // Past focus cooldown, but hidden -> visibilitychange does not trigger
  nowMs += 1;
  visibilityState = 'hidden';
  for (const fn of docListeners) fn();
  assert.equal(calibrateCalls, 0);

  // Visible, but request in-flight -> skipped
  visibilityState = 'visible';
  inFlightSeqsRef.current.add(1);
  for (const fn of docListeners) fn();
  assert.equal(calibrateCalls, 0);

  // In-flight cleared -> visibilitychange triggers calibration
  inFlightSeqsRef.current.clear();
  for (const fn of docListeners) fn();
  assert.equal(calibrateCalls, 1);

  // Periodic tick before (30s - 1s) elapsed -> skipped
  nowMs += HOST_PRIVILEGE_PENDING_CALIBRATION_INTERVAL_MS - 1001;
  timer.tickAll();
  assert.equal(calibrateCalls, 1);

  // Periodic tick at (30s - 1s) elapsed -> triggers
  nowMs += 1;
  timer.tickAll();
  assert.equal(calibrateCalls, 2);

  stop();
  assert.equal(timer.active.size, 0);
  assert.equal(docListeners.size, 0);
  assert.equal(winListeners.size, 0);
});

test('scrollBannerIntoView computes exact scroll target for modal container, desktop scrollport with sticky topbar, and window fallback', () => {
  // 1. Modal container (.hg-modal-body) with 12px gap and no sticky header
  const modalScrollCalls: Array<{ top: number; behavior: ScrollBehavior }> = [];
  const modalBody: ScrollContainerElementLike = {
    scrollTop: 50,
    getBoundingClientRect: () => ({ top: 100 }),
    querySelector: () => null,
    scrollTo: (opts) => modalScrollCalls.push(opts),
  };
  const modalBanner: BannerElementLike = {
    focus: () => {},
    getBoundingClientRect: () => ({ top: 260 }),
    closest: (selector) => (selector === '.hg-modal-body' ? modalBody : null),
    addEventListener: () => {},
    removeEventListener: () => {},
  };
  const modalTarget = scrollBannerIntoView(modalBanner, {
    scrollContainerSelector: '.hg-modal-body',
    gapPx: 12,
    behavior: 'smooth',
    win: { scrollTo: () => {} },
    doc: null,
  });
  // 50 + (260 - 100) - 0 - 12 = 198
  assert.equal(modalTarget, 198);
  assert.deepEqual(modalScrollCalls, [{ top: 198, behavior: 'smooth' }]);

  // 2. Desktop scrollport ([data-hg-scroll-container="true"]) with 14px gap and sticky .hg-topbar (56px)
  const portScrollCalls: Array<{ top: number; behavior: ScrollBehavior }> = [];
  const topbar = { getBoundingClientRect: () => ({ height: 56 }) };
  const scrollport: ScrollContainerElementLike = {
    scrollTop: 120,
    getBoundingClientRect: () => ({ top: 40 }),
    querySelector: (selector) => (selector === '.hg-topbar' ? topbar : null),
    scrollTo: (opts) => portScrollCalls.push(opts),
  };
  const workbenchBanner: BannerElementLike = {
    focus: () => {},
    getBoundingClientRect: () => ({ top: 340 }),
    closest: (selector) => (selector === '[data-hg-scroll-container="true"]' ? scrollport : null),
    addEventListener: () => {},
    removeEventListener: () => {},
  };
  const portTarget = scrollBannerIntoView(workbenchBanner, {
    scrollContainerSelector: '[data-hg-scroll-container="true"]',
    gapPx: 14,
    stickyHeaderSelector: '.hg-topbar',
    fallbackToWindow: true,
    windowStickyHeaderRootSelector: '.hg-app-shell',
    behavior: 'smooth',
    win: {
      getComputedStyle: () => ({ position: 'sticky' }),
      scrollTo: () => {},
    },
    doc: null,
  });
  // 120 + (340 - 40) - 56 - 14 = 350
  assert.equal(portTarget, 350);
  assert.deepEqual(portScrollCalls, [{ top: 350, behavior: 'smooth' }]);

  // 3. Window fallback with .hg-app-shell fixed .hg-topbar (48px)
  const winScrollCalls: Array<unknown[]> = [];
  const appShell = {
    querySelector: (selector: string) =>
      selector === '.hg-topbar' ? { getBoundingClientRect: () => ({ height: 48 }) } : null,
  };
  const mobileBanner: BannerElementLike = {
    focus: () => {},
    getBoundingClientRect: () => ({ top: 400 }),
    closest: (selector) => (selector === '.hg-app-shell' ? appShell : null),
    addEventListener: () => {},
    removeEventListener: () => {},
  };
  const windowTarget = scrollBannerIntoView(mobileBanner, {
    scrollContainerSelector: '[data-hg-scroll-container="true"]',
    gapPx: 14,
    stickyHeaderSelector: '.hg-topbar',
    fallbackToWindow: true,
    windowStickyHeaderRootSelector: '.hg-app-shell',
    behavior: 'auto',
    win: {
      scrollY: 200,
      getComputedStyle: () => ({ position: 'fixed' }),
      scrollTo: (...args: unknown[]) => {
        winScrollCalls.push(args);
      },
    } as unknown as BannerRevealWindowAdapter,
    doc: null,
  });
  // 200 + (400 - 0) - 48 - 14 = 538
  assert.equal(windowTarget, 538);
  assert.deepEqual(winScrollCalls, [[{ top: 538, behavior: 'auto' }]]);
});

test('scheduleWarningBannerReveal focuses with preventScroll, handles animationend and 1350ms fallback, and respects reduced motion', () => {
  const rafQueue = new Map<number, FrameRequestCallback>();
  let nextRafId = 1;
  const timeoutQueue = new Map<number, { callback: () => void; delayMs: number }>();
  let nextTimeoutId = 1;
  const animListeners = new Set<(event: BannerAnimationEventLike) => void>();
  const focusCalls: Array<FocusOptions | undefined> = [];
  const highlightStates: boolean[] = [];

  const win: BannerRevealWindowAdapter = {
    requestAnimationFrame: (cb) => {
      const id = nextRafId++;
      rafQueue.set(id, cb);
      return id;
    },
    cancelAnimationFrame: (id) => {
      rafQueue.delete(id);
    },
    setTimeout: (callback, delayMs) => {
      const id = nextTimeoutId++;
      timeoutQueue.set(id, { callback, delayMs });
      return id;
    },
    clearTimeout: (id) => {
      timeoutQueue.delete(id);
    },
    scrollTo: () => {},
  };

  const bannerEl: BannerElementLike = {
    focus: (opts) => focusCalls.push(opts),
    getBoundingClientRect: () => ({ top: 100 }),
    closest: () => null,
    addEventListener: (_type, listener) => {
      animListeners.add(listener);
    },
    removeEventListener: (_type, listener) => {
      animListeners.delete(listener);
    },
  };

  const lastHandledRevealSeqRef = { current: 0 };

  // Cancelling before rAF executes must NOT consume revealSeq
  const cancelEarly = scheduleWarningBannerReveal({
    bannerRef: { current: bannerEl },
    revealSeq: 1,
    lastHandledRevealSeqRef,
    setHighlighted: (next) => highlightStates.push(next),
    scrollContainerSelector: '.hg-modal-body',
    gapPx: 12,
    isReducedMotion: () => false,
    win,
    doc: null,
  });
  cancelEarly();
  assert.equal(lastHandledRevealSeqRef.current, 0);
  assert.equal(rafQueue.size, 0);

  // Normal reveal -> rAF runs, focuses with preventScroll, sets highlight, clears on matching animationend
  const cleanup = scheduleWarningBannerReveal({
    bannerRef: { current: bannerEl },
    revealSeq: 1,
    lastHandledRevealSeqRef,
    setHighlighted: (next) => highlightStates.push(next),
    scrollContainerSelector: '.hg-modal-body',
    gapPx: 12,
    isReducedMotion: () => false,
    win,
    doc: null,
  });
  for (const cb of Array.from(rafQueue.values())) cb(0);
  rafQueue.clear();

  assert.equal(lastHandledRevealSeqRef.current, 1);
  assert.deepEqual(focusCalls, [{ preventScroll: true }]);
  assert.equal(highlightStates.at(-1), true);
  assert.equal(animListeners.size, 1);
  assert.equal(Array.from(timeoutQueue.values())[0]?.delayMs, WARNING_BANNER_HIGHLIGHT_FALLBACK_MS);

  // Unrelated animationend is ignored
  for (const listener of Array.from(animListeners)) {
    listener({ target: bannerEl, animationName: 'other-anim' });
  }
  assert.equal(animListeners.size, 1);
  assert.equal(timeoutQueue.size, 1);

  // Matching animationend finishes highlight and clears fallback timer
  for (const listener of Array.from(animListeners)) {
    listener({ target: bannerEl, animationName: WARNING_BANNER_ARRIVE_ANIMATION_NAME });
  }
  assert.equal(animListeners.size, 0);
  assert.equal(timeoutQueue.size, 0);
  assert.equal(highlightStates.at(-1), false);
  cleanup();

  // Fallback timeout clears highlight if animationend never fires
  const cleanupFallback = scheduleWarningBannerReveal({
    bannerRef: { current: bannerEl },
    revealSeq: 2,
    lastHandledRevealSeqRef,
    setHighlighted: (next) => highlightStates.push(next),
    scrollContainerSelector: '.hg-modal-body',
    gapPx: 12,
    isReducedMotion: () => false,
    win,
    doc: null,
  });
  for (const cb of Array.from(rafQueue.values())) cb(0);
  rafQueue.clear();
  assert.equal(highlightStates.at(-1), true);
  for (const entry of Array.from(timeoutQueue.values())) entry.callback();
  assert.equal(highlightStates.at(-1), false);
  assert.equal(animListeners.size, 0);
  cleanupFallback();

  // Reduced motion skips highlight animation and fallback timer entirely
  const reducedStates: boolean[] = [];
  const cleanupReduced = scheduleWarningBannerReveal({
    bannerRef: { current: bannerEl },
    revealSeq: 3,
    lastHandledRevealSeqRef,
    setHighlighted: (next) => reducedStates.push(next),
    scrollContainerSelector: '.hg-modal-body',
    gapPx: 12,
    isReducedMotion: () => true,
    win,
    doc: null,
  });
  for (const cb of Array.from(rafQueue.values())) cb(0);
  rafQueue.clear();
  assert.equal(lastHandledRevealSeqRef.current, 3);
  assert.deepEqual(reducedStates, []);
  assert.equal(animListeners.size, 0);
  assert.equal(timeoutQueue.size, 0);
  cleanupReduced();
});

test('startChallengeCountdown and applyChallengeCountdownTick drive countdown updates and 300s expiry transitions', () => {
  let nowMs = 50_000;
  const countdownEndMs = 53_000;
  const expireAtMs = 350_000;
  const expiredMsg = 'expired-message';
  const timer = createMockIntervalTimer();

  let state: ChallengeModalCountdownState = {
    open: true,
    invalidated: false,
    expired: false,
    countdownRemainingSec: 3,
    error: null,
  };

  const stop = startChallengeCountdown({
    countdownEndMs,
    expireAtMs,
    now: () => nowMs,
    timer: timer.adapter,
    onTick: (tick) => {
      state = applyChallengeCountdownTick(state, tick, expiredMsg);
    },
  });

  // Immediate tick keeps same reference when countdown unchanged
  const refBefore = state;
  assert.equal(state.countdownRemainingSec, 3);
  assert.equal(timer.active.size, 1);
  assert.equal(Array.from(timer.active.values())[0]?.delayMs, 200);

  nowMs = 50_200;
  timer.tickAll();
  assert.equal(state, refBefore);

  // Decrements countdown to 1
  nowMs = 52_100;
  timer.tickAll();
  assert.equal(state.countdownRemainingSec, 1);
  assert.equal(state.expired, false);

  // Countdown reaches 0 before 300s expiry
  nowMs = 53_000;
  timer.tickAll();
  assert.equal(state.countdownRemainingSec, 0);
  assert.equal(state.expired, false);

  // 300s passes -> marks expired and sets expiry message
  nowMs = 350_000;
  timer.tickAll();
  assert.equal(state.expired, true);
  assert.equal(state.countdownRemainingSec, 0);
  assert.equal(state.error, expiredMsg);

  // Preserves existing error if already set prior to expiry
  const withPriorError = applyChallengeCountdownTick(
    {
      open: true,
      invalidated: false,
      expired: false,
      countdownRemainingSec: 1,
      error: 'existing-error',
    },
    { remainingSec: 0, expired: true },
    expiredMsg,
  );
  assert.equal(withPriorError.expired, true);
  assert.equal(withPriorError.error, 'existing-error');

  // Guard: closed or invalidated modal returns exact same reference
  const closedState: ChallengeModalCountdownState = {
    open: false,
    invalidated: false,
    expired: false,
    countdownRemainingSec: 2,
    error: null,
  };
  assert.equal(
    applyChallengeCountdownTick(closedState, { remainingSec: 0, expired: true }, expiredMsg),
    closedState,
  );

  stop();
  assert.equal(timer.active.size, 0);

  // Non-immediate mode (250ms clock tick for InstallDeveloperMode)
  const ticks: ChallengeCountdownTick[] = [];
  const stopClock = startChallengeCountdown({
    countdownEndMs,
    expireAtMs,
    intervalMs: 250,
    immediate: false,
    now: () => nowMs,
    timer: timer.adapter,
    onTick: (tick) => ticks.push(tick),
  });
  assert.equal(ticks.length, 0);
  assert.equal(Array.from(timer.active.values())[0]?.delayMs, 250);
  timer.tickAll();
  assert.equal(ticks.length, 1);
  assert.equal(ticks[0]?.nowMs, nowMs);
  stopClock();
  assert.equal(timer.active.size, 0);
});
