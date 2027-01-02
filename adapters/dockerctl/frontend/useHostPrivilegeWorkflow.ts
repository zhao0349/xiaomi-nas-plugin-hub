import type React from 'react';
import { useCallback, useEffect, useRef, useState } from 'react';
import { copyTextToClipboard } from '../../../frontend/src/lib/clipboard';
import {
  computeScrollTargetTop,
  prefersReducedMotion,
} from '../../../frontend/src/lib/pickerState';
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
  normalizeDockerHostPrivilegeChallenge,
} from '../../../frontend/src/lib/hostPrivilegeChallenge';
import {
  isHostPrivilegeChallengeInvalidatedError,
  isHostPrivilegeStateConflict,
  normalizeDockerHostPrivilegePayload,
  type DockerHostPrivilegeStatus,
} from './hostPrivilegeModel';
import {
  formatBackendUnavailableMessage,
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../../../frontend/src/lib/workbenchClient';
import {
  createClosedRequestModalState,
  createClosedRevokeModalState,
  formatHostPrivilegeSyncNotice,
  type HostPrivConfirmState,
  type HostPrivRequestModalState,
  type HostPrivRevokeModalState,
  type HostPrivSyncReason,
  type HostPrivSyncUiMode,
} from './hostPrivilegeModalState';
import { HOST_PRIVILEGE_ENDPOINTS } from './model';

export interface UseHostPrivilegeWorkflowOptions {
  initialHostPrivilege: DockerHostPrivilegeStatus | null;
  hostPrivilegeRevisionRef: React.RefObject<number>;
  mutationBusy: boolean;
  setMutationBusy: React.Dispatch<React.SetStateAction<boolean>>;
  setStatusNotice: (notice: string | null) => void;
  fetchLiveOverviewRef: React.RefObject<
    (opts?: { clearNoticeOnSuccess?: boolean }) => Promise<boolean>
  >;
}

export function useHostPrivilegeWorkflow({
  initialHostPrivilege,
  hostPrivilegeRevisionRef,
  mutationBusy,
  setMutationBusy,
  setStatusNotice,
  fetchLiveOverviewRef,
}: UseHostPrivilegeWorkflowOptions) {
  const [hostPrivilege, setHostPrivilege] = useState<DockerHostPrivilegeStatus | null>(
    () => initialHostPrivilege,
  );
  const hostPrivilegeRef = useRef<DockerHostPrivilegeStatus | null>(hostPrivilege);
  hostPrivilegeRef.current = hostPrivilege;
  const [hostPrivPendingDeadlineMs, setHostPrivPendingDeadlineMs] = useState<number | null>(() =>
    computeHostPrivilegePendingDeadlineMs(initialHostPrivilege, Date.now()),
  );
  const [hostPrivPendingRemainingSec, setHostPrivPendingRemainingSec] = useState<number>(() => {
    const nowMs = Date.now();
    return computeHostPrivilegePendingRemainingSec(
      nowMs,
      computeHostPrivilegePendingDeadlineMs(initialHostPrivilege, nowMs),
    );
  });
  const [hostPrivSyncUiMode, setHostPrivSyncUiMode] = useState<HostPrivSyncUiMode>('idle');
  const hostPrivInFlightSeqsRef = useRef<Set<number>>(new Set());
  const hostPrivFetchSeqRef = useRef(0);
  const hostPrivLastSyncAtRef = useRef<number>(Date.now());
  const hostPrivExpiredSyncCodeRef = useRef<string | null>(null);

  const applyHostPrivilegeSnapshot = useCallback(
    (nextHp: DockerHostPrivilegeStatus | null, receivedAtMs = Date.now()) => {
      hostPrivLastSyncAtRef.current = receivedAtMs;
      hostPrivilegeRef.current = nextHp;
      setHostPrivilege(nextHp);
      if (nextHp && nextHp.state === 'PENDING') {
        if (
          hostPrivExpiredSyncCodeRef.current &&
          hostPrivExpiredSyncCodeRef.current !== nextHp.pendingCode
        ) {
          hostPrivExpiredSyncCodeRef.current = null;
        }
        const deadlineMs = computeHostPrivilegePendingDeadlineMs(nextHp, receivedAtMs);
        setHostPrivPendingDeadlineMs(deadlineMs);
        setHostPrivPendingRemainingSec(
          computeHostPrivilegePendingRemainingSec(receivedAtMs, deadlineMs),
        );
      } else {
        hostPrivExpiredSyncCodeRef.current = null;
        setHostPrivPendingDeadlineMs(null);
        setHostPrivPendingRemainingSec(0);
      }
    },
    [],
  );

  useEffect(() => () => {
    hostPrivFetchSeqRef.current += 1;
  }, []);

  const [hostPrivPanelOpen, setHostPrivPanelOpen] = useState(false);
  const hostPrivBannerRef = useRef<HTMLDivElement | null>(null);
  const lastHandledRevealSeqRef = useRef(0);
  const [hostPrivRevealSeq, setHostPrivRevealSeq] = useState(0);
  const [hostPrivBannerHighlighted, setHostPrivBannerHighlighted] = useState(false);
  const [hostPrivRequestModal, setHostPrivRequestModal] = useState<HostPrivRequestModalState>(() =>
    createClosedRequestModalState(),
  );
  const [hostPrivRevokeModal, setHostPrivRevokeModal] = useState<HostPrivRevokeModalState>(() =>
    createClosedRevokeModalState(),
  );
  const hpRequestSeqRef = useRef(0);
  const hpRevokeSeqRef = useRef(0);
  const requestConfirmSentRef = useRef(false);
  const [hostPrivConfirm, setHostPrivConfirm] = useState<HostPrivConfirmState | null>(null);

  const handleCloseHostPrivConfirmModal = () => {
    if (!mutationBusy) {
      setHostPrivConfirm(null);
    }
  };

  const fetchHostPrivilegeStatus = useCallback(
    async (opts?: {
      signal?: AbortSignal;
      clearNoticeOnSuccess?: boolean;
      reason?: HostPrivSyncReason;
    }): Promise<DockerHostPrivilegeStatus | null> => {
      const reason: HostPrivSyncReason = opts?.reason ?? 'silent';
      if (typeof window === 'undefined') {
        return null;
      }
      if (reason === 'silent' && hostPrivInFlightSeqsRef.current.size > 0) {
        return null;
      }
      const ctx = resolveWorkbenchRuntimeContext('dockerctl');
      if (!ctx) {
        if (reason === 'manual') {
          setStatusNotice(formatBackendUnavailableMessage('刷新宿主级权限状态'));
        }
        return null;
      }
      const seq = ++hostPrivFetchSeqRef.current;
      const hpRev = hostPrivilegeRevisionRef.current;
      const prevState = hostPrivilegeRef.current?.state ?? null;
      hostPrivInFlightSeqsRef.current.add(seq);
      if (reason === 'manual' || reason === 'expiry') {
        setHostPrivSyncUiMode(reason);
      }
      try {
        const res = await workbenchApiGet<{ ok?: boolean; hostPrivilege?: unknown }>(
          ctx,
          HOST_PRIVILEGE_ENDPOINTS.status,
          { timeoutMs: 5000, signal: opts?.signal },
        );
        if (
          opts?.signal?.aborted ||
          seq !== hostPrivFetchSeqRef.current ||
          hpRev !== hostPrivilegeRevisionRef.current
        ) {
          return null;
        }
        if (!res.ok || !res.data) {
          if (reason === 'manual') {
            setStatusNotice(
              res.timedOut
                ? '刷新宿主级权限状态超时，请稍后重试'
                : res.error || `刷新宿主级权限状态失败 (${res.status || '异常'})`,
            );
          }
          return null;
        }
        const nextHp = normalizeDockerHostPrivilegePayload(res.data.hostPrivilege);
        if (!nextHp) {
          if (reason === 'manual') {
            setStatusNotice('刷新宿主级权限状态返回格式异常');
          }
          return null;
        }
        hostPrivilegeRevisionRef.current += 1;
        applyHostPrivilegeSnapshot(nextHp);

        if (prevState !== nextHp.state && (prevState === 'ENABLED' || nextHp.state === 'ENABLED')) {
          void fetchLiveOverviewRef.current({ clearNoticeOnSuccess: false });
        }

        const syncNotice = formatHostPrivilegeSyncNotice({ reason, prevState, nextHp });
        if (typeof syncNotice === 'string') {
          setStatusNotice(syncNotice);
        } else if (syncNotice === null && opts?.clearNoticeOnSuccess !== false) {
          setStatusNotice(null);
        }
        return nextHp;
      } finally {
        hostPrivInFlightSeqsRef.current.delete(seq);
        if (seq === hostPrivFetchSeqRef.current) {
          setHostPrivSyncUiMode('idle');
        }
      }
    },
    [applyHostPrivilegeSnapshot, fetchLiveOverviewRef, hostPrivilegeRevisionRef, setStatusNotice],
  );

  const handleCopySshCommand = async (cmdText: string, label: string) => {
    const cleanCmd = cmdText.trim();
    if (!cleanCmd) {
      setStatusNotice(`当前没有可复制的${label}，请先刷新状态`);
      return;
    }
    const copied = await copyTextToClipboard(cleanCmd, { focusAnchor: hostPrivBannerRef.current });
    if (copied) {
      setStatusNotice(`已复制${label}到剪贴板，请在 root SSH 终端执行`);
      return;
    }
    setStatusNotice(`请手动复制${label}：${cleanCmd}`);
  };

  // Drive live 3s / 1s confirmation countdown and 300s challenge expiry independently per open dialog
  useEffect(() => {
    if (
      typeof window === 'undefined' ||
      !hostPrivRequestModal.open ||
      hostPrivRequestModal.loading ||
      !hostPrivRequestModal.challenge ||
      hostPrivRequestModal.invalidated ||
      hostPrivRequestModal.expired
    ) {
      return undefined;
    }
    const { countdownEndMs, expireAtMs } = hostPrivRequestModal;
    const syncTick = () => {
      const nowMs = Date.now();
      const nextCountdown = computeChallengeRemainingSec(nowMs, countdownEndMs);
      const nextExpired = nowMs >= expireAtMs;
      setHostPrivRequestModal((prev) => {
        if (!prev.open || prev.invalidated || prev.expired) {
          return prev;
        }
        if (nextExpired) {
          return {
            ...prev,
            expired: true,
            countdownRemainingSec: 0,
            error:
              prev.error ??
              '本次申请确认已超过 300 秒有效期，请求已自动作废，请关闭弹窗后重新发起申请。',
          };
        }
        if (prev.countdownRemainingSec === nextCountdown) {
          return prev;
        }
        return { ...prev, countdownRemainingSec: nextCountdown };
      });
    };
    syncTick();
    const timerId = window.setInterval(syncTick, 200);
    return () => window.clearInterval(timerId);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing host-privilege request modal countdown effect deps; defer auth/security semantics to dedicated review.
  }, [
    hostPrivRequestModal.open,
    hostPrivRequestModal.loading,
    hostPrivRequestModal.challenge,
    hostPrivRequestModal.countdownEndMs,
    hostPrivRequestModal.expireAtMs,
    hostPrivRequestModal.invalidated,
    hostPrivRequestModal.expired,
  ]);

  useEffect(() => {
    if (
      typeof window === 'undefined' ||
      !hostPrivRevokeModal.open ||
      hostPrivRevokeModal.loading ||
      !hostPrivRevokeModal.challenge ||
      hostPrivRevokeModal.invalidated ||
      hostPrivRevokeModal.expired
    ) {
      return undefined;
    }
    const { countdownEndMs, expireAtMs } = hostPrivRevokeModal;
    const syncTick = () => {
      const nowMs = Date.now();
      const nextCountdown = computeChallengeRemainingSec(nowMs, countdownEndMs);
      const nextExpired = nowMs >= expireAtMs;
      setHostPrivRevokeModal((prev) => {
        if (!prev.open || prev.invalidated || prev.expired) {
          return prev;
        }
        if (nextExpired) {
          return {
            ...prev,
            expired: true,
            countdownRemainingSec: 0,
            error:
              prev.error ??
              '本次确认已超过 300 秒有效期，操作凭证已作废，请关闭弹窗后重新打开。',
          };
        }
        if (prev.countdownRemainingSec === nextCountdown) {
          return prev;
        }
        return { ...prev, countdownRemainingSec: nextCountdown };
      });
    };
    syncTick();
    const timerId = window.setInterval(syncTick, 200);
    return () => window.clearInterval(timerId);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing host-privilege revoke modal countdown effect deps; defer auth/security semantics to dedicated review.
  }, [
    hostPrivRevokeModal.open,
    hostPrivRevokeModal.loading,
    hostPrivRevokeModal.challenge,
    hostPrivRevokeModal.countdownEndMs,
    hostPrivRevokeModal.expireAtMs,
    hostPrivRevokeModal.invalidated,
    hostPrivRevokeModal.expired,
  ]);

  const refreshHostPrivilegeOnConflict = (errorCode: string | null | undefined) => {
    if (isHostPrivilegeStateConflict(errorCode)) {
      void fetchHostPrivilegeStatus({ clearNoticeOnSuccess: false, reason: 'conflict' });
    }
  };

  // Local 1-second visual countdown anchored to snapshot receivedAtMs + pendingRemainingSec (zero network ticks)
  useEffect(() => {
    if (
      typeof window === 'undefined' ||
      hostPrivilege?.state !== 'PENDING' ||
      !hostPrivilege.pendingCode ||
      hostPrivPendingDeadlineMs === null
    ) {
      return undefined;
    }
    const activeCode = hostPrivilege.pendingCode;
    const deadlineMs = hostPrivPendingDeadlineMs;
    let timerId: number | null = null;
    const syncCountdown = () => {
      const nextSec = computeHostPrivilegePendingRemainingSec(Date.now(), deadlineMs);
      setHostPrivPendingRemainingSec((prev) => (prev === nextSec ? prev : nextSec));
      if (nextSec <= 0) {
        if (timerId !== null) {
          window.clearInterval(timerId);
          timerId = null;
        }
        if (hostPrivExpiredSyncCodeRef.current !== activeCode) {
          hostPrivExpiredSyncCodeRef.current = activeCode;
          void fetchHostPrivilegeStatus({ clearNoticeOnSuccess: false, reason: 'expiry' });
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
  }, [
    fetchHostPrivilegeStatus,
    hostPrivPendingDeadlineMs,
    hostPrivilege?.pendingCode,
    hostPrivilege?.state,
  ]);

  // Low-frequency periodic calibration (30s, paused while hidden) + throttled focus sync
  const isPendingCountingDown =
    hostPrivilege?.state === 'PENDING' &&
    Boolean(hostPrivilege.pendingCode) &&
    hostPrivPendingDeadlineMs !== null &&
    hostPrivPendingRemainingSec > 0;
  useEffect(() => {
    if (typeof window === 'undefined' || !isPendingCountingDown) {
      return undefined;
    }
    const maybeCalibrate = (minElapsedMs: number) => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
        return;
      }
      if (hostPrivInFlightSeqsRef.current.size > 0) {
        return;
      }
      if (Date.now() - hostPrivLastSyncAtRef.current < minElapsedMs) {
        return;
      }
      void fetchHostPrivilegeStatus({ clearNoticeOnSuccess: false, reason: 'silent' });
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
  }, [fetchHostPrivilegeStatus, isPendingCountingDown]);

  const handleOpenHostPrivilegeRequestModal = async () => {
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage('申请开启宿主级权限模式'));
      return;
    }
    const seq = ++hpRequestSeqRef.current;
    requestConfirmSentRef.current = false;
    setHostPrivRequestModal({
      ...createClosedRequestModalState(),
      open: true,
      loading: true,
      countdownRemainingSec: HOST_PRIVILEGE_REQUEST_COUNTDOWN_SEC,
    });
    const res = await workbenchApiPost<{ ok?: boolean; challenge?: unknown }>(
      ctx,
      HOST_PRIVILEGE_ENDPOINTS.requestInit,
      {},
    );
    const challenge =
      res.ok && res.data
        ? normalizeDockerHostPrivilegeChallenge(res.data.challenge, 'request')
        : null;
    if (hpRequestSeqRef.current !== seq) {
      if (challenge) {
        void workbenchApiPost(
          ctx,
          HOST_PRIVILEGE_ENDPOINTS.requestCancel,
          buildHostPrivilegeChallengeTriplet(challenge),
        );
      }
      return;
    }
    if (!res.ok || !challenge) {
      refreshHostPrivilegeOnConflict(res.errorCode);
      setHostPrivRequestModal((prev) => ({
        ...prev,
        loading: false,
        invalidated: true,
        countdownRemainingSec: 0,
        error: res.error || '发起宿主级权限申请失败，请关闭弹窗后重试。',
      }));
      return;
    }
    const receivedAtMs = Date.now();
    const delaySec = Math.max(HOST_PRIVILEGE_REQUEST_COUNTDOWN_SEC, Math.ceil(challenge.minDelaySec));
    setHostPrivRequestModal((prev) => ({
      ...prev,
      loading: false,
      challenge,
      countdownEndMs: receivedAtMs + delaySec * 1000,
      expireAtMs: receivedAtMs + Math.max(1, challenge.ttlSec) * 1000,
      countdownRemainingSec: delaySec,
      expired: false,
      invalidated: false,
      error: null,
    }));
  };

  const handleCloseHostPrivRequestModal = () => {
    const closingChallenge = hostPrivRequestModal.challenge;
    const shouldVoidOnBackend = Boolean(
      closingChallenge && !hostPrivRequestModal.invalidated && !hostPrivRequestModal.expired,
    );
    hpRequestSeqRef.current += 1;
    requestConfirmSentRef.current = false;
    setHostPrivRequestModal(createClosedRequestModalState());
    if (shouldVoidOnBackend && closingChallenge) {
      const ctx = resolveWorkbenchRuntimeContext('dockerctl');
      if (ctx) {
        void workbenchApiPost(
          ctx,
          HOST_PRIVILEGE_ENDPOINTS.requestCancel,
          buildHostPrivilegeChallengeTriplet(closingChallenge),
        );
      }
    }
  };

  const handleHostPrivRequestCheckboxChange = async (nextChecked: boolean) => {
    if (
      hostPrivRequestModal.loading ||
      hostPrivRequestModal.invalidated ||
      hostPrivRequestModal.expired ||
      hostPrivRequestModal.confirmSending ||
      hostPrivRequestModal.submitting
    ) {
      return;
    }
    setHostPrivRequestModal((prev) => ({
      ...prev,
      checkboxChecked: nextChecked,
      error: null,
    }));
    if (!nextChecked || requestConfirmSentRef.current) {
      return;
    }
    const activeChallenge = hostPrivRequestModal.challenge;
    if (!activeChallenge) {
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      return;
    }
    requestConfirmSentRef.current = true;
    const activeSeq = hpRequestSeqRef.current;
    setHostPrivRequestModal((prev) => ({
      ...prev,
      checkboxChecked: true,
      confirmSending: true,
      error: null,
    }));
    const res = await workbenchApiPost<{ ok?: boolean; confirmed?: boolean }>(
      ctx,
      HOST_PRIVILEGE_ENDPOINTS.requestConfirm,
      {
        ...buildHostPrivilegeChallengeTriplet(activeChallenge),
        confirmed: true,
      },
    );
    if (hpRequestSeqRef.current !== activeSeq) {
      return;
    }
    if (!res.ok) {
      refreshHostPrivilegeOnConflict(res.errorCode);
      const invalidated = isHostPrivilegeChallengeInvalidatedError(res.errorCode);
      if (!invalidated) {
        requestConfirmSentRef.current = false;
      }
      setHostPrivRequestModal((prev) => ({
        ...prev,
        checkboxChecked: invalidated ? prev.checkboxChecked : false,
        confirmSending: false,
        confirmAcked: false,
        invalidated: prev.invalidated || invalidated,
        error:
          res.error ||
          (invalidated
            ? '确认知情记录未能同步到服务端，当前申请已无法继续，请关闭弹窗后重新发起申请。'
            : '确认知情记录未能同步到服务端，请重新勾选重试。'),
      }));
      return;
    }
    if (res.data?.confirmed === false) {
      requestConfirmSentRef.current = false;
      setHostPrivRequestModal((prev) => ({
        ...prev,
        checkboxChecked: false,
        confirmSending: false,
        confirmAcked: false,
        error: '服务端未确认风险提示，请重新勾选重试。',
      }));
      return;
    }
    setHostPrivRequestModal((prev) => ({
      ...prev,
      confirmSending: false,
      confirmAcked: true,
      error: null,
    }));
  };

  const handleSubmitHostPrivilegeRequest = async () => {
    if (
      !canSubmitHostPrivilegeRequest({
        hasChallenge: Boolean(hostPrivRequestModal.challenge),
        invalidated: hostPrivRequestModal.invalidated,
        expired: hostPrivRequestModal.expired,
        countdownRemainingSec: hostPrivRequestModal.countdownRemainingSec,
        checkboxChecked: hostPrivRequestModal.checkboxChecked,
        confirmAcked: hostPrivRequestModal.confirmAcked,
        confirmSending: hostPrivRequestModal.confirmSending,
        submitting: hostPrivRequestModal.submitting,
      })
    ) {
      return;
    }
    const activeChallenge = hostPrivRequestModal.challenge;
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx || !activeChallenge) {
      return;
    }
    const activeSeq = hpRequestSeqRef.current;
    setHostPrivRequestModal((prev) => ({ ...prev, submitting: true, error: null }));
    const res = await workbenchApiPost<{ ok?: boolean; hostPrivilege?: unknown }>(
      ctx,
      '/api/host-privilege/request',
      buildHostPrivilegeChallengeTriplet(activeChallenge),
    );
    if (hpRequestSeqRef.current !== activeSeq) {
      return;
    }
    if (!res.ok || !res.data) {
      const isInv = isHostPrivilegeChallengeInvalidatedError(res.errorCode);
      refreshHostPrivilegeOnConflict(res.errorCode);
      setHostPrivRequestModal((prev) => ({
        ...prev,
        submitting: false,
        invalidated: prev.invalidated || isInv,
        error: isInv
          ? res.error || '本次申请凭证已失效或过期，当前请求已作废，请关闭弹窗后重新发起。'
          : res.error || '提交宿主级权限开启申请失败，请稍后重试。',
      }));
      return;
    }
    const nextHp = normalizeDockerHostPrivilegePayload(res.data.hostPrivilege);
    hpRequestSeqRef.current += 1;
    requestConfirmSentRef.current = false;
    setHostPrivRequestModal(createClosedRequestModalState());
    if (nextHp) {
      hostPrivilegeRevisionRef.current += 1;
      applyHostPrivilegeSnapshot(nextHp);
      setHostPrivPanelOpen(true);
      if (nextHp.state === 'PENDING') {
        setHostPrivRevealSeq((prev) => prev + 1);
        setStatusNotice(
          nextHp.pendingCode
            ? `已生成一次性授权码 ${nextHp.pendingCode}（10 分钟内有效），请在顶部高亮栏复制 SSH 命令完成授权。`
            : '已提交宿主级权限申请，请在顶部高亮栏查看并复制 SSH 命令完成授权。',
        );
      } else {
        setStatusNotice('宿主级权限状态已更新。');
      }
    } else {
      setStatusNotice('宿主级权限申请已提交，正在刷新最新状态…');
      void fetchLiveOverviewRef.current({ clearNoticeOnSuccess: false });
    }
  };

  useEffect(() => {
    if (
      hostPrivRevealSeq <= 0 ||
      hostPrivRevealSeq === lastHandledRevealSeqRef.current ||
      hostPrivilege?.state !== 'PENDING' ||
      hostPrivRequestModal.open ||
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
      const bannerEl = hostPrivBannerRef.current;
      if (!bannerEl) {
        return;
      }
      lastHandledRevealSeqRef.current = hostPrivRevealSeq;
      try {
        bannerEl.focus({ preventScroll: true });
      } catch {
        // Do not fall back to parameterless focus(), which would force a native jump scroll.
      }
      const reducedMotion = prefersReducedMotion();
      const behavior: ScrollBehavior = reducedMotion ? 'auto' : 'smooth';
      const measureStickyTopbarHeight = (root: HTMLElement | null): number => {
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
      const scrollContainer = bannerEl.closest<HTMLElement>('[data-hg-scroll-container="true"]');
      if (scrollContainer) {
        const containerTop = scrollContainer.getBoundingClientRect().top;
        const targetTop = computeScrollTargetTop({
          elementTop: bannerEl.getBoundingClientRect().top,
          containerTop,
          currentScrollTop: scrollContainer.scrollTop,
          stickyHeaderHeight: measureStickyTopbarHeight(scrollContainer),
          gapPx: 14,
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
      } else {
        const currentY =
          window.scrollY ?? window.pageYOffset ?? document.documentElement?.scrollTop ?? 0;
        const targetTop = computeScrollTargetTop({
          elementTop: bannerEl.getBoundingClientRect().top,
          containerTop: 0,
          currentScrollTop: currentY,
          stickyHeaderHeight: measureStickyTopbarHeight(
            bannerEl.closest<HTMLElement>('.hg-app-shell'),
          ),
          gapPx: 14,
        });
        try {
          window.scrollTo({ top: targetTop, behavior });
        } catch {
          window.scrollTo(0, targetTop);
        }
      }
      if (!reducedMotion) {
        setHostPrivBannerHighlighted(true);
        const finishHighlight = () => {
          if (highlightTimer !== null) {
            window.clearTimeout(highlightTimer);
            highlightTimer = null;
          }
          cleanupAnimListener?.();
          cleanupAnimListener = null;
          setHostPrivBannerHighlighted(false);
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
      setHostPrivBannerHighlighted(false);
    };
  }, [hostPrivRevealSeq, hostPrivilege?.state, hostPrivRequestModal.open]);

  const handleOpenHostPrivilegeRevokeModal = async (triggerElementId?: string) => {
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage('关闭宿主级权限模式'));
      return;
    }
    const seq = ++hpRevokeSeqRef.current;
    setHostPrivRevokeModal({
      ...createClosedRevokeModalState(),
      open: true,
      loading: true,
      countdownRemainingSec: HOST_PRIVILEGE_REVOKE_COUNTDOWN_SEC,
      triggerElementId,
    });
    const res = await workbenchApiPost<{ ok?: boolean; challenge?: unknown }>(
      ctx,
      HOST_PRIVILEGE_ENDPOINTS.revokeInit,
      {},
    );
    const challenge =
      res.ok && res.data
        ? normalizeDockerHostPrivilegeChallenge(res.data.challenge, 'revoke')
        : null;
    if (hpRevokeSeqRef.current !== seq) {
      if (challenge) {
        void workbenchApiPost(
          ctx,
          HOST_PRIVILEGE_ENDPOINTS.revokeCancel,
          buildHostPrivilegeChallengeTriplet(challenge),
        );
      }
      return;
    }
    if (!res.ok || !challenge) {
      refreshHostPrivilegeOnConflict(res.errorCode);
      setHostPrivRevokeModal((prev) => ({
        ...prev,
        loading: false,
        invalidated: true,
        countdownRemainingSec: 0,
        error: res.error || '初始化关闭确认失败，请关闭弹窗后重试。',
      }));
      return;
    }
    const receivedAtMs = Date.now();
    const delaySec = Math.max(HOST_PRIVILEGE_REVOKE_COUNTDOWN_SEC, Math.ceil(challenge.minDelaySec));
    setHostPrivRevokeModal((prev) => ({
      ...prev,
      loading: false,
      challenge,
      countdownEndMs: receivedAtMs + delaySec * 1000,
      expireAtMs: receivedAtMs + Math.max(1, challenge.ttlSec) * 1000,
      countdownRemainingSec: delaySec,
      expired: false,
      invalidated: false,
      error: null,
    }));
  };

  const handleCloseHostPrivRevokeModal = () => {
    const closingChallenge = hostPrivRevokeModal.challenge;
    const shouldVoidOnBackend = Boolean(
      closingChallenge && !hostPrivRevokeModal.invalidated && !hostPrivRevokeModal.expired,
    );
    hpRevokeSeqRef.current += 1;
    setHostPrivRevokeModal(createClosedRevokeModalState());
    if (shouldVoidOnBackend && closingChallenge) {
      const ctx = resolveWorkbenchRuntimeContext('dockerctl');
      if (ctx) {
        void workbenchApiPost(
          ctx,
          HOST_PRIVILEGE_ENDPOINTS.revokeCancel,
          buildHostPrivilegeChallengeTriplet(closingChallenge),
        );
      }
    }
  };

  const handleSubmitHostPrivilegeRevoke = async () => {
    if (
      !canSubmitHostPrivilegeRevoke({
        hasChallenge: Boolean(hostPrivRevokeModal.challenge),
        invalidated: hostPrivRevokeModal.invalidated,
        expired: hostPrivRevokeModal.expired,
        countdownRemainingSec: hostPrivRevokeModal.countdownRemainingSec,
        submitting: hostPrivRevokeModal.submitting,
      })
    ) {
      return;
    }
    const activeChallenge = hostPrivRevokeModal.challenge;
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx || !activeChallenge) {
      return;
    }
    const activeSeq = hpRevokeSeqRef.current;
    setHostPrivRevokeModal((prev) => ({ ...prev, submitting: true, error: null }));
    const res = await workbenchApiPost<{ ok?: boolean; hostPrivilege?: unknown }>(
      ctx,
      '/api/host-privilege/revoke',
      buildHostPrivilegeChallengeTriplet(activeChallenge),
    );
    if (hpRevokeSeqRef.current !== activeSeq) {
      return;
    }
    if (!res.ok || !res.data) {
      const isInv = isHostPrivilegeChallengeInvalidatedError(res.errorCode);
      refreshHostPrivilegeOnConflict(res.errorCode);
      setHostPrivRevokeModal((prev) => ({
        ...prev,
        submitting: false,
        invalidated: prev.invalidated || isInv,
        error: isInv
          ? res.error || '本次确认凭证已失效或过期，请关闭弹窗后重新打开再试。'
          : res.error || '关闭宿主级权限模式失败，请稍后重试。',
      }));
      return;
    }
    hpRevokeSeqRef.current += 1;
    setHostPrivRevokeModal(createClosedRevokeModalState());
    const nextHp = normalizeDockerHostPrivilegePayload(res.data.hostPrivilege);
    if (nextHp) {
      hostPrivilegeRevisionRef.current += 1;
      applyHostPrivilegeSnapshot(nextHp);
    }
    setHostPrivConfirm(null);
    await fetchLiveOverviewRef.current({ clearNoticeOnSuccess: false });
    setStatusNotice(
      '已关闭宿主级权限并恢复普通编排模式；后续高权限编排与非官方 Compose 引擎将立即被阻止，正在运行中的容器不受影响。',
    );
  };

  const handleCancelPendingHostPrivilege = async () => {
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage('取消宿主级权限申请'));
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{ ok?: boolean; hostPrivilege?: unknown }>(
        ctx,
        HOST_PRIVILEGE_ENDPOINTS.pendingCancel,
        {},
      );
      if (!res.ok || !res.data) {
        refreshHostPrivilegeOnConflict(res.errorCode);
        setStatusNotice(res.error || '取消宿主级权限申请失败');
        return;
      }
      const nextHp = normalizeDockerHostPrivilegePayload(res.data.hostPrivilege);
      if (nextHp) {
        hostPrivilegeRevisionRef.current += 1;
        applyHostPrivilegeSnapshot(nextHp);
      }
      setStatusNotice('已取消本次宿主级权限申请，当前维持普通编排模式。');
    } finally {
      setMutationBusy(false);
    }
  };

  const resetHostPrivilegeState = useCallback(
    (nextHp: DockerHostPrivilegeStatus | null) => {
      applyHostPrivilegeSnapshot(nextHp);
      hostPrivFetchSeqRef.current += 1;
      hostPrivInFlightSeqsRef.current.clear();
      setHostPrivSyncUiMode('idle');
      setHostPrivPanelOpen(false);
      lastHandledRevealSeqRef.current = 0;
      setHostPrivRevealSeq(0);
      setHostPrivBannerHighlighted(false);
      setHostPrivConfirm(null);
    },
    [applyHostPrivilegeSnapshot],
  );

  return {
    hostPrivilege,
    hostPrivPendingRemainingSec,
    hostPrivSyncUiMode,
    hostPrivPanelOpen,
    setHostPrivPanelOpen,
    hostPrivBannerRef,
    hostPrivBannerHighlighted,
    hostPrivRequestModal,
    hostPrivRevokeModal,
    hostPrivConfirm,
    setHostPrivConfirm,
    applyHostPrivilegeSnapshot,
    resetHostPrivilegeState,
    fetchHostPrivilegeStatus,
    handleCopySshCommand,
    handleOpenHostPrivilegeRequestModal,
    handleCloseHostPrivRequestModal,
    handleHostPrivRequestCheckboxChange,
    handleSubmitHostPrivilegeRequest,
    handleOpenHostPrivilegeRevokeModal,
    handleCloseHostPrivRevokeModal,
    handleSubmitHostPrivilegeRevoke,
    handleCancelPendingHostPrivilege,
    handleCloseHostPrivConfirmModal,
  };
}
