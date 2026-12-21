import { useCallback, useEffect, useRef, useState } from 'react';
import {
  HOST_PRIVILEGE_PENDING_CALIBRATION_INTERVAL_MS,
  HOST_PRIVILEGE_PENDING_FOCUS_COOLDOWN_MS,
  HOST_PRIVILEGE_REQUEST_COUNTDOWN_SEC,
  HOST_PRIVILEGE_REVOKE_COUNTDOWN_SEC,
  buildHostPrivilegeChallengeTriplet,
  canSubmitHostPrivilegeRequest,
  canSubmitHostPrivilegeRevoke,
  computeChallengeRemainingSec,
  computeHostPrivilegePendingDeadlineMs,
  computeHostPrivilegePendingRemainingSec,
  computeScrollTargetTop,
  normalizeDockerHostPrivilegeChallenge,
  prefersReducedMotion,
  type DockerHostPrivilegeChallenge,
} from '../lib/pluginWorkbenches';
import {
  extractApiErrorCode,
  formatDeveloperModeExpiry,
  isDeveloperModeChallengeInvalidatedError,
  isDeveloperModeStateConflict,
  normalizeDeveloperModePayload,
  type DeveloperModeState,
  type DeveloperModeStatus,
} from '../lib/developerModeState';
import { HyperGlassCheckbox } from './HyperGlassCheckbox';
import { useToast } from './NotificationCenterProvider';

type Action = 'request' | 'revoke';
type SyncReason = 'initial' | 'manual' | 'silent' | 'expiry' | 'conflict';
type SyncUiMode = 'idle' | 'initial' | 'manual' | 'expiry';

interface RefreshOptions {
  reason?: SyncReason;
  signal?: AbortSignal;
}

interface Response {
  developerMode?: unknown;
  challenge?: DockerHostPrivilegeChallenge;
  confirmed?: boolean;
}

type Request = (path: string, payload?: object, signal?: AbortSignal) => Promise<Response>;

export function useInstallDeveloperMode(request: Request) {
  const [status, setStatus] = useState<DeveloperModeStatus | null>(null);
  const statusRef = useRef<DeveloperModeStatus | null>(status);
  statusRef.current = status;

  const [pendingDeadlineMs, setPendingDeadlineMs] = useState<number | null>(null);
  const [pendingRemainingSec, setPendingRemainingSec] = useState(0);
  const [syncUiMode, setSyncUiMode] = useState<SyncUiMode>('idle');
  const [mutationBusy, setMutationBusy] = useState(false);
  const [statusError, setStatusError] = useState('');

  const [action, setAction] = useState<Action | null>(null);
  const [challenge, setChallenge] = useState<DockerHostPrivilegeChallenge | null>(null);
  const [receivedAt, setReceivedAt] = useState(0);
  const [now, setNow] = useState(0);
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
  const lastSyncAtRef = useRef(0);
  const expiredSyncCodeRef = useRef<string | null>(null);
  const modalSeqRef = useRef(0);
  const confirmSentRef = useRef(false);
  const mountedRef = useRef(true);
  const requestRef = useRef(request);
  requestRef.current = request;
  const activeChallengeRef = useRef<{
    action: Action;
    challenge: DockerHostPrivilegeChallenge;
    expiresAtMs: number;
  } | null>(null);
  const toast = useToast();

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      fetchSeqRef.current += 1;
      modalSeqRef.current += 1;
      const active = activeChallengeRef.current;
      activeChallengeRef.current = null;
      if (active && Date.now() < active.expiresAtMs) {
        void requestRef
          .current(
            `developer-mode/${active.action}/cancel`,
            buildHostPrivilegeChallengeTriplet(active.challenge),
          )
          .catch(() => {});
      }
    };
  }, []);

  const applyStatusSnapshot = useCallback(
    (next: DeveloperModeStatus | null, receivedAtMs = Date.now()) => {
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
        const deadlineMs = computeHostPrivilegePendingDeadlineMs(next, receivedAtMs);
        setPendingDeadlineMs(deadlineMs);
        setPendingRemainingSec(
          computeHostPrivilegePendingRemainingSec(receivedAtMs, deadlineMs),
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
    setChallenge(null);
    setReceivedAt(0);
    setNow(0);
    setChecked(false);
    setAcknowledged(false);
    setModalLoading(false);
    setConfirmSending(false);
    setSubmitting(false);
    setInvalidated(false);
    setModalError('');
  }, []);

  const refresh = useCallback(
    async (optsOrSignal?: AbortSignal | RefreshOptions): Promise<DeveloperModeState | null> => {
      const isSignal =
        typeof AbortSignal !== 'undefined' && optsOrSignal instanceof AbortSignal;
      const options: RefreshOptions | undefined = isSignal
        ? undefined
        : (optsOrSignal as RefreshOptions | undefined);
      const reason: SyncReason = isSignal ? 'initial' : options?.reason ?? 'silent';
      const signal: AbortSignal | undefined = isSignal
        ? (optsOrSignal as AbortSignal)
        : options?.signal;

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
        const result = await request('developer-mode', undefined, signal);
        const next = normalizeDeveloperModePayload(result.developerMode);
        if (!next) {
          throw new Error('无法读取开发者模式状态。');
        }
        if (
          !mountedRef.current ||
          signal?.aborted ||
          seq !== fetchSeqRef.current ||
          rev !== revisionRef.current
        ) {
          return null;
        }
        revisionRef.current += 1;
        applyStatusSnapshot(next);
        setStatusError('');

        if (reason === 'conflict') {
          // Keep the conflict error visible while updating authoritative status.
        } else if (prevState === 'PENDING' && next.state === 'ENABLED') {
          toast('检测到开发者模式已通过 root SSH 批准开启。');
        } else if (prevState === 'PENDING' && next.state === 'DISABLED') {
          if (reason === 'expiry') {
            toast('开发者模式 SSH 授权码已过期，当前保持关闭状态。');
          } else if (reason === 'silent') {
            toast('开发者模式待审批申请已过期或取消，当前保持关闭状态。');
          } else if (reason === 'manual') {
            toast('当前没有待审批的开发者模式申请，保持关闭状态。');
          }
        } else if (reason === 'manual' && next.state === 'PENDING') {
          toast(`已刷新状态，当前仍等待 root SSH 批准（剩余有效期 ${next.pendingRemainingSec} 秒）。`);
        }
        return next.state;
      } catch (err) {
        if (
          !mountedRef.current ||
          signal?.aborted ||
          seq !== fetchSeqRef.current
        ) {
          return null;
        }
        const message = err instanceof Error ? err.message : '读取授权状态失败';
        if (reason === 'initial' || reason === 'manual') {
          if (reason === 'initial' && !statusRef.current) {
            applyStatusSnapshot(null);
          }
          setStatusError(message);
          if (reason === 'manual') {
            toast(message);
          }
        }
        return null;
      } finally {
        inFlightSeqsRef.current.delete(seq);
        if (mountedRef.current && seq === fetchSeqRef.current) {
          setSyncUiMode('idle');
        }
      }
    },
    [applyStatusSnapshot, request, toast],
  );

  useEffect(() => {
    const controller = new AbortController();
    void refresh({ reason: 'initial', signal: controller.signal });
    return () => controller.abort();
  }, [refresh]);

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
      const nextSec = computeHostPrivilegePendingRemainingSec(Date.now(), deadlineMs);
      setPendingRemainingSec((prev) => (prev === nextSec ? prev : nextSec));
      if (nextSec <= 0) {
        if (timerId !== null) {
          window.clearInterval(timerId);
          timerId = null;
        }
        if (expiredSyncCodeRef.current !== activeCode) {
          expiredSyncCodeRef.current = activeCode;
          void refresh({ reason: 'expiry' });
        }
      }
    };
    syncCountdown();
    if (computeHostPrivilegePendingRemainingSec(Date.now(), deadlineMs) > 0) {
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
      void refresh({ reason: 'silent' });
    };
    const intervalId = window.setInterval(
      () => maybeCalibrate(HOST_PRIVILEGE_PENDING_CALIBRATION_INTERVAL_MS - 1000),
      HOST_PRIVILEGE_PENDING_CALIBRATION_INTERVAL_MS,
    );
    const handleVisibilityOrFocus = () => {
      maybeCalibrate(HOST_PRIVILEGE_PENDING_FOCUS_COOLDOWN_MS);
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

  // Smooth scroll + focus({ preventScroll: true }) + 1.2s arrival highlight inside .hg-modal-body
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
        // Do not fall back to parameterless focus(), which may cause an abrupt jump.
      }
      const reducedMotion = prefersReducedMotion();
      const behavior: ScrollBehavior = reducedMotion ? 'auto' : 'smooth';
      const scrollContainer = bannerEl.closest<HTMLElement>('.hg-modal-body');
      if (scrollContainer) {
        const targetTop = computeScrollTargetTop({
          elementTop: bannerEl.getBoundingClientRect().top,
          containerTop: scrollContainer.getBoundingClientRect().top,
          currentScrollTop: scrollContainer.scrollTop,
          stickyHeaderHeight: 0,
          gapPx: 12,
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
  }, [action, revealSeq, status?.state]);

  const delay = challenge
    ? Math.max(
        challenge.minDelaySec,
        action === 'request'
          ? HOST_PRIVILEGE_REQUEST_COUNTDOWN_SEC
          : HOST_PRIVILEGE_REVOKE_COUNTDOWN_SEC,
      )
    : 0;
  const remaining = challenge ? computeChallengeRemainingSec(now, receivedAt + delay * 1000) : 0;
  const expired = Boolean(challenge && now >= receivedAt + challenge.ttlSec * 1000);

  useEffect(() => {
    if (!action || !challenge || invalidated || expired) {
      return undefined;
    }
    const timer = window.setInterval(() => setNow(Date.now()), 250);
    return () => window.clearInterval(timer);
  }, [action, challenge, expired, invalidated]);

  const open = async () => {
    const current = statusRef.current;
    if (mutationBusy || submitting || modalLoading || !current || current.state === 'PENDING') {
      return;
    }
    const nextAction: Action = current.state === 'ENABLED' ? 'revoke' : 'request';
    const seq = ++modalSeqRef.current;
    confirmSentRef.current = false;
    activeChallengeRef.current = null;
    setAction(nextAction);
    setChallenge(null);
    setReceivedAt(0);
    setNow(0);
    setChecked(false);
    setAcknowledged(false);
    setConfirmSending(false);
    setSubmitting(false);
    setInvalidated(false);
    setModalError('');
    setModalLoading(true);
    try {
      const result = await request(`developer-mode/${nextAction}/init`, {});
      const next = normalizeDockerHostPrivilegeChallenge(result.challenge, nextAction);
      if (modalSeqRef.current !== seq || !mountedRef.current) {
        if (next) {
          void request(
            `developer-mode/${nextAction}/cancel`,
            buildHostPrivilegeChallengeTriplet(next),
          ).catch(() => {});
        }
        return;
      }
      if (!next) {
        throw new Error('无法取得授权凭证，请关闭弹窗后重试。');
      }
      const start = Date.now();
      activeChallengeRef.current = {
        action: nextAction,
        challenge: next,
        expiresAtMs: start + next.ttlSec * 1000,
      };
      setReceivedAt(start);
      setNow(start);
      setChallenge(next);
    } catch (err) {
      if (modalSeqRef.current !== seq || !mountedRef.current) {
        return;
      }
      const code = extractApiErrorCode(err);
      activeChallengeRef.current = null;
      setInvalidated(true);
      if (isDeveloperModeStateConflict(code)) {
        void refresh({ reason: 'conflict' });
      }
      setModalError(err instanceof Error ? err.message : '发起授权失败');
    } finally {
      if (modalSeqRef.current === seq && mountedRef.current) {
        setModalLoading(false);
      }
    }
  };

  const acknowledge = async (value: boolean) => {
    setChecked(value);
    if (
      action !== 'request' ||
      !value ||
      acknowledged ||
      confirmSentRef.current ||
      !challenge ||
      invalidated ||
      expired ||
      confirmSending ||
      submitting
    ) {
      return;
    }
    const seq = modalSeqRef.current;
    confirmSentRef.current = true;
    setConfirmSending(true);
    setModalError('');
    try {
      const result = await request('developer-mode/request/confirm', {
        ...buildHostPrivilegeChallengeTriplet(challenge),
        confirmed: true,
      });
      if (modalSeqRef.current !== seq || !mountedRef.current) {
        return;
      }
      if (!result.confirmed) {
        throw new Error('服务端未确认风险提示，请重新勾选。');
      }
      setAcknowledged(true);
    } catch (err) {
      if (modalSeqRef.current !== seq || !mountedRef.current) {
        return;
      }
      const code = extractApiErrorCode(err);
      const isInv = isDeveloperModeChallengeInvalidatedError(code);
      if (isInv) {
        activeChallengeRef.current = null;
        setInvalidated(true);
      }
      if (isDeveloperModeStateConflict(code)) {
        void refresh({ reason: 'conflict' });
      }
      confirmSentRef.current = false;
      setChecked(false);
      setModalError(err instanceof Error ? err.message : '确认风险提示失败');
    } finally {
      if (modalSeqRef.current === seq && mountedRef.current) {
        setConfirmSending(false);
      }
    }
  };

  const canSubmit =
    action === 'revoke'
      ? canSubmitHostPrivilegeRevoke({
          hasChallenge: Boolean(challenge),
          invalidated,
          expired,
          countdownRemainingSec: remaining,
          submitting,
        })
      : action === 'request'
        ? canSubmitHostPrivilegeRequest({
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

  const submit = async () => {
    if (!canSubmit || !action || !challenge) {
      return;
    }
    const activeAction = action;
    const seq = modalSeqRef.current;
    setSubmitting(true);
    setModalError('');
    try {
      const result = await request(
        `developer-mode/${activeAction}`,
        buildHostPrivilegeChallengeTriplet(challenge),
      );
      if (modalSeqRef.current !== seq || !mountedRef.current) {
        return;
      }
      const next = normalizeDeveloperModePayload(result.developerMode);
      if (!next) {
        throw new Error('无法读取更新后的授权状态。');
      }
      modalSeqRef.current += 1;
      revisionRef.current += 1;
      applyStatusSnapshot(next);
      setStatusError('');
      resetModalState();
      if (activeAction === 'request' && next.state === 'PENDING') {
        setRevealSeq((prev) => prev + 1);
        toast(
          next.pendingCode
            ? `已生成一次性授权码 ${next.pendingCode}（10 分钟内有效），请在下方高亮栏复制 SSH 命令完成授权。`
            : '已提交开发者模式申请，请在下方高亮栏复制 SSH 命令完成授权。',
        );
      } else if (activeAction === 'revoke') {
        toast('已关闭开发者模式。');
      }
    } catch (err) {
      if (modalSeqRef.current !== seq || !mountedRef.current) {
        return;
      }
      const code = extractApiErrorCode(err);
      const isInv = isDeveloperModeChallengeInvalidatedError(code);
      if (isInv) {
        activeChallengeRef.current = null;
        setInvalidated(true);
      }
      if (isDeveloperModeStateConflict(code)) {
        void refresh({ reason: 'conflict' });
      }
      setSubmitting(false);
      setModalError(err instanceof Error ? err.message : '更新授权状态失败');
    }
  };

  const close = async () => {
    if (submitting) {
      return;
    }
    const activeAction = action;
    const activeChallenge = challenge;
    const shouldCancel = Boolean(activeAction && activeChallenge && !invalidated && !expired);
    modalSeqRef.current += 1;
    resetModalState();
    if (shouldCancel && activeAction && activeChallenge) {
      await request(
        `developer-mode/${activeAction}/cancel`,
        buildHostPrivilegeChallengeTriplet(activeChallenge),
      ).catch(() => {});
    }
  };

  const cancelPending = async () => {
    if (mutationBusy || submitting) {
      return;
    }
    setMutationBusy(true);
    setStatusError('');
    try {
      const result = await request('developer-mode/pending/cancel', {});
      const next = normalizeDeveloperModePayload(result.developerMode);
      if (!next) {
        throw new Error('无法读取更新后的授权状态。');
      }
      if (!mountedRef.current) {
        return;
      }
      revisionRef.current += 1;
      applyStatusSnapshot(next);
      toast('已取消开发者模式申请。');
    } catch (err) {
      if (!mountedRef.current) {
        return;
      }
      const code = extractApiErrorCode(err);
      if (isDeveloperModeStateConflict(code)) {
        void refresh({ reason: 'conflict' });
      }
      setStatusError(err instanceof Error ? err.message : '取消申请失败');
    } finally {
      if (mountedRef.current) {
        setMutationBusy(false);
      }
    }
  };

  const copyCommand = async () => {
    const cleanCmd = (statusRef.current?.sshApproveCommand ?? '').trim();
    if (!cleanCmd) {
      toast('当前没有可复制的 SSH 授权命令，请先刷新状态。');
      return;
    }
    let copied = false;
    try {
      if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(cleanCmd);
        copied = true;
      }
    } catch {
      copied = false;
    }
    if (!copied && typeof document !== 'undefined' && document.body) {
      const rootNode = bannerRef.current?.getRootNode?.() as
        | (Document | ShadowRoot)
        | undefined;
      const prevFocused =
        ((rootNode && 'activeElement' in rootNode ? rootNode.activeElement : null) ??
          document.activeElement) as HTMLElement | null;
      const textarea = document.createElement('textarea');
      textarea.value = cleanCmd;
      textarea.setAttribute('readonly', '');
      textarea.style.position = 'fixed';
      textarea.style.top = '-9999px';
      textarea.style.left = '-9999px';
      textarea.style.opacity = '0';
      try {
        document.body.appendChild(textarea);
        textarea.select();
        textarea.setSelectionRange?.(0, cleanCmd.length);
        copied = typeof document.execCommand === 'function' && document.execCommand('copy');
      } catch {
        copied = false;
      } finally {
        if (textarea.parentNode) {
          textarea.parentNode.removeChild(textarea);
        }
        if (prevFocused && prevFocused.isConnected && typeof prevFocused.focus === 'function') {
          try {
            prevFocused.focus({ preventScroll: true });
          } catch {
            // Ignore focus restoration errors
          }
        }
      }
    }
    if (copied) {
      toast('已复制 SSH 授权命令，请在 root SSH 终端执行。');
      return;
    }
    toast(`请手动复制 SSH 授权命令：${cleanCmd}`);
  };

  return {
    status,
    pendingRemainingSec,
    syncUiMode,
    mutationBusy,
    statusError,
    action,
    checked,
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
    refresh,
    open,
    close,
    acknowledge,
    copyCommand,
    cancelPending,
    submit,
  };
}

type Mode = ReturnType<typeof useInstallDeveloperMode>;

export function DeveloperModeControl({ mode, disabled }: { mode: Mode; disabled: boolean }) {
  const state = mode.status?.state;
  const enabled = state === 'ENABLED';
  const busy = disabled || mode.mutationBusy;
  const refreshingManual = mode.syncUiMode === 'manual';
  const initialLoading = !state && mode.syncUiMode === 'initial';

  return (
    <>
      <label className="hg-ups-switch-label" htmlFor="install-developer-mode-switch">
        <span className="hg-ups-switch-copy">
          <span className="hg-ups-switch-title">开发者模式</span>
          <span className="hg-ups-switch-note">
            {enabled
              ? '已开启，可手动安装第三方插件，也可添加或启用软件源。'
              : state === 'PENDING'
                ? '等待 NAS 机主通过 root SSH 授权。'
                : state === 'DISABLED'
                  ? '已关闭，手动安装仅接受本仓库签名的插件包。'
                  : initialLoading
                    ? '正在读取授权状态…'
                    : '授权状态暂不可用。'}
          </span>
        </span>
        <span className="hg-ups-switch-control">
          <input
            id="install-developer-mode-switch"
            type="checkbox"
            role="switch"
            aria-label="开发者模式"
            className="hg-ups-checkbox"
            checked={enabled}
            disabled={busy || !state || state === 'PENDING'}
            onChange={() => void mode.open()}
          />
          <span className="hg-ups-slider" aria-hidden="true" />
        </span>
      </label>

      {state === 'PENDING' && mode.status && (
        <div
          id="install-developer-mode-banner"
          ref={mode.bannerRef}
          tabIndex={-1}
          role="status"
          data-testid="hub-developer-mode-banner"
          className={`hg-modal-warn-box hg-dev-mode-banner${mode.bannerHighlighted ? ' is-attention-highlight' : ''}`}
        >
          <div className="hg-dev-mode-banner-head">
            <span className="hg-dm-status-pill hg-pill-warn">等待 root SSH 带外授权</span>
            <span>
              授权验证码：
              <code
                className="hg-tabular-nums hg-host-priv-code-chip"
                data-testid="hub-developer-mode-pending-code"
              >
                {mode.status.pendingCode}
              </code>
              <span
                className="hg-tabular-nums"
                data-testid="hub-developer-mode-pending-countdown"
              >
                {mode.pendingRemainingSec > 0
                  ? ` · 剩余有效期 ${mode.pendingRemainingSec} 秒`
                  : mode.syncUiMode === 'expiry' || mode.syncUiMode === 'manual'
                    ? ' · 授权码已到期，正在同步状态…'
                    : ' · 授权码可能已过期，请刷新状态或重新申请'}
              </span>
            </span>
          </div>
          <div className="hg-dev-mode-banner-note">
            请在 NAS 的 root SSH 终端执行：
            <code className="hg-tabular-nums hg-host-priv-cmd-code">
              {mode.status.sshApproveCommand}
            </code>
          </div>
          <div className="hg-wb-actions">
            <button
              type="button"
              className="hg-btn hg-btn-sm"
              disabled={busy}
              onClick={() => void mode.copyCommand()}
              data-testid="hub-developer-mode-copy-cmd-btn"
            >
              复制 SSH 命令
            </button>
            <button
              id="install-developer-mode-refresh"
              type="button"
              className="hg-btn hg-btn-sm"
              disabled={refreshingManual || busy}
              onClick={() => void mode.refresh({ reason: 'manual' })}
              data-testid="hub-developer-mode-refresh-btn"
            >
              {refreshingManual ? '刷新中…' : '刷新状态'}
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-sm"
              disabled={busy}
              onClick={() => void mode.cancelPending()}
              data-testid="hub-developer-mode-cancel-btn"
            >
              取消申请
            </button>
          </div>
        </div>
      )}

      {state === 'ENABLED' && mode.status && (
        <div
          role="status"
          data-testid="hub-developer-mode-enabled-banner"
          className="hg-modal-danger-box hg-dev-mode-banner"
        >
          <div className="hg-dev-mode-banner-head">
            <span className="hg-dm-status-pill hg-pill-danger">开发者模式已开启</span>
            <span>{`已通过 root SSH 批准开启 · ${formatDeveloperModeExpiry(mode.status)}`}</span>
          </div>
          <div className="hg-dev-mode-banner-note">
            关闭后仅阻止手动安装第三方插件、添加源或重新启用已停用源，不会影响已安装插件和已启用软件源继续使用。
          </div>
        </div>
      )}

      {!mode.action && mode.statusError && (
        <div role="alert" className="hg-manual-install-body">
          <p className="hg-install-error">{mode.statusError}</p>
          {state !== 'PENDING' && (
            <button
              type="button"
              className="hg-btn hg-btn-sm"
              disabled={refreshingManual || busy}
              onClick={() => void mode.refresh({ reason: 'manual' })}
            >
              {refreshingManual ? '刷新中…' : '刷新状态'}
            </button>
          )}
        </div>
      )}
    </>
  );
}

export function DeveloperModeWarning({ mode }: { mode: Mode }) {
  const showError = Boolean(mode.modalError || mode.invalidated || mode.expired);
  return (
    <div className="hg-manual-install-body">
      {mode.action === 'request' ? (
        <>
          <div className="hg-modal-danger-box" role="alert">
            <div style={{ fontWeight: 600, marginBottom: 4 }}>高风险操作提醒</div>
            <div>
              第三方插件可能读取或修改 NAS 上的文件和系统配置，其注册的系统服务也可能以 root 权限运行。未签名包无法验证发布者身份，请务必确认安装包与软件源均来自你信任的发布者。
            </div>
          </div>
          <div className="hg-modal-info-box" style={{ lineHeight: 1.6 }}>
            <div>
              <strong>开启后会发生什么：</strong>
              <span>
                允许在手动安装中上传第三方签名或未签名插件包（含同格式 .zip 开发包），并在「自定义源」中添加第三方 HTTPS 软件源或重新启用已停用的源。
              </span>
            </div>
            <div style={{ marginTop: 8 }}>
              <strong>仍保留的保护与生效方式：</strong>
              <span>
                已签名插件升级或重装仍须使用同一签名；新旧版本均未签名时每次覆盖仍需再次确认；卸载后重新安装可更换签名。本次点击确认后仅进入等待批准状态，还需在 10 分钟内通过 root SSH 执行授权命令才会正式开启。
              </span>
            </div>
          </div>
          <div className="hg-modal-info-box">
            <HyperGlassCheckbox
              id="install-developer-mode-ack"
              checked={mode.checked}
              disabled={
                mode.modalLoading ||
                !mode.ready ||
                mode.invalidated ||
                mode.expired ||
                mode.confirmSending ||
                mode.submitting
              }
              onChange={(value) => void mode.acknowledge(value)}
              label="我已了解安装第三方及未签名插件的风险，并愿意承担后果。"
            />
          </div>
        </>
      ) : (
        <div className="hg-modal-info-box" style={{ lineHeight: 1.6 }}>
          <div>
            <strong>关闭开发者模式后：</strong>
          </div>
          <ul style={{ margin: '6px 0 0 18px', padding: 0 }}>
            <li>手动安装将仅接受本仓库签名的插件包；</li>
            <li>已安装的插件和已启用的软件源可以继续使用；</li>
            <li>添加新软件源或重新启用已停用的源时，需重新申请并通过 root SSH 批准开启。</li>
          </ul>
        </div>
      )}
      {showError && (
        <div
          className="hg-modal-danger-box"
          role="alert"
          data-testid="hub-developer-mode-modal-error"
        >
          {mode.modalError || '本次确认凭证已失效或过期，请关闭弹窗后重新打开再试。'}
        </div>
      )}
    </div>
  );
}
