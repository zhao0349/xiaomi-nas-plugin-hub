import { useCallback, useEffect, useRef, useState } from 'react';
import { extractAutoUpdateStatusPayload, type AutoUpdateConfig } from '../lib/autoUpdateState';
import type { ToastOptions } from '../lib/toastController';
import {
  formatBatchTerminalToast,
  formatSingleCheckToast,
  isBatchActive,
  isHubDisconnectError,
  type FocusedBatchVerificationState,
  type SingleCheckOutcome,
  type UpdateCenterSnapshot,
  type UpdateIgnoreMode,
} from '../lib/updateCenterState';

export interface ConfirmCheckIgnoredState {
  targetKey: string;
  targetName: string;
  isHub: boolean;
  triggerElementId: string;
}

export interface UseHubUpdatesParams {
  marketVisible: boolean;
  hubUrl: (relPath: string) => string;
  buildAuthedHeaders: (includeJson?: boolean, includeCsrf?: boolean) => Record<string, string>;
  clearAuthSession: (message?: string) => void;
  fetchCatalog: (
    mode?: 'load' | 'refresh' | 'background' | 'silent',
    overrideSessionToken?: string,
  ) => Promise<void>;
  refreshNotifications: () => Promise<void>;
  showToast: (message: string, options?: ToastOptions) => void;
}

export function useHubUpdates({
  marketVisible,
  hubUrl,
  buildAuthedHeaders,
  clearAuthSession,
  fetchCatalog,
  refreshNotifications,
  showToast,
}: UseHubUpdatesParams) {
  const [updateCenterOpen, setUpdateCenterOpen] = useState(false);
  const [updateCenterFocusBatchId, setUpdateCenterFocusBatchId] = useState<string | null>(null);
  const [updateCenterFocusState, setUpdateCenterFocusState] =
    useState<FocusedBatchVerificationState>('idle');
  const focusBatchCheckSeqRef = useRef<number>(0);
  const [confirmCheckIgnored, setConfirmCheckIgnored] = useState<ConfirmCheckIgnoredState | null>(
    null,
  );
  const [updateSnapshot, setUpdateSnapshot] = useState<UpdateCenterSnapshot | null>(null);
  const [checkingUpdatesAll, setCheckingUpdatesAll] = useState(false);
  const [checkingTargetKey, setCheckingTargetKey] = useState<string | null>(null);
  const [ignoringTargetKey, setIgnoringTargetKey] = useState<string | null>(null);
  const [batchUpdateBusy, setBatchUpdateBusy] = useState(false);
  const [reconnectingHub, setReconnectingHub] = useState(false);
  const [autoUpdateSaving, setAutoUpdateSaving] = useState(false);
  const [autoUpdateError, setAutoUpdateError] = useState('');
  const prevBatchStatusRef = useRef<string | null>(null);
  const prevUpdatesCheckingRef = useRef<boolean>(false);
  const updatesSeqRef = useRef<number>(0);

  const resetUpdatesState = useCallback(() => {
    setUpdateCenterOpen(false);
    focusBatchCheckSeqRef.current += 1;
    setUpdateCenterFocusBatchId(null);
    setUpdateCenterFocusState('idle');
    setConfirmCheckIgnored(null);
    setUpdateSnapshot(null);
    setReconnectingHub(false);
  }, []);

  const ingestUpdateSnapshot = useCallback(
    (body: Record<string, unknown> | null, advanceSeq = true): UpdateCenterSnapshot | null => {
      if (!body || !body.hub || !Array.isArray(body.plugins)) {
        return null;
      }
      if (advanceSeq) {
        updatesSeqRef.current += 1;
      }
      const snap: UpdateCenterSnapshot = {
        checking: Boolean(body.checking),
        lastCheckedAt: typeof body.lastCheckedAt === 'number' ? body.lastCheckedAt : null,
        badgeCount: typeof body.badgeCount === 'number' ? body.badgeCount : 0,
        sourceError: typeof body.sourceError === 'string' ? body.sourceError : null,
        hub: body.hub as UpdateCenterSnapshot['hub'],
        plugins: body.plugins as UpdateCenterSnapshot['plugins'],
        batch: (body.batch as UpdateCenterSnapshot['batch']) ?? null,
        auto: extractAutoUpdateStatusPayload(body.auto),
      };
      setUpdateSnapshot(snap);
      return snap;
    },
    [],
  );

  const fetchUpdates = useCallback(async () => {
    const reqSeq = ++updatesSeqRef.current;
    try {
      const resp = await fetch(hubUrl('api/updates'), {
        method: 'GET',
        credentials: 'same-origin',
        cache: 'no-store',
        headers: buildAuthedHeaders(false, false),
      });
      if (reqSeq !== updatesSeqRef.current) {
        return null;
      }
      if (resp.status === 401) {
        const body = (await resp.json().catch(() => null)) as { error?: string } | null;
        clearAuthSession(body?.error || '登录会话已失效，请重新登录。');
        return null;
      }
      const body = (await resp.json().catch(() => null)) as Record<string, unknown> | null;
      if (reqSeq !== updatesSeqRef.current) {
        return null;
      }
      if (!resp.ok || !body?.ok) {
        if (
          prevBatchStatusRef.current === 'waiting_hub_restart' &&
          isHubDisconnectError(resp.status, body)
        ) {
          setReconnectingHub(true);
        }
        return null;
      }
      setReconnectingHub(false);
      const snap = ingestUpdateSnapshot(body, false);
      if (snap) {
        focusBatchCheckSeqRef.current += 1;
        setUpdateCenterFocusState((prev) =>
          prev === 'checking' || prev === 'unverified' ? 'verified' : prev,
        );
        const prevStatus = prevBatchStatusRef.current;
        const nextStatus = snap.batch?.status ?? null;
        const wasActive = prevStatus === 'running' || prevStatus === 'waiting_hub_restart';
        const nowActive = isBatchActive(snap.batch);
        prevBatchStatusRef.current = nextStatus;
        if (wasActive && !nowActive && snap.batch) {
          const hasBatchFailure = snap.batch.items.some(
            (it) => it.status === 'failed' || it.status === 'interrupted',
          );
          const hasBatchSkipped = snap.batch.items.some((it) => it.status === 'skipped');
          const batchTone = hasBatchFailure
            ? 'error'
            : snap.batch.status === 'cancelled' || hasBatchSkipped
              ? 'warn'
              : 'success';
          showToast(formatBatchTerminalToast(snap.batch), { tone: batchTone });
          void refreshNotifications();
          void fetchCatalog('refresh');
        }
        const wasChecking = prevUpdatesCheckingRef.current;
        prevUpdatesCheckingRef.current = snap.checking;
        if (wasChecking && !snap.checking) {
          void fetchCatalog('background');
        }
      }
      return snap;
    } catch {
      if (reqSeq !== updatesSeqRef.current) {
        return null;
      }
      if (prevBatchStatusRef.current === 'waiting_hub_restart') {
        setReconnectingHub(true);
      }
      return null;
    }
  }, [
    buildAuthedHeaders,
    clearAuthSession,
    fetchCatalog,
    hubUrl,
    ingestUpdateSnapshot,
    refreshNotifications,
    showToast,
  ]);

  const updatePollActive =
    marketVisible &&
    (isBatchActive(updateSnapshot?.batch) || reconnectingHub || Boolean(updateSnapshot?.checking));
  const updatePollDelayMs = isBatchActive(updateSnapshot?.batch) || reconnectingHub ? 1500 : 2000;

  useEffect(() => {
    if (!updatePollActive) {
      return;
    }
    let cancelled = false;
    let timerId: number | null = null;
    const scheduleNext = () => {
      if (cancelled) {
        return;
      }
      timerId = window.setTimeout(() => {
        timerId = null;
        void fetchUpdates().finally(() => {
          scheduleNext();
        });
      }, updatePollDelayMs);
    };
    scheduleNext();
    return () => {
      cancelled = true;
      if (timerId !== null) {
        window.clearTimeout(timerId);
      }
    };
  }, [fetchUpdates, updatePollActive, updatePollDelayMs]);

  const handleCheckAllUpdates = useCallback(async () => {
    if (checkingUpdatesAll) {
      return;
    }
    setCheckingUpdatesAll(true);
    try {
      const resp = await fetch(hubUrl('api/updates/check'), {
        method: 'POST',
        credentials: 'same-origin',
        headers: buildAuthedHeaders(true, true),
        body: JSON.stringify({ scope: 'all' }),
      });
      const body = (await resp.json().catch(() => null)) as Record<string, unknown> | null;
      if (resp.status === 401) {
        clearAuthSession(typeof body?.error === 'string' ? body.error : '登录会话已失效，请重新登录。');
        return;
      }
      if (!resp.ok || !body?.ok) {
        showToast(typeof body?.error === 'string' ? body.error : '检查更新失败，请稍后重试');
        return;
      }
      const snap = ingestUpdateSnapshot(body);
      prevUpdatesCheckingRef.current = Boolean(snap?.checking);
      void fetchCatalog('background');
      if (snap) {
        showToast(snap.badgeCount > 0 ? `发现 ${snap.badgeCount} 项可用更新` : '已完成更新检查');
      }
    } catch {
      showToast('检查更新失败，请检查网络连接');
    } finally {
      setCheckingUpdatesAll(false);
    }
  }, [
    buildAuthedHeaders,
    checkingUpdatesAll,
    clearAuthSession,
    fetchCatalog,
    hubUrl,
    ingestUpdateSnapshot,
    showToast,
  ]);

  const executeSingleUpdateCheck = useCallback(
    async (targetKey: string, clearPermanentIgnore = false) => {
      setCheckingTargetKey(targetKey);
      showToast('已发起更新检查');
      try {
        const resp = await fetch(hubUrl('api/updates/check'), {
          method: 'POST',
          credentials: 'same-origin',
          headers: buildAuthedHeaders(true, true),
          body: JSON.stringify({
            target: targetKey,
            ...(clearPermanentIgnore ? { clearPermanentIgnore: true } : {}),
          }),
        });
        const body = (await resp.json().catch(() => null)) as Record<string, unknown> | null;
        if (resp.status === 401) {
          clearAuthSession(typeof body?.error === 'string' ? body.error : '登录会话已失效，请重新登录。');
          return;
        }
        if (!resp.ok || !body?.ok) {
          showToast(typeof body?.error === 'string' ? body.error : '检查更新失败，请稍后重试');
          return;
        }
        ingestUpdateSnapshot(body);
        void fetchCatalog('background');
        if (body.checkOutcome && typeof body.checkOutcome === 'object') {
          showToast(formatSingleCheckToast(body.checkOutcome as SingleCheckOutcome));
        }
      } catch {
        showToast('检查更新失败，请检查网络连接');
      } finally {
        setCheckingTargetKey(null);
      }
    },
    [buildAuthedHeaders, clearAuthSession, fetchCatalog, hubUrl, ingestUpdateSnapshot, showToast],
  );

  const requestSingleUpdateCheck = useCallback(
    (
      targetKey: string,
      targetName: string,
      ignoreMode: 'version' | 'all' | null | undefined,
      triggerElementId: string,
    ) => {
      if (ignoreMode === 'all') {
        setConfirmCheckIgnored({
          targetKey,
          targetName,
          isHub: targetKey === 'hub',
          triggerElementId,
        });
        return;
      }
      void executeSingleUpdateCheck(targetKey, false);
    },
    [executeSingleUpdateCheck],
  );

  const handleSetUpdateIgnore = useCallback(
    async (targetKey: string, mode: UpdateIgnoreMode, version?: string) => {
      setIgnoringTargetKey(targetKey);
      try {
        const resp = await fetch(hubUrl('api/updates/ignore'), {
          method: 'POST',
          credentials: 'same-origin',
          headers: buildAuthedHeaders(true, true),
          body: JSON.stringify({
            target: targetKey,
            mode,
            ...(mode === 'version' && version ? { version } : {}),
          }),
        });
        const body = (await resp.json().catch(() => null)) as Record<string, unknown> | null;
        if (resp.status === 401) {
          clearAuthSession(typeof body?.error === 'string' ? body.error : '登录会话已失效，请重新登录。');
          return;
        }
        if (!resp.ok || !body?.ok) {
          showToast(typeof body?.error === 'string' ? body.error : '更新忽略设置失败');
          return;
        }
        ingestUpdateSnapshot(body);
        void fetchCatalog('background');
        if (mode === 'none') {
          showToast('已取消忽略更新');
        } else if (mode === 'all') {
          showToast('已永久忽略更新');
        } else {
          showToast(version ? `已忽略版本 ${version}` : '已忽略此版本');
        }
      } catch {
        showToast('保存忽略设置失败，请稍后重试');
      } finally {
        setIgnoringTargetKey(null);
      }
    },
    [buildAuthedHeaders, clearAuthSession, fetchCatalog, hubUrl, ingestUpdateSnapshot, showToast],
  );

  const handleStartBatchUpdate = useCallback(
    async (targets: string[]) => {
      if (targets.length === 0 || batchUpdateBusy) {
        return;
      }
      setBatchUpdateBusy(true);
      try {
        const resp = await fetch(hubUrl('api/updates/batch/start'), {
          method: 'POST',
          credentials: 'same-origin',
          headers: buildAuthedHeaders(true, true),
          body: JSON.stringify({ targets }),
        });
        const body = (await resp.json().catch(() => null)) as Record<string, unknown> | null;
        if (resp.status === 401) {
          clearAuthSession(typeof body?.error === 'string' ? body.error : '登录会话已失效，请重新登录。');
          return;
        }
        if (!resp.ok || !body?.ok) {
          if (targets.includes('hub') && isHubDisconnectError(resp.status, body)) {
            prevBatchStatusRef.current = 'waiting_hub_restart';
            setReconnectingHub(true);
            return;
          }
          showToast(typeof body?.error === 'string' ? body.error : '无法启动批量更新');
          if (targets.includes('hub')) {
            void fetchUpdates();
            void refreshNotifications();
          }
          return;
        }
        const snap = ingestUpdateSnapshot(body);
        focusBatchCheckSeqRef.current += 1;
        setUpdateCenterFocusBatchId(null);
        setUpdateCenterFocusState('idle');
        prevBatchStatusRef.current = snap?.batch?.status ?? null;
        void refreshNotifications();
        showToast(
          targets.includes('hub')
            ? '已启动批量更新，Hub 重启后将自动续跑'
            : `已开始批量更新（共 ${targets.length} 项）`,
        );
      } catch {
        if (targets.includes('hub')) {
          prevBatchStatusRef.current = 'waiting_hub_restart';
          setReconnectingHub(true);
        } else {
          showToast('启动批量更新失败，请检查网络连接');
        }
      } finally {
        setBatchUpdateBusy(false);
      }
    },
    [
      batchUpdateBusy,
      buildAuthedHeaders,
      clearAuthSession,
      fetchUpdates,
      hubUrl,
      ingestUpdateSnapshot,
      refreshNotifications,
      showToast,
    ],
  );

  const handleCancelBatchUpdate = useCallback(async () => {
    if (batchUpdateBusy) {
      return;
    }
    setBatchUpdateBusy(true);
    try {
      const resp = await fetch(hubUrl('api/updates/batch/cancel'), {
        method: 'POST',
        credentials: 'same-origin',
        headers: buildAuthedHeaders(true, true),
        body: JSON.stringify({}),
      });
      const body = (await resp.json().catch(() => null)) as Record<string, unknown> | null;
      if (resp.status === 401) {
        clearAuthSession(typeof body?.error === 'string' ? body.error : '登录会话已失效，请重新登录。');
        return;
      }
      if (!resp.ok || !body?.ok) {
        showToast(typeof body?.error === 'string' ? body.error : '取消批量更新失败');
        return;
      }
      const snap = ingestUpdateSnapshot(body);
      prevBatchStatusRef.current = snap?.batch?.status ?? null;
      void refreshNotifications();
      showToast('已请求取消剩余批量更新');
    } catch {
      showToast('取消批量更新失败，请稍后重试');
    } finally {
      setBatchUpdateBusy(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing HubStoreScreen batch-update callback deps; defer semantic review to dedicated follow-up.
  }, [
    batchUpdateBusy,
    buildAuthedHeaders,
    clearAuthSession,
    fetchUpdates,
    hubUrl,
    ingestUpdateSnapshot,
    refreshNotifications,
    showToast,
  ]);

  const handleUpdateAutoConfig = useCallback(
    async (patch: Partial<AutoUpdateConfig>) => {
      if (autoUpdateSaving) {
        return;
      }
      setAutoUpdateSaving(true);
      setAutoUpdateError('');
      try {
        const resp = await fetch(hubUrl('api/hub-update/auto'), {
          method: 'POST',
          credentials: 'same-origin',
          headers: buildAuthedHeaders(true, true),
          body: JSON.stringify(patch),
        });
        const body = (await resp.json().catch(() => null)) as Record<string, unknown> | null;
        if (resp.status === 401) {
          clearAuthSession(typeof body?.error === 'string' ? body.error : '登录会话已失效，请重新登录。');
          return;
        }
        if (!resp.ok || !body?.ok) {
          throw new Error(typeof body?.error === 'string' ? body.error : '保存自动更新设置失败');
        }
        const nextAuto = extractAutoUpdateStatusPayload(body);
        if (!nextAuto) {
          throw new Error('自动更新设置返回格式异常');
        }
        updatesSeqRef.current += 1;
        setUpdateSnapshot((prev) => (prev ? { ...prev, auto: nextAuto } : prev));
      } catch (err) {
        setAutoUpdateError(err instanceof Error ? err.message : '保存自动更新设置失败');
      } finally {
        setAutoUpdateSaving(false);
      }
    },
    [autoUpdateSaving, buildAuthedHeaders, clearAuthSession, hubUrl],
  );

  const openUpdateCenter = useCallback(() => {
    focusBatchCheckSeqRef.current += 1;
    setUpdateCenterFocusBatchId(null);
    setUpdateCenterFocusState('idle');
    setUpdateCenterOpen(true);
    void fetchUpdates();
  }, [fetchUpdates]);

  const openUpdateCenterFromNotification = useCallback(
    (batchId?: string | null) => {
      const normalizedBatchId = batchId?.trim() || null;
      const checkSeq = ++focusBatchCheckSeqRef.current;
      setUpdateCenterFocusBatchId(normalizedBatchId);
      setUpdateCenterOpen(true);
      if (normalizedBatchId) {
        setUpdateCenterFocusState('checking');
        void fetchUpdates().then((snap) => {
          if (focusBatchCheckSeqRef.current === checkSeq) {
            setUpdateCenterFocusState(snap ? 'verified' : 'unverified');
          }
        });
      } else {
        setUpdateCenterFocusState('idle');
        void fetchUpdates();
      }
    },
    [fetchUpdates],
  );

  const retryVerifyFocusedBatch = useCallback(() => {
    if (!updateCenterFocusBatchId) {
      return;
    }
    const checkSeq = ++focusBatchCheckSeqRef.current;
    setUpdateCenterFocusState('checking');
    void fetchUpdates().then((snap) => {
      if (focusBatchCheckSeqRef.current === checkSeq) {
        setUpdateCenterFocusState(snap ? 'verified' : 'unverified');
      }
    });
  }, [fetchUpdates, updateCenterFocusBatchId]);

  const clearFocusedBatch = useCallback(() => {
    if (updateCenterFocusState === 'verified') {
      focusBatchCheckSeqRef.current += 1;
      setUpdateCenterFocusBatchId(null);
      setUpdateCenterFocusState('idle');
      return;
    }
    const checkSeq = ++focusBatchCheckSeqRef.current;
    setUpdateCenterFocusState('checking');
    void fetchUpdates().then((snap) => {
      if (snap) {
        setUpdateCenterFocusBatchId(null);
        setUpdateCenterFocusState('idle');
      } else if (focusBatchCheckSeqRef.current === checkSeq) {
        setUpdateCenterFocusState('unverified');
      }
    });
  }, [fetchUpdates, updateCenterFocusState]);

  const closeUpdateCenter = useCallback(() => {
    focusBatchCheckSeqRef.current += 1;
    setUpdateCenterOpen(false);
    setUpdateCenterFocusBatchId(null);
    setUpdateCenterFocusState('idle');
  }, []);

  return {
    updateCenterOpen,
    updateCenterFocusBatchId,
    updateCenterFocusState,
    confirmCheckIgnored,
    setConfirmCheckIgnored,
    updateSnapshot,
    checkingUpdatesAll,
    checkingTargetKey,
    ignoringTargetKey,
    batchUpdateBusy,
    reconnectingHub,
    autoUpdateSaving,
    autoUpdateError,
    resetUpdatesState,
    fetchUpdates,
    handleCheckAllUpdates,
    executeSingleUpdateCheck,
    requestSingleUpdateCheck,
    handleSetUpdateIgnore,
    handleStartBatchUpdate,
    handleCancelBatchUpdate,
    handleUpdateAutoConfig,
    openUpdateCenter,
    openUpdateCenterFromNotification,
    retryVerifyFocusedBatch,
    clearFocusedBatch,
    closeUpdateCenter,
  };
}
