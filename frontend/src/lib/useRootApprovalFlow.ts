import { useCallback, useEffect, useRef, useState } from 'react';
import { copyTextToClipboard } from './clipboard';
import { computeScrollTargetTop, prefersReducedMotion } from './commonUtils';
import {
  ROOT_APPROVAL_PENDING_CALIBRATION_INTERVAL_MS,
  ROOT_APPROVAL_PENDING_FOCUS_COOLDOWN_MS,
  ROOT_APPROVAL_REQUEST_COUNTDOWN_SEC,
  ROOT_APPROVAL_REVOKE_COUNTDOWN_SEC,
  buildRootApprovalChallengeTriplet,
  canSubmitRootApprovalRequest,
  canSubmitRootApprovalRevoke,
  computeChallengeRemainingSec,
  computeRootApprovalPendingDeadlineMs,
  computeRootApprovalPendingRemainingSec,
  isRootApprovalChallengeInvalidatedError,
  isRootApprovalStateConflict,
  type RootApprovalChallenge,
  type RootApprovalChallengeKind,
  type RootApprovalChallengeTriplet,
  type RootApprovalState,
  type RootApprovalStatus,
  type RootApprovalSyncReason,
  type RootApprovalSyncUiMode,
} from './rootApprovalState';

export interface RootApprovalApiResult<T = Record<string, never>> {
  ok: boolean;
  data?: T;
  error?: string | null;
  errorCode?: string | null;
}

export interface RootApprovalApi {
  fetchStatus: (opts: {
    reason: RootApprovalSyncReason;
    signal?: AbortSignal;
  }) => Promise<RootApprovalApiResult<{ status: RootApprovalStatus | null }>>;
  initChallenge: (
    action: RootApprovalChallengeKind,
  ) => Promise<RootApprovalApiResult<{ challenge: RootApprovalChallenge | null }>>;
  confirmRequest: (
    triplet: RootApprovalChallengeTriplet,
  ) => Promise<RootApprovalApiResult<{ confirmed: boolean }>>;
  submitAction: (
    action: RootApprovalChallengeKind,
    triplet: RootApprovalChallengeTriplet,
  ) => Promise<RootApprovalApiResult<{ status: RootApprovalStatus | null }>>;
  cancelChallenge: (
    action: RootApprovalChallengeKind,
    triplet: RootApprovalChallengeTriplet,
  ) => Promise<void>;
  cancelPending: () => Promise<RootApprovalApiResult<{ status: RootApprovalStatus | null }>>;
}

export interface RootApprovalFlowCopy {
  detectedEnabled: string;
  pendingExpiredOnExpiry: string;
  pendingExpiredOnSilent: string;
  pendingExpiredOnManual: string;
  formatPendingStillWaiting: (remainingSec: number) => string;
  fetchStatusFailed: string;
  initRequestFailed: string;
  initRevokeFailed: string;
  requestExpiredInModal: string;
  revokeExpiredInModal: string;
  confirmNotAcked: string;
  confirmFailedInvalidated: string;
  confirmFailedRetryable: string;
  submitRequestInvalidated: string;
  submitRequestFailed: string;
  submitRevokeInvalidated: string;
  submitRevokeFailed: string;
  formatRequestSubmittedPending: (pendingCode: string) => string;
  requestSubmittedUpdated: string;
  requestSubmittedFallbackRefresh: string;
  revokeSubmitted: string;
  cancelPendingSucceeded: string;
  cancelPendingFailed: string;
  copyCommandEmpty: (label?: string) => string;
  copyCommandCopied: (label?: string) => string;
  copyCommandFallback: (cmd: string, label?: string) => string;
}

export interface RootApprovalRefreshOptions {
  reason?: RootApprovalSyncReason;
  signal?: AbortSignal;
  clearNoticeOnSuccess?: boolean;
}

export interface UseRootApprovalFlowOptions {
  initialStatus?: RootApprovalStatus | null;
  autoFetchOnMount?: boolean;
  errorCodePrefix: string;
  scrollContainerSelector: string;
  scrollGapPx?: number;
  measureStickyTopbar?: boolean;
  api: RootApprovalApi;
  copy: RootApprovalFlowCopy;
  notify: (message: string) => void;
  clearNotice?: () => void;
  onStateTransition?: (prev: RootApprovalState | null, next: RootApprovalState) => void;
  onRequestSubmitted?: (next: RootApprovalStatus | null) => void;
  onRevokeSubmitted?: (next: RootApprovalStatus | null) => Promise<void> | void;
}

function extractErrorCode(err: unknown): string | undefined {
  return err && typeof err === 'object' && 'code' in err && typeof err.code === 'string'
    ? err.code.trim()
    : undefined;
}

function extractErrorMessage(err: unknown, fallback: string): string {
  return err instanceof Error && err.message ? err.message : fallback;
}

export function useRootApprovalFlow(options: UseRootApprovalFlowOptions) {
  const {
    initialStatus = null,
    autoFetchOnMount = false,
    errorCodePrefix,
    scrollContainerSelector,
    scrollGapPx = 12,
    measureStickyTopbar = false,
  } = options;

  const apiRef = useRef(options.api);
  apiRef.current = options.api;
  const copyRef = useRef(options.copy);
  copyRef.current = options.copy;
  const notifyRef = useRef(options.notify);
  notifyRef.current = options.notify;
  const clearNoticeRef = useRef(options.clearNotice);
  clearNoticeRef.current = options.clearNotice;
  const onStateTransitionRef = useRef(options.onStateTransition);
  onStateTransitionRef.current = options.onStateTransition;
  const onRequestSubmittedRef = useRef(options.onRequestSubmitted);
  onRequestSubmittedRef.current = options.onRequestSubmitted;
  const onRevokeSubmittedRef = useRef(options.onRevokeSubmitted);
  onRevokeSubmittedRef.current = options.onRevokeSubmitted;

  const [status, setStatus] = useState<RootApprovalStatus | null>(() => initialStatus);
  const statusRef = useRef<RootApprovalStatus | null>(status);
  statusRef.current = status;

  const [pendingDeadlineMs, setPendingDeadlineMs] = useState<number | null>(() =>
    computeRootApprovalPendingDeadlineMs(initialStatus, Date.now()),
  );
  const [pendingRemainingSec, setPendingRemainingSec] = useState<number>(() => {
    const nowMs = Date.now();
    return computeRootApprovalPendingRemainingSec(
      nowMs,
      computeRootApprovalPendingDeadlineMs(initialStatus, nowMs),
    );
  });
  const [syncUiMode, setSyncUiMode] = useState<RootApprovalSyncUiMode>('idle');
  const [mutationBusy, setMutationBusy] = useState(false);
  const [statusError, setStatusError] = useState('');

  const [action, setAction] = useState<RootApprovalChallengeKind | null>(null);
  const [triggerElementId, setTriggerElementId] = useState<string | undefined>(undefined);
  const [challenge, setChallenge] = useState<RootApprovalChallenge | null>(null);
  const [countdownEndMs, setCountdownEndMs] = useState(0);
  const [expireAtMs, setExpireAtMs] = useState(0);
  const [remaining, setRemaining] = useState(0);
  const [expired, setExpired] = useState(false);
  const [checked, setChecked] = useState(false);
  const [acknowledged, setAcknowledged] = useState(false);
  const [modalLoading, setModalLoading] = useState(false);
  const [confirmSending, setConfirmSending] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [invalidated, setInvalidated] = useState(false);
  const [modalError, setModalError] = useState('');

  const bannerRef = useRef<HTMLDivElement | null>(null);
  const [revealSeq, setRevealSeq] = useState(0);
  const lastHandledRevealSeqRef = useRef(0);
  const [bannerHighlighted, setBannerHighlighted] = useState(false);

  const fetchSeqRef = useRef(0);
  const inFlightSeqsRef = useRef<Set<number>>(new Set());
  const revisionRef = useRef(0);
  const lastSyncAtRef = useRef(Date.now());
  const expiredSyncCodeRef = useRef<string | null>(null);
  const modalSeqRef = useRef(0);
  const confirmSentRef = useRef(false);
  const mountedRef = useRef(true);
  const activeChallengeRef = useRef<{
    action: RootApprovalChallengeKind;
    challenge: RootApprovalChallenge;
    expiresAtMs: number;
  } | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      fetchSeqRef.current += 1;
      modalSeqRef.current += 1;
      const active = activeChallengeRef.current;
      activeChallengeRef.current = null;
      if (active && Date.now() < active.expiresAtMs) {
        void apiRef.current
          .cancelChallenge(active.action, buildRootApprovalChallengeTriplet(active.challenge))
          .catch(() => {});
      }
    };
  }, []);

  const applyStatusSnapshot = useCallback(
    (next: RootApprovalStatus | null, receivedAtMs = Date.now()) => {
      lastSyncAtRef.current = receivedAtMs;
      statusRef.current = next;
      setStatus(next);
      if (next && next.state === 'PENDING') {
        if (
          expiredSyncCodeRef.current &&
          expiredSyncCodeRef.current !== next.pendingCode
        ) {
          expiredSyncCodeRef.current = null;
        }
        const deadlineMs = computeRootApprovalPendingDeadlineMs(next, receivedAtMs);
        setPendingDeadlineMs(deadlineMs);
        setPendingRemainingSec(
          computeRootApprovalPendingRemainingSec(receivedAtMs, deadlineMs),
        );
      } else {
        expiredSyncCodeRef.current = null;
        setPendingDeadlineMs(null);
        setPendingRemainingSec(0);
      }
    },
    [],
  );

  const resetModalState = useCallback(() => {
    confirmSentRef.current = false;
    activeChallengeRef.current = null;
    setAction(null);
    setTriggerElementId(undefined);
    setChallenge(null);
    setCountdownEndMs(0);
    setExpireAtMs(0);
    setRemaining(0);
    setExpired(false);
    setChecked(false);
    setAcknowledged(false);
    setModalLoading(false);
    setConfirmSending(false);
    setSubmitting(false);
    setInvalidated(false);
    setModalError('');
  }, []);

  const refresh = useCallback(
    async (
      optsOrSignal?: AbortSignal | RootApprovalRefreshOptions,
    ): Promise<RootApprovalState | null> => {
      const isSignal =
        typeof AbortSignal !== 'undefined' && optsOrSignal instanceof AbortSignal;
      const opts: RootApprovalRefreshOptions | undefined = isSignal
        ? undefined
        : (optsOrSignal as RootApprovalRefreshOptions | undefined);
      const reason: RootApprovalSyncReason = isSignal ? 'initial' : opts?.reason ?? 'silent';
      const signal: AbortSignal | undefined = isSignal
        ? (optsOrSignal as AbortSignal)
        : opts?.signal;

      if (reason === 'silent' && inFlightSeqsRef.current.size > 0) {
        return null;
      }

      const seq = ++fetchSeqRef.current;
      const rev = revisionRef.current;
      const prevState = statusRef.current?.state ?? null;
      inFlightSeqsRef.current.add(seq);
      if (reason === 'initial' || reason === 'manual' || reason === 'expiry') {
        setSyncUiMode(reason);
      }
      if (reason === 'initial' || reason === 'manual') {
        setStatusError('');
      }
      try {
        const res = await apiRef.current.fetchStatus({ reason, signal });
        if (
          !mountedRef.current ||
          signal?.aborted ||
          seq !== fetchSeqRef.current ||
          rev !== revisionRef.current
        ) {
          return null;
        }
        const next = res.ok ? res.data?.status ?? null : null;
        if (!res.ok || !next) {
          const message = res.error || copyRef.current.fetchStatusFailed;
          if (reason === 'initial' || reason === 'manual') {
            if (reason === 'initial' && !statusRef.current) {
              applyStatusSnapshot(null);
            }
            setStatusError(message);
            if (reason === 'manual') {
              notifyRef.current(message);
            }
          }
          return null;
        }
        revisionRef.current += 1;
        applyStatusSnapshot(next);
        setStatusError('');

        if (prevState !== next.state) {
          onStateTransitionRef.current?.(prevState, next.state);
        }

        const copy = copyRef.current;
        if (reason === 'conflict') {
          // Keep caller's conflict error visible while updating authoritative state.
        } else if (prevState === 'PENDING' && next.state === 'ENABLED') {
          notifyRef.current(copy.detectedEnabled);
        } else if (prevState === 'PENDING' && next.state === 'DISABLED') {
          if (reason === 'expiry') {
            notifyRef.current(copy.pendingExpiredOnExpiry);
          } else if (reason === 'silent') {
            notifyRef.current(copy.pendingExpiredOnSilent);
          } else if (reason === 'manual') {
            notifyRef.current(copy.pendingExpiredOnManual);
          }
        } else if (reason === 'manual' && next.state === 'PENDING') {
          notifyRef.current(copy.formatPendingStillWaiting(next.pendingRemainingSec));
        } else if (reason === 'manual' && opts?.clearNoticeOnSuccess !== false) {
          clearNoticeRef.current?.();
        }
        return next.state;
      } catch (err) {
        if (!mountedRef.current || signal?.aborted || seq !== fetchSeqRef.current) return null;
        const message = extractErrorMessage(err, copyRef.current.fetchStatusFailed);
        if (reason === 'initial' || reason === 'manual') {
          if (reason === 'initial' && !statusRef.current) applyStatusSnapshot(null);
          setStatusError(message);
          if (reason === 'manual') notifyRef.current(message);
        }
        return null;
      } finally {
        inFlightSeqsRef.current.delete(seq);
        if (mountedRef.current && seq === fetchSeqRef.current) setSyncUiMode('idle');
      }
    },
    [applyStatusSnapshot],
  );

  useEffect(() => {
    if (!autoFetchOnMount) {
      return undefined;
    }
    const controller = new AbortController();
    void refresh({ reason: 'initial', signal: controller.signal });
    return () => controller.abort();
  }, [autoFetchOnMount, refresh]);

  // Local 1-second visual countdown anchored to snapshot receivedAtMs + pendingRemainingSec
  useEffect(() => {
    if (
      typeof window === 'undefined' ||
      status?.state !== 'PENDING' ||
      !status.pendingCode ||
      pendingDeadlineMs === null
    ) {
      return undefined;
    }
    const activeCode = status.pendingCode;
    const deadlineMs = pendingDeadlineMs;
    let timerId: number | null = null;
    const syncCountdown = () => {
      const nextSec = computeRootApprovalPendingRemainingSec(Date.now(), deadlineMs);
      setPendingRemainingSec((prev) => (prev === nextSec ? prev : nextSec));
      if (nextSec <= 0) {
        if (timerId !== null) {
          window.clearInterval(timerId);
          timerId = null;
        }
        if (expiredSyncCodeRef.current !== activeCode) {
          expiredSyncCodeRef.current = activeCode;
          void refresh({ reason: 'expiry', clearNoticeOnSuccess: false });
        }
      }
    };
    syncCountdown();
    if (computeRootApprovalPendingRemainingSec(Date.now(), deadlineMs) > 0) {
      timerId = window.setInterval(syncCountdown, 1000);
    }
    return () => {
      if (timerId !== null) {
        window.clearInterval(timerId);
      }
    };
  }, [pendingDeadlineMs, refresh, status?.pendingCode, status?.state]);

  // Low-frequency silent calibration (30s, paused when hidden) + throttled focus/visibility sync
  const isPendingCountingDown =
    status?.state === 'PENDING' &&
    Boolean(status.pendingCode) &&
    pendingDeadlineMs !== null &&
    pendingRemainingSec > 0;

  useEffect(() => {
    if (typeof window === 'undefined' || !isPendingCountingDown) {
      return undefined;
    }
    const maybeCalibrate = (minElapsedMs: number) => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
        return;
      }
      if (inFlightSeqsRef.current.size > 0) {
        return;
      }
      if (Date.now() - lastSyncAtRef.current < minElapsedMs) {
        return;
      }
      void refresh({ reason: 'silent', clearNoticeOnSuccess: false });
    };
    const intervalId = window.setInterval(
      () => maybeCalibrate(ROOT_APPROVAL_PENDING_CALIBRATION_INTERVAL_MS - 1000),
      ROOT_APPROVAL_PENDING_CALIBRATION_INTERVAL_MS,
    );
    const handleVisibilityOrFocus = () => {
      maybeCalibrate(ROOT_APPROVAL_PENDING_FOCUS_COOLDOWN_MS);
    };
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', handleVisibilityOrFocus);
    }
    window.addEventListener('focus', handleVisibilityOrFocus);
    return () => {
      window.clearInterval(intervalId);
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', handleVisibilityOrFocus);
      }
      window.removeEventListener('focus', handleVisibilityOrFocus);
    };
  }, [isPendingCountingDown, refresh]);

  // Smooth scroll + focus({ preventScroll: true }) + 1.2s arrival highlight
  useEffect(() => {
    if (
      revealSeq <= 0 ||
      revealSeq === lastHandledRevealSeqRef.current ||
      status?.state !== 'PENDING' ||
      action !== null ||
      typeof window === 'undefined'
    ) {
      return undefined;
    }
    let cancelled = false;
    let highlightTimer: number | null = null;
    let cleanupAnimListener: (() => void) | null = null;
    const rafId = window.requestAnimationFrame(() => {
      if (cancelled) {
        return;
      }
      const bannerEl = bannerRef.current;
      if (!bannerEl) {
        return;
      }
      lastHandledRevealSeqRef.current = revealSeq;
      try {
        bannerEl.focus({ preventScroll: true });
      } catch {
        // Do not fall back to parameterless focus(), which may force an abrupt jump.
      }
      const reducedMotion = prefersReducedMotion();
      const behavior: ScrollBehavior = reducedMotion ? 'auto' : 'smooth';
      const measureStickyTopbarHeight = (root: HTMLElement | null): number => {
        if (!measureStickyTopbar) {
          return 0;
        }
        const topbar = root?.querySelector<HTMLElement>('.hg-topbar');
        if (!topbar) {
          return 0;
        }
        const pos = window.getComputedStyle?.(topbar)?.position;
        if (pos && pos !== 'sticky' && pos !== 'fixed') {
          return 0;
        }
        return topbar.getBoundingClientRect().height;
      };
      const scrollContainer = bannerEl.closest<HTMLElement>(scrollContainerSelector);
      if (scrollContainer) {
        const targetTop = computeScrollTargetTop({
          elementTop: bannerEl.getBoundingClientRect().top,
          containerTop: scrollContainer.getBoundingClientRect().top,
          currentScrollTop: scrollContainer.scrollTop,
          stickyHeaderHeight: measureStickyTopbarHeight(scrollContainer),
          gapPx: scrollGapPx,
        });
        if (typeof scrollContainer.scrollTo === 'function') {
          try {
            scrollContainer.scrollTo({ top: targetTop, behavior });
          } catch {
            scrollContainer.scrollTop = targetTop;
          }
        } else {
          scrollContainer.scrollTop = targetTop;
        }
      } else if (measureStickyTopbar) {
        const currentY =
          window.scrollY ?? window.pageYOffset ?? document.documentElement?.scrollTop ?? 0;
        const targetTop = computeScrollTargetTop({
          elementTop: bannerEl.getBoundingClientRect().top,
          containerTop: 0,
          currentScrollTop: currentY,
          stickyHeaderHeight: measureStickyTopbarHeight(
            bannerEl.closest<HTMLElement>('.hg-app-shell'),
          ),
          gapPx: scrollGapPx,
        });
        try {
          window.scrollTo({ top: targetTop, behavior });
        } catch {
          window.scrollTo(0, targetTop);
        }
      }
      if (!reducedMotion) {
        setBannerHighlighted(true);
        const finishHighlight = () => {
          if (highlightTimer !== null) {
            window.clearTimeout(highlightTimer);
            highlightTimer = null;
          }
          cleanupAnimListener?.();
          cleanupAnimListener = null;
          setBannerHighlighted(false);
        };
        const onAnimEnd = (event: AnimationEvent) => {
          if (event.target === bannerEl && event.animationName === 'hg-warn-banner-arrive') {
            finishHighlight();
          }
        };
        bannerEl.addEventListener('animationend', onAnimEnd);
        cleanupAnimListener = () => bannerEl.removeEventListener('animationend', onAnimEnd);
        highlightTimer = window.setTimeout(finishHighlight, 1350);
      }
    });
    return () => {
      cancelled = true;
      window.cancelAnimationFrame(rafId);
      cleanupAnimListener?.();
      if (highlightTimer !== null) {
        window.clearTimeout(highlightTimer);
      }
      setBannerHighlighted(false);
    };
  }, [action, measureStickyTopbar, revealSeq, scrollContainerSelector, scrollGapPx, status?.state]);

  // Modal countdown (3s request / 1s revoke) and challenge TTL expiry ticker
  useEffect(() => {
    if (
      typeof window === 'undefined' ||
      !action ||
      modalLoading ||
      !challenge ||
      invalidated ||
      expired
    ) {
      return undefined;
    }
    const activeAction = action;
    const syncTick = () => {
      const nowMs = Date.now();
      const nextCountdown = computeChallengeRemainingSec(nowMs, countdownEndMs);
      const nextExpired = nowMs >= expireAtMs;
      if (nextExpired) {
        activeChallengeRef.current = null;
        setExpired(true);
        setRemaining(0);
        setModalError((prev) =>
          prev ||
          (activeAction === 'request'
            ? copyRef.current.requestExpiredInModal
            : copyRef.current.revokeExpiredInModal),
        );
        return;
      }
      setRemaining((prev) => (prev === nextCountdown ? prev : nextCountdown));
    };
    syncTick();
    const timer = window.setInterval(syncTick, 200);
    return () => window.clearInterval(timer);
  }, [action, challenge, countdownEndMs, expireAtMs, expired, invalidated, modalLoading]);

  const refreshOnConflict = useCallback(
    (errorCode: string | null | undefined) => {
      if (isRootApprovalStateConflict(errorCode, errorCodePrefix)) {
        void refresh({ reason: 'conflict', clearNoticeOnSuccess: false });
      }
    },
    [errorCodePrefix, refresh],
  );

  const openAction = useCallback(
    async (nextAction: RootApprovalChallengeKind, nextTriggerElementId?: string) => {
      if (mutationBusy || submitting || modalLoading) {
        return;
      }
      const seq = ++modalSeqRef.current;
      confirmSentRef.current = false;
      activeChallengeRef.current = null;
      const initialCountdown =
        nextAction === 'request'
          ? ROOT_APPROVAL_REQUEST_COUNTDOWN_SEC
          : ROOT_APPROVAL_REVOKE_COUNTDOWN_SEC;
      setAction(nextAction);
      setTriggerElementId(nextTriggerElementId);
      setChallenge(null);
      setCountdownEndMs(0);
      setExpireAtMs(0);
      setRemaining(initialCountdown);
      setExpired(false);
      setChecked(false);
      setAcknowledged(false);
      setConfirmSending(false);
      setSubmitting(false);
      setInvalidated(false);
      setModalError('');
      setModalLoading(true);
      try {
        const res = await apiRef.current.initChallenge(nextAction);
        const nextChallenge = res.ok ? res.data?.challenge ?? null : null;
        if (modalSeqRef.current !== seq || !mountedRef.current) {
          if (nextChallenge) {
            void apiRef.current
              .cancelChallenge(nextAction, buildRootApprovalChallengeTriplet(nextChallenge))
              .catch(() => {});
          }
          return;
        }
        if (!res.ok || !nextChallenge) {
          refreshOnConflict(res.errorCode);
          activeChallengeRef.current = null;
          setInvalidated(true);
          setRemaining(0);
          setModalError(
            res.error ||
              (nextAction === 'request'
                ? copyRef.current.initRequestFailed
                : copyRef.current.initRevokeFailed),
          );
          return;
        }
        const receivedAtMs = Date.now();
        const delaySec = Math.max(initialCountdown, Math.ceil(nextChallenge.minDelaySec));
        const nextExpireAtMs = receivedAtMs + Math.max(1, nextChallenge.ttlSec) * 1000;
        activeChallengeRef.current = {
          action: nextAction,
          challenge: nextChallenge,
          expiresAtMs: nextExpireAtMs,
        };
        setChallenge(nextChallenge);
        setCountdownEndMs(receivedAtMs + delaySec * 1000);
        setExpireAtMs(nextExpireAtMs);
        setRemaining(delaySec);
        setExpired(false);
        setInvalidated(false);
        setModalError('');
      } catch (err) {
        if (modalSeqRef.current !== seq || !mountedRef.current) return;
        const code = extractErrorCode(err);
        activeChallengeRef.current = null;
        setInvalidated(true);
        setRemaining(0);
        refreshOnConflict(code);
        setModalError(
          extractErrorMessage(
            err,
            nextAction === 'request'
              ? copyRef.current.initRequestFailed
              : copyRef.current.initRevokeFailed,
          ),
        );
      } finally {
        if (modalSeqRef.current === seq && mountedRef.current) setModalLoading(false);
      }
    },
    [modalLoading, mutationBusy, refreshOnConflict, submitting],
  );

  const open = useCallback(
    async (nextTriggerElementId?: string) => {
      const current = statusRef.current;
      if (!current || current.state === 'PENDING') return;
      await openAction(current.state === 'ENABLED' ? 'revoke' : 'request', nextTriggerElementId);
    },
    [openAction],
  );

  const acknowledge = useCallback(
    async (value: boolean) => {
      if (action !== 'request' || modalLoading || invalidated || expired || confirmSending || submitting) {
        return;
      }
      setChecked(value);
      if (!value || acknowledged || confirmSentRef.current || !challenge) return;
      const seq = modalSeqRef.current;
      confirmSentRef.current = true;
      setConfirmSending(true);
      setModalError('');
      try {
        const res = await apiRef.current.confirmRequest(buildRootApprovalChallengeTriplet(challenge));
        if (modalSeqRef.current !== seq || !mountedRef.current) return;
        if (!res.ok) {
          refreshOnConflict(res.errorCode);
          const isInv = isRootApprovalChallengeInvalidatedError(res.errorCode, errorCodePrefix);
          if (isInv) {
            activeChallengeRef.current = null;
            setInvalidated(true);
          } else {
            confirmSentRef.current = false;
            setChecked(false);
          }
          setAcknowledged(false);
          setModalError(
            res.error ||
              (isInv ? copyRef.current.confirmFailedInvalidated : copyRef.current.confirmFailedRetryable),
          );
          return;
        }
        if (!res.data?.confirmed) {
          confirmSentRef.current = false;
          setChecked(false);
          setAcknowledged(false);
          setModalError(copyRef.current.confirmNotAcked);
          return;
        }
        setAcknowledged(true);
      } catch (err) {
        if (modalSeqRef.current !== seq || !mountedRef.current) return;
        const code = extractErrorCode(err);
        if (isRootApprovalChallengeInvalidatedError(code, errorCodePrefix)) {
          activeChallengeRef.current = null;
          setInvalidated(true);
        }
        refreshOnConflict(code);
        confirmSentRef.current = false;
        setChecked(false);
        setAcknowledged(false);
        setModalError(extractErrorMessage(err, copyRef.current.confirmFailedRetryable));
      } finally {
        if (modalSeqRef.current === seq && mountedRef.current) setConfirmSending(false);
      }
    },
    [acknowledged, action, challenge, confirmSending, errorCodePrefix, expired, invalidated, modalLoading, refreshOnConflict, submitting],
  );

  const canSubmit =
    action === 'revoke'
      ? canSubmitRootApprovalRevoke({
          hasChallenge: Boolean(challenge),
          invalidated,
          expired,
          countdownRemainingSec: remaining,
          submitting,
        })
      : action === 'request'
        ? canSubmitRootApprovalRequest({
            hasChallenge: Boolean(challenge),
            invalidated,
            expired,
            countdownRemainingSec: remaining,
            checkboxChecked: checked,
            confirmAcked: acknowledged,
            confirmSending,
            submitting,
          })
        : false;

  const submit = useCallback(async () => {
    if (!canSubmit || !action || !challenge) {
      return;
    }
    const activeAction = action;
    const seq = modalSeqRef.current;
    setSubmitting(true);
    setModalError('');
    try {
      const res = await apiRef.current.submitAction(
        activeAction,
        buildRootApprovalChallengeTriplet(challenge),
      );
      if (modalSeqRef.current !== seq || !mountedRef.current) {
        return;
      }
      if (!res.ok) {
        const isInv = isRootApprovalChallengeInvalidatedError(res.errorCode, errorCodePrefix);
        if (isInv) {
          activeChallengeRef.current = null;
          setInvalidated(true);
        }
        refreshOnConflict(res.errorCode);
        setSubmitting(false);
        const copy = copyRef.current;
        setModalError(
          res.error ||
            (activeAction === 'request'
              ? isInv
                ? copy.submitRequestInvalidated
                : copy.submitRequestFailed
              : isInv
                ? copy.submitRevokeInvalidated
                : copy.submitRevokeFailed),
        );
        return;
      }
      const next = res.data?.status ?? null;
      modalSeqRef.current += 1;
      if (next) {
        revisionRef.current += 1;
        applyStatusSnapshot(next);
        setStatusError('');
      }
      resetModalState();
      const copy = copyRef.current;
      if (activeAction === 'request') {
        onRequestSubmittedRef.current?.(next);
        if (next && next.state === 'PENDING') {
          setRevealSeq((prev) => prev + 1);
          notifyRef.current(copy.formatRequestSubmittedPending(next.pendingCode));
        } else if (next) {
          notifyRef.current(copy.requestSubmittedUpdated);
        } else {
          notifyRef.current(copy.requestSubmittedFallbackRefresh);
        }
      } else {
        await onRevokeSubmittedRef.current?.(next);
        notifyRef.current(copy.revokeSubmitted);
      }
    } catch (err) {
      if (modalSeqRef.current !== seq || !mountedRef.current) return;
      const code = extractErrorCode(err);
      if (isRootApprovalChallengeInvalidatedError(code, errorCodePrefix)) {
        activeChallengeRef.current = null;
        setInvalidated(true);
      }
      refreshOnConflict(code);
      setSubmitting(false);
      setModalError(
        extractErrorMessage(
          err,
          activeAction === 'request'
            ? copyRef.current.submitRequestFailed
            : copyRef.current.submitRevokeFailed,
        ),
      );
    }
  }, [action, applyStatusSnapshot, canSubmit, challenge, errorCodePrefix, refreshOnConflict, resetModalState]);

  const close = useCallback(async () => {
    if (submitting) {
      return;
    }
    const activeAction = action;
    const activeChallenge = challenge;
    const shouldCancel = Boolean(activeAction && activeChallenge && !invalidated && !expired);
    modalSeqRef.current += 1;
    resetModalState();
    if (shouldCancel && activeAction && activeChallenge) {
      await apiRef.current
        .cancelChallenge(activeAction, buildRootApprovalChallengeTriplet(activeChallenge))
        .catch(() => {});
    }
  }, [action, challenge, expired, invalidated, resetModalState, submitting]);

  const cancelPending = useCallback(async () => {
    if (mutationBusy || submitting) {
      return;
    }
    setMutationBusy(true);
    setStatusError('');
    try {
      const res = await apiRef.current.cancelPending();
      if (!mountedRef.current) {
        return;
      }
      if (!res.ok) {
        refreshOnConflict(res.errorCode);
        const msg = res.error || copyRef.current.cancelPendingFailed;
        setStatusError(msg);
        notifyRef.current(msg);
        return;
      }
      const next = res.data?.status ?? null;
      if (next) {
        revisionRef.current += 1;
        applyStatusSnapshot(next);
      }
      notifyRef.current(copyRef.current.cancelPendingSucceeded);
    } catch (err) {
      if (!mountedRef.current) return;
      refreshOnConflict(extractErrorCode(err));
      setStatusError(extractErrorMessage(err, copyRef.current.cancelPendingFailed));
    } finally {
      if (mountedRef.current) setMutationBusy(false);
    }
  }, [applyStatusSnapshot, mutationBusy, refreshOnConflict, submitting]);

  const copyCommand = useCallback(async (cmdOverride?: string, label?: string) => {
    const cleanCmd = (cmdOverride ?? statusRef.current?.sshApproveCommand ?? '').trim();
    const copy = copyRef.current;
    if (!cleanCmd) {
      notifyRef.current(copy.copyCommandEmpty(label));
      return;
    }
    const copied = await copyTextToClipboard(cleanCmd, { focusAnchor: bannerRef.current });
    if (copied) {
      notifyRef.current(copy.copyCommandCopied(label));
      return;
    }
    notifyRef.current(copy.copyCommandFallback(cleanCmd, label));
  }, []);

  const reset = useCallback(
    (next: RootApprovalStatus | null = null) => {
      fetchSeqRef.current += 1;
      inFlightSeqsRef.current.clear();
      revisionRef.current += 1;
      modalSeqRef.current += 1;
      lastHandledRevealSeqRef.current = 0;
      setRevealSeq(0);
      setBannerHighlighted(false);
      setSyncUiMode('idle');
      setStatusError('');
      setMutationBusy(false);
      resetModalState();
      applyStatusSnapshot(next);
    },
    [applyStatusSnapshot, resetModalState],
  );

  return {
    status,
    statusRef,
    revisionRef,
    pendingRemainingSec,
    syncUiMode,
    mutationBusy,
    statusError,
    action,
    triggerElementId,
    checked,
    acknowledged,
    modalLoading,
    confirmSending,
    submitting,
    invalidated,
    modalError,
    expired,
    remaining,
    canSubmit,
    ready: Boolean(challenge),
    bannerRef,
    bannerHighlighted,
    applyStatusSnapshot,
    reset,
    refresh,
    open,
    openAction,
    close,
    acknowledge,
    copyCommand,
    cancelPending,
    submit,
  };
}
