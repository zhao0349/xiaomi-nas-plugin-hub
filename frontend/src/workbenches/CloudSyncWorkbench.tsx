import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ConfirmActionModal, useConfirmAction } from '../components/ConfirmActionModal';
import { FolderBrowserModal } from '../components/FolderBrowserModal';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import { useToast } from '../components/NotificationCenterProvider';
import { ProgressBar } from '../components/ProgressBar';
import { resolveTaskProgressPresentation } from '../lib/taskProgressState';
import {
  CLOUD_SYNC_PROVIDERS,
  type CloudLogoutRecoveryActionType,
  type CloudSyncLogoutFailureType,
  type CloudSyncProviderId,
  type CloudSyncState,
  type CloudSyncTask,
  createInitialCloudSyncState,
  executeCloudLogoutRecoveryAction,
  getActiveAccountTasks,
  openChangeAppIdFlow,
  openCloudLogoutModal,
  resolveVerifyAppIdFailure,
  startVerifyAppId,
} from '../lib/pluginWorkbenches';
import { formatCloudSyncTaskRuleSummary } from './cloudsync/presentationModel';
import { encodeQrMatrix } from '../lib/qrSvg';
import { useVisibilityPolling } from '../lib/visibilityPolling';
import {
  formatBackendUnavailableMessage,
  resolveWorkbenchRuntimeContext,
  type WorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../lib/workbenchClient';
import { CloudSyncHistoryModal } from './cloudsync/CloudSyncHistoryModal';
import { CloudSyncLogoutModal } from './cloudsync/CloudSyncLogoutModal';
import {
  CloudSyncAppIdConfigView,
  CloudSyncConnectedHeader,
  CloudSyncExceptionView,
  CloudSyncQrConnectingView,
} from './cloudsync/CloudSyncSetupViews';
import { CloudSyncTaskEditorModal } from './cloudsync/CloudSyncTaskEditorModal';
import {
  applyCloudSyncServerStatusToState,
  CLOUDSYNC_TASK_POLL_INTERVAL_MS,
  hasActiveCloudSyncTasks,
  normalizeLiveAccount,
  type LiveCloudDirectoriesPayload,
  type LiveCloudSyncStatusPayload,
} from './cloudsync/types';
import { useCloudSyncTaskController } from './cloudsync/useCloudSyncTaskController';

export { CLOUDSYNC_TASK_POLL_INTERVAL_MS, hasActiveCloudSyncTasks };

export interface CloudSyncWorkbenchProps {
  providerId: CloudSyncProviderId;
}

export const CloudSyncWorkbench: React.FC<CloudSyncWorkbenchProps> = ({
  providerId,
}) => {
  const providerMeta = CLOUD_SYNC_PROVIDERS[providerId];
  const confirmAction = useConfirmAction();
  const [state, setState] = useState<CloudSyncState>(() =>
    createInitialCloudSyncState(providerId),
  );
  const [guideExpanded, setGuideExpanded] = useState<boolean>(false);
  const [hadPreviousConnection, setHadPreviousConnection] = useState<boolean>(false);
  const [logoutActionError, setLogoutActionError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const toast = useToast();
  const [sessionEpoch, setSessionEpoch] = useState<number>(1);
  const [qrUrl, setQrUrl] = useState<string>('');
  const [cleanupIncomplete, setCleanupIncomplete] = useState<boolean>(false);
  const [poolReady, setPoolReady] = useState<boolean>(false);
  const [liveLoaded, setLiveLoaded] = useState<boolean>(false);
  const [loadingStatus, setLoadingStatus] = useState<boolean>(false);
  const [mutationBusy, setMutationBusy] = useState<boolean>(false);

  const mountedRef = useRef<boolean>(true);
  const containerRef = useRef<HTMLDivElement | null>(null);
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
  const abortAllTaskRequestsRef = useRef<() => void>(() => {});
  const onDirectoriesLoadedRef = useRef<(dirs: string[]) => void>(() => {});

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      statusControllerRef.current?.abort();
      tasksControllerRef.current?.abort();
      qrPollControllerRef.current?.abort();
      abortAllTaskRequestsRef.current();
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

  const applyServerStatus = useCallback(
    (payload: LiveCloudSyncStatusPayload, opts?: { preserveAppIdInput?: boolean }) => {
      const nextSavedAppId = typeof payload.savedAppId === 'string' ? payload.savedAppId : '';
      const nextAccount = normalizeLiveAccount(payload.activeAccount);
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

      setState((prev) =>
        applyCloudSyncServerStatusToState(prev, payload, nextAccount, nextTasks, opts),
      );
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
        onDirectoriesLoadedRef.current(dirs);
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


  const taskCtrl = useCloudSyncTaskController({
    providerId,
    state,
    sessionEpoch,
    mutationBusy,
    setMutationBusy,
    setActionError,
    mountedRef,
    containerRef,
    fetchLiveTasks,
    toast,
  });
  const {
    handleOpenCreateTaskModal,
    handleOpenEditTaskModal,
    handleOpenHistoryModal,
    handleTaskAction,
    invalidatePendingDirBrowse,
    resetForProviderChange,
  } = taskCtrl;
  abortAllTaskRequestsRef.current = taskCtrl.abortAllTaskRequests;
  onDirectoriesLoadedRef.current = (dirs) => {
    taskCtrl.setNasDirectories(dirs);
    taskCtrl.setNewTaskNasPath((prev) => (prev && dirs.includes(prev) ? prev : prev || dirs[0] || ''));
  };

  useEffect(() => {
    setState(createInitialCloudSyncState(providerId));
    setGuideExpanded(false);
    setHadPreviousConnection(false);
    setLogoutActionError(null);
    setActionError(null);
    setSessionEpoch(1);
    setQrUrl('');
    setCleanupIncomplete(false);
    setPoolReady(false);
    setLiveLoaded(false);
    resetForProviderChange();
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
    resetForProviderChange,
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
    // retry_connect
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


  return (
    <div ref={containerRef} className="hg-workbench-stack" data-testid={`cloudsync-workbench-${providerId}`}>
      {actionError ? (
        <div className="hg-modal-danger-box" role="alert" data-testid="cloudsync-action-error">
          {actionError}
        </div>
      ) : null}

      <section className="hg-dm-panel" data-testid="cloudsync-top-card">
        {state.phase === 'unconfigured' || state.phase === 'changing_app_id' ? (
          <CloudSyncAppIdConfigView
            providerId={providerId}
            state={state}
            setState={setState}
            hadPreviousConnection={hadPreviousConnection}
            guideExpanded={guideExpanded}
            setGuideExpanded={setGuideExpanded}
            loadingStatus={loadingStatus}
            mutationBusy={mutationBusy}
            onRefreshStatus={() => void fetchLiveStatus()}
            onVerifyAndContinue={() => void handleVerifyAndContinue()}
          />
        ) : null}

        {state.phase === 'qr_connecting' ? (
          <CloudSyncQrConnectingView
            providerId={providerId}
            state={state}
            qrUrl={qrUrl}
            liveQrMatrix={liveQrMatrix}
            mutationBusy={mutationBusy}
            onOpenChangeAppId={handleOpenChangeAppId}
            onPollQrSession={() => void handlePollQrSession()}
            onStartLiveQrSession={(ctx) => void handleStartLiveQrSession(ctx)}
            onSetActionError={setActionError}
          />
        ) : null}

        {state.phase === 'connected' && state.activeAccount ? (
          <CloudSyncConnectedHeader
            providerId={providerId}
            state={state}
            loadingStatus={loadingStatus}
            mutationBusy={mutationBusy}
            cleanupIncomplete={cleanupIncomplete}
            liveLoaded={liveLoaded}
            poolReady={poolReady}
            onRefreshStatus={() => void fetchLiveStatus()}
            onOpenChangeAppId={handleOpenChangeAppId}
            onOpenLogoutModal={() => {
              setLogoutActionError(null);
              setState((prev) => openCloudLogoutModal(prev));
            }}
            onOpenCreateTaskModal={handleOpenCreateTaskModal}
          />
        ) : null}

        {state.phase === 'exception' && state.exceptionType ? (
          <CloudSyncExceptionView
            providerId={providerId}
            state={state}
            loadingStatus={loadingStatus}
            mutationBusy={mutationBusy}
            onRefreshStatus={() => void fetchLiveStatus()}
            onPrimaryAction={(action) => void handleExceptionPrimaryAction(action)}
          />
        ) : null}
      </section>

      {/* Bottom Sync Task List Area (Strict Account Isolation) */}
      <section className="hg-dm-panel" data-testid="cloudsync-tasks-panel">
        <div className="hg-dm-panel-head">
          <div className="hg-dm-panel-title-wrap">
            <span className="hg-dm-section-icon">
              <HyperGlassIcon name="folder" size={18} />
            </span>
            <div>
              <h2 className="hg-dm-panel-title">同步任务列表</h2>
            </div>
          </div>
        </div>

        {state.phase !== 'connected' || !state.activeAccount ? (
          <div className="hg-modal-info-box" style={{ textAlign: 'center', padding: '24px 16px' }} data-testid="cloudsync-unconnected-tasks-placeholder">
            连接账号后查看同步任务
          </div>
        ) : activeTasks.length === 0 ? (
          <div className="hg-modal-info-box" style={{ textAlign: 'center', padding: '24px 16px' }} data-testid="cloudsync-empty-account-tasks">
            还没有同步任务
          </div>
        ) : (
          <div className="hg-dm-docker-list" data-testid="cloudsync-account-task-list">
            {activeTasks.map((task) => {
              const progress = resolveTaskProgressPresentation(task.percent, task.serverConfirmedCompleted, task.status);
              const ruleChips = formatCloudSyncTaskRuleSummary(task);
              const tonePillClass =
                progress.tone === 'success' ? 'hg-pill-ok'
                : progress.tone === 'warning' ? 'hg-pill-warn'
                : progress.tone === 'danger' ? 'hg-pill-danger'
                : 'hg-pill-system';
              return (
                <div key={task.id} className="hg-dm-drive-card" data-testid={`cloudsync-task-card-${task.id}`}>
                  <div className="hg-dm-drive-head">
                    <div className="hg-dm-drive-title-group">
                      <span className="hg-dm-drive-dev">{task.name}</span>
                      <span className="hg-dm-drive-model hg-tabular-nums">
                        {task.direction === 'bidirectional'
                          ? `NAS (${task.nasPath}) ⇄ ${providerMeta.providerName} (${task.cloudPath})`
                          : task.direction === 'upload'
                            ? `NAS (${task.nasPath}) → ${providerMeta.providerName} (${task.cloudPath})`
                            : `${providerMeta.providerName} (${task.cloudPath}) → NAS (${task.nasPath})`}
                      </span>
                      {ruleChips.length > 0 ? (
                        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginTop: 6 }} data-testid={`cloudsync-task-rules-${task.id}`}>
                          {ruleChips.map((chip) => (
                            <span key={chip} className="hg-status-chip hg-tabular-nums" style={{ fontSize: 11.5 }}>
                              {chip}
                            </span>
                          ))}
                        </div>
                      ) : null}
                    </div>
                    <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8 }}>
                      <span className={`hg-dm-status-pill ${tonePillClass}`} data-testid={`cloudsync-task-status-${task.id}`}>
                        {progress.statusText}
                      </span>
                      <button
                        type="button"
                        className="hg-btn hg-btn-sm"
                        disabled={mutationBusy}
                        onClick={() => void handleTaskAction(task.id, 'run_now')}
                        data-testid={`cloudsync-task-run-${task.id}`}
                      >
                        立即同步
                      </button>
                      <button
                        type="button"
                        className="hg-btn hg-btn-sm"
                        disabled={mutationBusy}
                        onClick={() =>
                          void handleTaskAction(
                            task.id,
                            task.status === 'paused' ? 'resume' : 'pause',
                          )
                        }
                        data-testid={`cloudsync-task-toggle-${task.id}`}
                      >
                        {task.status === 'paused' ? '继续' : '暂停'}
                      </button>
                      <button
                        id={`cloudsync-task-edit-${task.id}`}
                        type="button"
                        className="hg-btn hg-btn-sm"
                        disabled={mutationBusy}
                        onClick={() => handleOpenEditTaskModal(task)}
                        data-testid={`cloudsync-task-edit-${task.id}`}
                      >
                        编辑
                      </button>
                      <button
                        id={`cloudsync-task-history-${task.id}`}
                        type="button"
                        className="hg-btn hg-btn-sm"
                        disabled={mutationBusy}
                        onClick={() => handleOpenHistoryModal(task)}
                        data-testid={`cloudsync-task-history-${task.id}`}
                      >
                        历史
                      </button>
                      <button
                        id={`cloudsync-task-delete-${task.id}`}
                        type="button"
                        className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                        disabled={mutationBusy}
                        onClick={() => {
                          confirmAction.requestConfirm({
                            modalId: `cloudsync-confirm-delete-task-modal-${providerId}`,
                            title: '删除同步任务',
                            subtitle: `${task.name} · ${task.nasPath}`,
                            warning:
                              '删除后将移除该云盘同步任务配置并停止后续定时调度；小米 NAS 存储池与云端网盘中已存在的文件会完整保留，不会被删除。',
                            confirmLabel: '确认删除任务',
                            busyLabel: '正在删除任务…',
                            triggerElementId: `cloudsync-task-delete-${task.id}`,
                            onConfirm: () => handleTaskAction(task.id, 'delete'),
                          });
                        }}
                        data-testid={`cloudsync-task-delete-${task.id}`}
                      >
                        删除
                      </button>
                    </div>
                  </div>

                  <div className="hg-progress-wrap">
                    <div className="hg-progress-meta hg-tabular-nums">
                      <span>{task.lastRunText}</span>
                      <span>{progress.statusText}</span>
                    </div>
                    <ProgressBar
                      trackOnly
                      ariaLabel={`${task.name} 同步进度`}
                      model={{
                        kind: 'task',
                        fillPercent: progress.widthPercent,
                        tone:
                          progress.tone === 'success'
                            ? 'ok'
                            : progress.tone === 'warning'
                              ? 'warn'
                              : progress.tone === 'danger'
                                ? 'danger'
                                : 'primary',
                        valueLabel: progress.statusText,
                        statusLabel: null,
                        captionLabel: null,
                      }}
                    />
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </section>

      <CloudSyncLogoutModal
        providerId={providerId}
        state={state}
        setState={setState}
        logoutActionError={logoutActionError}
        setLogoutActionError={setLogoutActionError}
        onConfirmLogout={() => void handleConfirmLogout()}
        onRecoveryAction={(actionType) => void handleLogoutRecoveryAction(actionType)}
      />

      <CloudSyncTaskEditorModal
        providerId={providerId}
        isOpen={taskCtrl.newTaskModalOpen}
        editingTaskId={taskCtrl.editingTaskId}
        folderPickerOpen={taskCtrl.folderPickerOpen}
        mutationBusy={mutationBusy}
        taskModalTriggerId={taskCtrl.taskModalTriggerId}
        newTaskFormRef={taskCtrl.newTaskFormRef}
        newTaskErrorId={taskCtrl.newTaskErrorId}
        newTaskValidation={taskCtrl.newTaskValidation}
        newTaskName={taskCtrl.newTaskName}
        setNewTaskName={taskCtrl.setNewTaskName}
        newTaskDirection={taskCtrl.newTaskDirection}
        setNewTaskDirection={taskCtrl.setNewTaskDirection}
        newTaskConflictPolicy={taskCtrl.newTaskConflictPolicy}
        setNewTaskConflictPolicy={taskCtrl.setNewTaskConflictPolicy}
        newTaskNasPath={taskCtrl.newTaskNasPath}
        newTaskCloudPath={taskCtrl.newTaskCloudPath}
        setNewTaskCloudPath={taskCtrl.setNewTaskCloudPath}
        newTaskSchedule={taskCtrl.newTaskSchedule}
        setNewTaskSchedule={taskCtrl.setNewTaskSchedule}
        newTaskExcludeGlobs={taskCtrl.newTaskExcludeGlobs}
        setNewTaskExcludeGlobs={taskCtrl.setNewTaskExcludeGlobs}
        newTaskExcludeExtensions={taskCtrl.newTaskExcludeExtensions}
        setNewTaskExcludeExtensions={taskCtrl.setNewTaskExcludeExtensions}
        newTaskMaxFileSizeMb={taskCtrl.newTaskMaxFileSizeMb}
        setNewTaskMaxFileSizeMb={taskCtrl.setNewTaskMaxFileSizeMb}
        newTaskUploadLimitKbps={taskCtrl.newTaskUploadLimitKbps}
        setNewTaskUploadLimitKbps={taskCtrl.setNewTaskUploadLimitKbps}
        newTaskDownloadLimitKbps={taskCtrl.newTaskDownloadLimitKbps}
        setNewTaskDownloadLimitKbps={taskCtrl.setNewTaskDownloadLimitKbps}
        onOpenFolderPicker={() => taskCtrl.setFolderPickerOpen(true)}
        onClose={taskCtrl.handleCloseNewTaskModal}
        onSave={() => void taskCtrl.handleSaveSyncTask()}
      />

      <CloudSyncHistoryModal
        providerId={providerId}
        historyModalTask={taskCtrl.historyModalTask}
        historyModalTriggerId={taskCtrl.historyModalTriggerId}
        historyEntries={taskCtrl.historyEntries}
        historyPage={taskCtrl.historyPage}
        historyTotal={taskCtrl.historyTotal}
        historyTotalPages={taskCtrl.historyTotalPages}
        historyLoading={taskCtrl.historyLoading}
        historyError={taskCtrl.historyError}
        onFetchPage={(taskId, page) => void taskCtrl.fetchTaskHistory(taskId, page)}
        onClose={taskCtrl.handleCloseHistoryModal}
      />

      {taskCtrl.folderPickerOpen ? (
        <FolderBrowserModal
          modalId="cloudsync-folder-modal-nas"
          title="选择 NAS 同步目录"
          storageLabel="小米 NAS 本地存储池"
          directories={taskCtrl.nasDirectories}
          initialPath={taskCtrl.newTaskNasPath}
          triggerElementId="cloudsync-choose-nas-btn"
          loadingDirectories={taskCtrl.loadingDirectories}
          loadError={taskCtrl.dirLoadError}
          onBrowseDirectory={taskCtrl.handleBrowseNasDirectory}
          onCreateSubfolder={taskCtrl.handleCreateNasSubfolder}
          onCancel={() => {
            invalidatePendingDirBrowse();
            taskCtrl.setFolderPickerOpen(false);
          }}
          onConfirm={(selected) => {
            invalidatePendingDirBrowse();
            taskCtrl.setNewTaskNasPath(selected);
            taskCtrl.newTaskValidation.clearFieldError('nasPath');
            taskCtrl.setFolderPickerOpen(false);
          }}
        />
      ) : null}

      <ConfirmActionModal {...confirmAction.modalProps} />
    </div>
  );
};
