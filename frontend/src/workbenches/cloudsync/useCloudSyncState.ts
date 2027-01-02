import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { FolderCreateSubfolderResponse } from '../../components/FolderBrowserModal';
import { useToast } from '../../components/NotificationCenterProvider';
import { EMPTY_NAS_DIRECTORIES } from '../../lib/folderBrowserState';
import {
  CLOUD_SYNC_PROVIDERS,
  type CloudLogoutRecoveryActionType,
  type CloudSyncAccountProfile,
  type CloudSyncHistoryEntry,
  type CloudSyncLogoutFailureType,
  type CloudSyncProviderId,
  type CloudSyncState,
  type CloudSyncTask,
  type CloudSyncTaskHistoryResponse,
  type CloudSyncViewPhase,
  createInitialCloudSyncState,
  executeCloudLogoutRecoveryAction,
  getActiveAccountTasks,
  openChangeAppIdFlow,
  resolveVerifyAppIdFailure,
  startVerifyAppId,
} from '../../lib/pluginWorkbenches';
import { encodeQrMatrix } from '../../lib/qrSvg';
import { useVisibilityPolling } from '../../lib/visibilityPolling';
import {
  formatBackendUnavailableMessage,
  resolveWorkbenchRuntimeContext,
  type WorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../../lib/workbenchClient';
import { normalizeCloudSyncTaskHistoryPayload } from './presentationModel';
import {
  CLOUDSYNC_TASK_POLL_INTERVAL_MS,
  hasActiveCloudSyncTasks,
  isValidCloudPhase,
  type LiveCloudDirectoriesPayload,
  type LiveCloudSyncStatusPayload,
} from './types';

export interface UseCloudSyncStateOptions {
  providerId: CloudSyncProviderId;
  onDefaultNasPathResolved: (dirs: readonly string[]) => void;
  onProviderReset: () => void;
}

export function useCloudSyncState({
  providerId,
  onDefaultNasPathResolved,
  onProviderReset,
}: UseCloudSyncStateOptions) {
  const providerMeta = CLOUD_SYNC_PROVIDERS[providerId];
  const toast = useToast();

  const [state, setState] = useState<CloudSyncState>(() =>
    createInitialCloudSyncState(providerId),
  );
  const [guideExpanded, setGuideExpanded] = useState<boolean>(false);
  const [hadPreviousConnection, setHadPreviousConnection] = useState<boolean>(false);
  const [historyModalTask, setHistoryModalTask] = useState<CloudSyncTask | null>(null);
  const [historyModalTriggerId, setHistoryModalTriggerId] = useState<string>('');
  const [historyEntries, setHistoryEntries] = useState<CloudSyncHistoryEntry[]>([]);
  const [historyPage, setHistoryPage] = useState<number>(1);
  const [historyTotal, setHistoryTotal] = useState<number>(0);
  const [historyTotalPages, setHistoryTotalPages] = useState<number>(1);
  const [historyLoading, setHistoryLoading] = useState<boolean>(false);
  const [historyError, setHistoryError] = useState<string | null>(null);
  const [logoutActionError, setLogoutActionError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [sessionEpoch, setSessionEpoch] = useState<number>(1);
  const [qrUrl, setQrUrl] = useState<string>('');
  const [cleanupIncomplete, setCleanupIncomplete] = useState<boolean>(false);
  const [poolReady, setPoolReady] = useState<boolean>(false);
  const [liveLoaded, setLiveLoaded] = useState<boolean>(false);
  const [nasDirectories, setNasDirectories] = useState<readonly string[]>(EMPTY_NAS_DIRECTORIES);
  const [loadingStatus, setLoadingStatus] = useState<boolean>(false);
  const [loadingDirectories, setLoadingDirectories] = useState<boolean>(false);
  const [dirLoadError, setDirLoadError] = useState<string | null>(null);
  const [mutationBusy, setMutationBusy] = useState<boolean>(false);

  const mountedRef = useRef<boolean>(true);
  const pollInFlightRef = useRef<boolean>(false);
  const statusControllerRef = useRef<AbortController | null>(null);
  const statusSeqRef = useRef<number>(0);
  const tasksControllerRef = useRef<AbortController | null>(null);
  const tasksSeqRef = useRef<number>(0);
  const activeAccountIdRef = useRef<string | null>(state.activeAccount?.accountId ?? null);
  const sessionEpochRef = useRef<number>(sessionEpoch);
  activeAccountIdRef.current = state.activeAccount?.accountId ?? null;
  sessionEpochRef.current = sessionEpoch;
  const qrPollControllerRef = useRef<AbortController | null>(null);
  const qrPollSeqRef = useRef<number>(0);
  const dirBrowseControllerRef = useRef<AbortController | null>(null);
  const dirBrowseSeqRef = useRef<number>(0);
  const historyControllerRef = useRef<AbortController | null>(null);
  const historySeqRef = useRef<number>(0);

  const onDefaultNasPathResolvedRef = useRef(onDefaultNasPathResolved);
  onDefaultNasPathResolvedRef.current = onDefaultNasPathResolved;
  const onProviderResetRef = useRef(onProviderReset);
  onProviderResetRef.current = onProviderReset;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      statusControllerRef.current?.abort();
      tasksControllerRef.current?.abort();
      qrPollControllerRef.current?.abort();
      dirBrowseControllerRef.current?.abort();
      historyControllerRef.current?.abort();
    };
  }, []);

  const invalidatePendingStatus = useCallback(() => {
    statusSeqRef.current += 1;
    tasksSeqRef.current += 1;
    statusControllerRef.current?.abort();
    statusControllerRef.current = null;
    tasksControllerRef.current?.abort();
    tasksControllerRef.current = null;
    if (mountedRef.current) {
      setLoadingStatus(false);
    }
  }, []);

  const invalidatePendingQrPoll = useCallback(() => {
    qrPollSeqRef.current += 1;
    qrPollControllerRef.current?.abort();
    qrPollControllerRef.current = null;
    pollInFlightRef.current = false;
  }, []);

  const invalidatePendingDirBrowse = useCallback(() => {
    dirBrowseSeqRef.current += 1;
    dirBrowseControllerRef.current?.abort();
    dirBrowseControllerRef.current = null;
    if (mountedRef.current) {
      setLoadingDirectories(false);
    }
  }, []);

  const applyServerStatus = useCallback(
    (payload: LiveCloudSyncStatusPayload, opts?: { preserveAppIdInput?: boolean }) => {
      const nextPhase: CloudSyncViewPhase = isValidCloudPhase(payload.phase)
        ? payload.phase
        : 'unconfigured';
      const nextSavedAppId = typeof payload.savedAppId === 'string' ? payload.savedAppId : '';
      const rawAccount = payload.activeAccount;
      const nextAccount: CloudSyncAccountProfile | null =
        rawAccount && typeof rawAccount.accountId === 'string' && rawAccount.accountId
          ? {
              accountId: rawAccount.accountId,
              accountName: typeof rawAccount.accountName === 'string' ? rawAccount.accountName : rawAccount.accountId,
              quotaUsedText: typeof rawAccount.quotaUsedText === 'string' ? rawAccount.quotaUsedText : '—',
              quotaTotalText: typeof rawAccount.quotaTotalText === 'string' ? rawAccount.quotaTotalText : '—',
              completedPaths: Array.isArray(rawAccount.completedPaths) ? rawAccount.completedPaths : [],
            }
          : null;
      const nextTasks = Array.isArray(payload.tasks) ? payload.tasks : [];

      if (typeof payload.sessionEpoch === 'number' && payload.sessionEpoch >= 1) {
        setSessionEpoch(payload.sessionEpoch);
      }
      setQrUrl(typeof payload.qrUrl === 'string' ? payload.qrUrl : '');
      setCleanupIncomplete(Boolean(payload.cleanupIncomplete));
      if (typeof payload.poolReady === 'boolean') {
        setPoolReady(payload.poolReady);
      }
      setLiveLoaded(true);
      setHadPreviousConnection(Boolean(nextAccount || nextSavedAppId));

      setState((prev) => {
        const nextKnown = nextAccount
          ? { ...prev.knownAccounts, [nextAccount.accountId]: nextAccount }
          : prev.knownAccounts;
        const nextTasksByAcct = nextAccount
          ? { ...prev.tasksByAccountId, [nextAccount.accountId]: nextTasks }
          : prev.tasksByAccountId;
        const keepModalOpen = nextPhase === 'connected' && prev.logoutModalOpen;
        return {
          ...prev,
          phase: nextPhase,
          savedAppId: nextSavedAppId,
          appIdInput:
            opts?.preserveAppIdInput && prev.phase === 'changing_app_id'
              ? prev.appIdInput
              : nextSavedAppId || prev.appIdInput,
          appIdVerifyError: null,
          isVerifyingAppId: false,
          qrCodeToken: typeof payload.qrCodeToken === 'string' ? payload.qrCodeToken : '',
          qrExpired: Boolean(payload.qrExpired),
          activeAccount: nextAccount,
          knownAccounts: nextKnown,
          tasksByAccountId: nextTasksByAcct,
          exceptionType: payload.exceptionType ?? null,
          logoutModalOpen: keepModalOpen ? prev.logoutModalOpen : false,
          logoutBusy: false,
          logoutFailure: keepModalOpen ? prev.logoutFailure : null,
        };
      });
    },
    [],
  );

  const fetchLiveStatus = useCallback(async (): Promise<boolean> => {
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      return false;
    }
    statusControllerRef.current?.abort();
    const controller = new AbortController();
    statusControllerRef.current = controller;
    const reqSeq = ++statusSeqRef.current;
    setLoadingStatus(true);
    try {
      const [statusRes, dirRes] = await Promise.all([
        workbenchApiGet<LiveCloudSyncStatusPayload>(ctx, '/api/status', { signal: controller.signal }),
        workbenchApiGet<LiveCloudDirectoriesPayload>(ctx, '/api/directories', { signal: controller.signal }),
      ]);
      if (controller.signal.aborted || reqSeq !== statusSeqRef.current || !mountedRef.current) {
        return false;
      }

      if (dirRes.ok && dirRes.data && dirRes.data.ok === true && Array.isArray(dirRes.data.directories)) {
        const dirs = dirRes.data.directories.filter(
          (d): d is string => typeof d === 'string' && d.trim().length > 0,
        );
        setNasDirectories(dirs);
        onDefaultNasPathResolvedRef.current(dirs);
      }

      if (!statusRes.ok || !statusRes.data || statusRes.data.ok !== true) {
        setActionError(statusRes.error ?? `读取${providerMeta.providerName}状态失败。`);
        return false;
      }

      setActionError(null);
      applyServerStatus(statusRes.data, { preserveAppIdInput: true });
      return true;
    } finally {
      if (statusControllerRef.current === controller) {
        statusControllerRef.current = null;
      }
      if (reqSeq === statusSeqRef.current && mountedRef.current) {
        setLoadingStatus(false);
      }
    }
  }, [applyServerStatus, providerId, providerMeta.providerName]);

  const fetchLiveTasks = useCallback(
    async (opts?: {
      signal?: AbortSignal;
      silent?: boolean;
      advanceStatusSeq?: boolean;
    }): Promise<CloudSyncTask[] | null> => {
      const ctx = resolveWorkbenchRuntimeContext(providerId);
      const expectedAccountId = activeAccountIdRef.current;
      const expectedEpoch = sessionEpochRef.current;
      if (!ctx || !expectedAccountId) {
        return null;
      }
      if (opts?.advanceStatusSeq) {
        statusSeqRef.current += 1;
        statusControllerRef.current?.abort();
        statusControllerRef.current = null;
        if (mountedRef.current) {
          setLoadingStatus(false);
        }
      }
      tasksControllerRef.current?.abort();
      const controller = new AbortController();
      tasksControllerRef.current = controller;
      const onExternalAbort = () => {
        controller.abort();
      };
      if (opts?.signal) {
        if (opts.signal.aborted) {
          controller.abort();
        } else {
          opts.signal.addEventListener('abort', onExternalAbort, { once: true });
        }
      }
      const reqStatusSeq = statusSeqRef.current;
      const reqTaskSeq = ++tasksSeqRef.current;
      try {
        const res = await workbenchApiGet<{ ok?: boolean; tasks?: CloudSyncTask[] }>(
          ctx,
          '/api/tasks',
          { signal: controller.signal },
        );
        if (
          controller.signal.aborted ||
          !mountedRef.current ||
          reqTaskSeq !== tasksSeqRef.current ||
          reqStatusSeq !== statusSeqRef.current ||
          activeAccountIdRef.current !== expectedAccountId ||
          sessionEpochRef.current !== expectedEpoch
        ) {
          return null;
        }
        if (!res.ok || !res.data || res.data.ok !== true || !Array.isArray(res.data.tasks)) {
          if (!opts?.silent) {
            setActionError(res.error ?? `读取${providerMeta.providerName}任务列表失败。`);
          }
          return null;
        }
        const nextTasks = res.data.tasks.filter(
          (task) => !task.accountId || task.accountId === expectedAccountId,
        );
        setState((prev) => {
          if (prev.activeAccount?.accountId !== expectedAccountId) {
            return prev;
          }
          return {
            ...prev,
            tasksByAccountId: {
              ...prev.tasksByAccountId,
              [expectedAccountId]: nextTasks,
            },
          };
        });
        if (!opts?.silent) {
          setActionError(null);
        }
        return nextTasks;
      } finally {
        opts?.signal?.removeEventListener('abort', onExternalAbort);
        if (tasksControllerRef.current === controller) {
          tasksControllerRef.current = null;
        }
      }
    },
    [providerId, providerMeta.providerName],
  );

  useEffect(() => {
    setState(createInitialCloudSyncState(providerId));
    setGuideExpanded(false);
    setHadPreviousConnection(false);
    onProviderResetRef.current();
    setHistoryModalTask(null);
    setHistoryEntries([]);
    setHistoryPage(1);
    setHistoryTotal(0);
    setHistoryTotalPages(1);
    setHistoryError(null);
    setLogoutActionError(null);
    setActionError(null);
    setSessionEpoch(1);
    setQrUrl('');
    setCleanupIncomplete(false);
    setPoolReady(false);
    setLiveLoaded(false);
    setNasDirectories(EMPTY_NAS_DIRECTORIES);
    setDirLoadError(null);
    void fetchLiveStatus();
    return () => {
      invalidatePendingStatus();
      invalidatePendingQrPoll();
      invalidatePendingDirBrowse();
    };
  }, [
    providerId,
    fetchLiveStatus,
    invalidatePendingStatus,
    invalidatePendingQrPoll,
    invalidatePendingDirBrowse,
  ]);

  const activeTasks = getActiveAccountTasks(state);
  const hasActiveTasks =
    state.phase === 'connected' &&
    Boolean(state.activeAccount) &&
    hasActiveCloudSyncTasks(activeTasks);

  const pollCloudSyncTasks = useCallback(
    async (signal: AbortSignal) => {
      const nextTasks = await fetchLiveTasks({ signal, silent: true });
      if (nextTasks !== null) {
        return hasActiveCloudSyncTasks(nextTasks);
      }
      return true;
    },
    [fetchLiveTasks],
  );

  useVisibilityPolling({
    enabled: hasActiveTasks && !loadingStatus && !mutationBusy,
    intervalMs: CLOUDSYNC_TASK_POLL_INTERVAL_MS,
    poll: pollCloudSyncTasks,
  });

  const liveQrMatrix = useMemo(() => {
    if (!qrUrl || qrUrl.startsWith('data:image/')) {
      return null;
    }
    return encodeQrMatrix(qrUrl);
  }, [qrUrl]);

  const handlePollQrSession = useCallback(
    async (ctxOverride?: WorkbenchRuntimeContext) => {
      if (pollInFlightRef.current) {
        return;
      }
      const ctx = ctxOverride ?? resolveWorkbenchRuntimeContext(providerId);
      if (!ctx) {
        return;
      }
      qrPollControllerRef.current?.abort();
      const controller = new AbortController();
      qrPollControllerRef.current = controller;
      const seq = ++qrPollSeqRef.current;
      pollInFlightRef.current = true;
      try {
        const res = await workbenchApiPost<LiveCloudSyncStatusPayload>(
          ctx,
          '/api/auth/qr/poll',
          {},
          { signal: controller.signal },
        );
        if (controller.signal.aborted || seq !== qrPollSeqRef.current || !mountedRef.current) {
          return;
        }
        if (!res.ok || !res.data || res.data.ok !== true) {
          return;
        }
        applyServerStatus(res.data);
        if (res.data.pollStatus === 'authorized' && res.data.activeAccount) {
          toast(`已完成扫码授权：${res.data.activeAccount.accountName}`);
        } else if (res.data.pollStatus === 'expired') {
          toast(`${providerMeta.providerName}授权二维码已过期，请点击重新获取。`);
        }
      } finally {
        if (qrPollControllerRef.current === controller) {
          qrPollControllerRef.current = null;
          pollInFlightRef.current = false;
        }
      }
    },
    [applyServerStatus, providerId, providerMeta.providerName, toast],
  );

  useEffect(() => {
    if (
      state.phase !== 'qr_connecting' ||
      state.qrExpired ||
      !state.qrCodeToken
    ) {
      return;
    }
    const timer = window.setInterval(() => {
      void handlePollQrSession();
    }, 3000);
    return () => {
      window.clearInterval(timer);
      invalidatePendingQrPoll();
    };
  }, [
    handlePollQrSession,
    invalidatePendingQrPoll,
    state.phase,
    state.qrCodeToken,
    state.qrExpired,
  ]);

  const handleStartLiveQrSession = async (ctx: WorkbenchRuntimeContext) => {
    invalidatePendingStatus();
    invalidatePendingQrPoll();
    setMutationBusy(true);
    setActionError(null);
    try {
      const res = await workbenchApiPost<LiveCloudSyncStatusPayload>(ctx, '/api/auth/qr/start', {});
      if (!mountedRef.current) return;
      if (!res.ok || !res.data || res.data.ok !== true) {
        setActionError(res.error ?? `刷新${providerMeta.providerName}扫码授权码失败。`);
        return;
      }
      applyServerStatus(res.data);
      toast(`已刷新${providerMeta.providerName}授权二维码，请使用手机客户端扫码登录。`);
    } finally {
      if (mountedRef.current) {
        setMutationBusy(false);
      }
    }
  };

  const handleOpenChangeAppId = () => {
    invalidatePendingQrPoll();
    setActionError(null);
    setHadPreviousConnection(state.phase === 'connected' || Boolean(state.activeAccount));
    setState((prev) => openChangeAppIdFlow(prev));
  };

  const handleVerifyAndContinue = async () => {
    invalidatePendingStatus();
    invalidatePendingQrPoll();
    setActionError(null);
    const raw = state.appIdInput.trim();
    setState((prev) => startVerifyAppId(prev, raw));

    if (!raw) {
      setState((prev) => resolveVerifyAppIdFailure(prev, 'invalid_app_id'));
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      setState((prev) => resolveVerifyAppIdFailure(prev, 'network_error'));
      setActionError(formatBackendUnavailableMessage(`${providerMeta.providerName} App ID 服务端预校验`));
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<LiveCloudSyncStatusPayload>(ctx, '/api/appid/verify', {
        appId: raw,
      });
      if (!mountedRef.current) return;
      if (!res.ok || !res.data || res.data.ok !== true) {
        const isInvalid =
          res.status === 400 ||
          res.errorCode === 'INVALID_APP_ID' ||
          res.errorCode === 'invalid_app_id';
        setState((prev) =>
          resolveVerifyAppIdFailure(prev, isInvalid ? 'invalid_app_id' : 'network_error'),
        );
        setActionError(res.error ?? `${providerMeta.providerName} App ID 校验失败。`);
        return;
      }
      applyServerStatus(res.data);
      toast(`App ID「${raw}」已通过服务端校验并保存，请扫描下方二维码登录。`);
    } finally {
      if (mountedRef.current) {
        setMutationBusy(false);
      }
    }
  };

  const handleExceptionPrimaryAction = async (
    action: 'change_app_id' | 'rescan_qr' | 'retry_connect',
  ) => {
    setActionError(null);
    if (action === 'change_app_id') {
      handleOpenChangeAppId();
      return;
    }
    if (action === 'rescan_qr') {
      const ctx = resolveWorkbenchRuntimeContext(providerId);
      if (!ctx) {
        setActionError(formatBackendUnavailableMessage(`重新获取${providerMeta.providerName}扫码授权码`));
        return;
      }
      await handleStartLiveQrSession(ctx);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      setActionError(formatBackendUnavailableMessage(`${providerMeta.providerName}连接重连`));
      return;
    }
    invalidatePendingStatus();
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<LiveCloudSyncStatusPayload>(
        ctx,
        '/api/auth/health-check',
        {},
      );
      if (!mountedRef.current) return;
      if (!res.ok || !res.data || res.data.ok !== true) {
        setActionError(res.error ?? `重试连接${providerMeta.providerName}失败。`);
        return;
      }
      applyServerStatus(res.data);
      toast(`已重新检查${providerMeta.providerName}连接状态。`);
    } finally {
      if (mountedRef.current) {
        setMutationBusy(false);
      }
    }
  };

  const runLiveLogout = async (
    actionType: 'logout' | 'continue_cleanup',
    wipeLocalData: boolean,
  ) => {
    if (state.logoutBusy) {
      return;
    }
    invalidatePendingStatus();
    setLogoutActionError(null);
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx || !state.activeAccount) {
      const errMsg = '当前缺少云盘后端会话上下文，无法确认退出状态。';
      setState((prev) => ({
        ...prev,
        logoutBusy: false,
        logoutFailure: 'timeout_unknown',
      }));
      setLogoutActionError(errMsg);
      return;
    }
    setState((prev) => ({ ...prev, logoutBusy: true, logoutFailure: null }));
    try {
      const res = await workbenchApiPost<LiveCloudSyncStatusPayload>(ctx, '/api/auth/logout', {
        wipeLocalData,
        actionType,
        expectedAccountId: state.activeAccount.accountId,
        expectedSessionEpoch: sessionEpoch,
      });
      if (!mountedRef.current) return;
      if (res.data && typeof res.data.sessionEpoch === 'number' && res.data.sessionEpoch >= 1) {
        setSessionEpoch(res.data.sessionEpoch);
      }
      if (!res.ok || !res.data || res.data.ok !== true) {
        const rawFail = res.data?.logoutFailure;
        const mappedFailure: CloudSyncLogoutFailureType =
          rawFail === 'cleanup_incomplete' || rawFail === 'pause_failed'
            ? rawFail
            : 'timeout_unknown';
        setState((prev) => ({
          ...prev,
          logoutBusy: false,
          logoutFailure: mappedFailure,
        }));
        const errMsg = res.data?.error ?? res.error;
        if (errMsg) {
          setLogoutActionError(errMsg);
        }
        return;
      }
      setLogoutActionError(null);
      applyServerStatus(res.data);
      toast(
        wipeLocalData
          ? `已清理本地同步任务、断点与缓存，并安全退出${providerMeta.providerName}账号。`
          : `已暂停同步任务并保留断点进度，已退出${providerMeta.providerName}账号。`,
      );
    } finally {
      if (mountedRef.current) {
        setState((prev) => (prev.logoutBusy ? { ...prev, logoutBusy: false } : prev));
      }
    }
  };

  const handleConfirmLogout = async () => {
    await runLiveLogout('logout', state.logoutWipeLocalData);
  };

  const handleLogoutRecoveryAction = async (actionType: CloudLogoutRecoveryActionType) => {
    if (state.logoutBusy) {
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      setLogoutActionError('缺少云盘后端会话上下文，请刷新页面后重试。');
      return;
    }
    if (actionType === 'refresh_status') {
      invalidatePendingStatus();
      setLogoutActionError(null);
      setState((prev) => ({ ...prev, logoutBusy: true }));
      try {
        const res = await workbenchApiGet<LiveCloudSyncStatusPayload>(ctx, '/api/auth/reconcile');
        if (!mountedRef.current) return;
        if (!res.ok || !res.data || res.data.ok !== true) {
          setLogoutActionError(res.error ?? '对账查询失败，请稍后重试。');
          return;
        }
        const recStatus = res.data.reconciliationStatus ?? 'unavailable';
        const previewOutcome = executeCloudLogoutRecoveryAction(state, 'refresh_status', {
          reconciliationStatus: recStatus,
        });
        setState((prev) => {
          const next = executeCloudLogoutRecoveryAction(prev, 'refresh_status', {
            reconciliationStatus: recStatus,
          }).state;
          return next.logoutModalOpen ? { ...next, logoutBusy: true } : next;
        });
        toast(previewOutcome.notice);
        await fetchLiveStatus();
      } finally {
        if (mountedRef.current) {
          setState((prev) => (prev.logoutBusy ? { ...prev, logoutBusy: false } : prev));
        }
      }
      return;
    }
    if (actionType === 'continue_cleanup') {
      await runLiveLogout('continue_cleanup', true);
      return;
    }
    await runLiveLogout('logout', state.logoutWipeLocalData);
  };

  const fetchTaskHistory = useCallback(
    async (taskId: string, page: number) => {
      const ctx = resolveWorkbenchRuntimeContext(providerId);
      if (!ctx) {
        setHistoryError(formatBackendUnavailableMessage('读取传输历史'));
        return;
      }
      historyControllerRef.current?.abort();
      const controller = new AbortController();
      historyControllerRef.current = controller;
      const seq = ++historySeqRef.current;
      setHistoryLoading(true);
      setHistoryError(null);
      try {
        const qs = `?taskId=${encodeURIComponent(taskId)}&page=${page}&pageSize=20`;
        const res = await workbenchApiGet<CloudSyncTaskHistoryResponse>(
          ctx,
          `/api/tasks/history${qs}`,
          { signal: controller.signal },
        );
        if (controller.signal.aborted || seq !== historySeqRef.current || !mountedRef.current) {
          return;
        }
        const normalized = res.ok ? normalizeCloudSyncTaskHistoryPayload(res.data, page) : null;
        if (!normalized) {
          setHistoryError(res.error ?? '读取传输历史失败。');
          return;
        }
        setHistoryEntries(normalized.entries);
        setHistoryPage(normalized.page);
        setHistoryTotal(normalized.total);
        setHistoryTotalPages(normalized.totalPages);
      } finally {
        if (historyControllerRef.current === controller) {
          historyControllerRef.current = null;
        }
        if (seq === historySeqRef.current && mountedRef.current) {
          setHistoryLoading(false);
        }
      }
    },
    [providerId],
  );

  const handleOpenHistoryModal = (task: CloudSyncTask) => {
    setHistoryModalTask(task);
    setHistoryModalTriggerId(`cloudsync-task-history-${task.id}`);
    setHistoryEntries([]);
    setHistoryPage(1);
    setHistoryTotal(0);
    setHistoryTotalPages(1);
    setHistoryError(null);
    void fetchTaskHistory(task.id, 1);
  };

  const handleCloseHistoryModal = () => {
    historyControllerRef.current?.abort();
    historyControllerRef.current = null;
    setHistoryModalTask(null);
    setHistoryError(null);
  };

  const handleBrowseNasDirectory = async (dirPath: string) => {
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      return;
    }
    dirBrowseControllerRef.current?.abort();
    const controller = new AbortController();
    dirBrowseControllerRef.current = controller;
    const seq = ++dirBrowseSeqRef.current;
    setLoadingDirectories(true);
    setDirLoadError(null);
    try {
      const qs = dirPath ? `?parent=${encodeURIComponent(dirPath)}` : '';
      const res = await workbenchApiGet<LiveCloudDirectoriesPayload>(ctx, `/api/directories${qs}`, {
        signal: controller.signal,
      });
      if (controller.signal.aborted || seq !== dirBrowseSeqRef.current || !mountedRef.current) {
        return;
      }
      if (!res.ok || !res.data || res.data.ok !== true) {
        if (res.errorCode !== 'ABORTED') {
          setDirLoadError(res.error ?? '读取 NAS 目录失败');
        }
        return;
      }
      const fetched = Array.isArray(res.data.directories)
        ? res.data.directories.filter((d): d is string => typeof d === 'string' && d.trim().length > 0)
        : [];
      setNasDirectories((prev) => Array.from(new Set([...prev, ...fetched])));
    } finally {
      if (dirBrowseControllerRef.current === controller) {
        dirBrowseControllerRef.current = null;
      }
      if (seq === dirBrowseSeqRef.current && mountedRef.current) {
        setLoadingDirectories(false);
      }
    }
  };

  const handleCreateNasSubfolder = async (
    parentPath: string,
    name: string,
  ): Promise<FolderCreateSubfolderResponse> => {
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      return { ok: false, error: '缺少真实云同步后端会话上下文。' };
    }
    const res = await workbenchApiPost<LiveCloudDirectoriesPayload>(
      ctx,
      '/api/directories/mkdir',
      { parentPath, name },
    );
    if (!res.ok || !res.data || res.data.ok !== true) {
      return { ok: false, error: res.error ?? '创建子目录失败。' };
    }
    const createdPath = typeof res.data.path === 'string' ? res.data.path : undefined;
    const updatedDirs = Array.isArray(res.data.directories)
      ? res.data.directories.filter((d): d is string => typeof d === 'string' && d.trim().length > 0)
      : [];
    const merged = Array.from(
      new Set([...nasDirectories, ...updatedDirs, ...(createdPath ? [createdPath] : [])]),
    );
    setNasDirectories(merged);
    return { ok: true, path: createdPath, directories: merged };
  };

  return {
    providerMeta,
    toast,
    mountedRef,
    state,
    setState,
    activeTasks,
    guideExpanded,
    setGuideExpanded,
    hadPreviousConnection,
    sessionEpoch,
    qrUrl,
    liveQrMatrix,
    cleanupIncomplete,
    poolReady,
    liveLoaded,
    nasDirectories,
    loadingStatus,
    loadingDirectories,
    dirLoadError,
    mutationBusy,
    setMutationBusy,
    actionError,
    setActionError,
    logoutActionError,
    setLogoutActionError,
    historyModalTask,
    historyModalTriggerId,
    historyEntries,
    historyPage,
    historyTotal,
    historyTotalPages,
    historyLoading,
    historyError,
    invalidatePendingDirBrowse,
    fetchLiveStatus,
    fetchLiveTasks,
    fetchTaskHistory,
    handlePollQrSession,
    handleStartLiveQrSession,
    handleOpenChangeAppId,
    handleVerifyAndContinue,
    handleExceptionPrimaryAction,
    handleConfirmLogout,
    handleLogoutRecoveryAction,
    handleOpenHistoryModal,
    handleCloseHistoryModal,
    handleBrowseNasDirectory,
    handleCreateNasSubfolder,
  };
}
