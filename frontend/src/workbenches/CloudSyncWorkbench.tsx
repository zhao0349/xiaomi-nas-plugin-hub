import React, { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { AdaptivePicker } from '../components/AdaptivePicker';
import { ConfirmActionModal, useConfirmAction } from '../components/ConfirmActionModal';
import {
  getActiveElementInRoot,
  resolveNeighborItemIds,
  scheduleFocusAfterRemoval,
} from '../components/useModalKeyboardFocus';
import {
  FolderBrowserModal,
  type FolderCreateSubfolderResponse,
} from '../components/FolderBrowserModal';
import { HyperGlassCheckbox } from '../components/HyperGlassCheckbox';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import { HyperGlassModal } from '../components/HyperGlassModal';
import { HyperGlassNumberInput } from '../components/HyperGlassNumberInput';
import { HyperGlassTextarea } from '../components/HyperGlassTextarea';
import { TransferRouteSummary } from '../components/TransferRouteSummary';
import { useToast } from '../components/NotificationCenterProvider';
import { ProgressBar } from '../components/ProgressBar';
import { SegmentedControl } from '../components/SegmentedControl';
import {
  CLOUD_SYNC_CONFLICT_POLICY_OPTIONS,
  CLOUD_SYNC_PROVIDERS,
  CLOUDSYNC_CONFLICT_POLICY_OPTIONS,
  type CloudLogoutRecoveryActionType,
  type CloudSyncAccountProfile,
  type CloudSyncBidirectionalConflictPolicy,
  type CloudSyncDirection,
  type CloudSyncDownloadConflictPolicy,
  type CloudSyncExceptionType,
  type CloudSyncHistoryEntry,
  type CloudSyncHistoryStatus,
  type CloudSyncTaskHistoryResponse,
  formatCloudSyncHistoryTimestamp,
  normalizeCloudSyncTaskHistoryPayload,
  type CloudSyncLogoutFailureType,
  type CloudSyncProviderId,
  type CloudSyncState,
  type CloudSyncTask,
  type CloudSyncViewPhase,
  closeCloudLogoutModal,
  createInitialCloudSyncState,
  EMPTY_NAS_DIRECTORIES,
  executeCloudLogoutRecoveryAction,
  formatBackendUnavailableMessage,
  formatCloudSyncBytes,
  formatCloudSyncTaskRuleSummary,
  getActiveAccountTasks,
  getCloudExceptionPresentation,
  getCloudLogoutModalPresentation,
  getCloudSyncConflictPolicyOption,
  normalizeCloudSyncExtensions,
  openChangeAppIdFlow,
  openCloudLogoutModal,
  parseCloudSyncRuleList,
  resolveTaskProgressPresentation,
  resolveVerifyAppIdFailure,
  setCloudLogoutWipeOption,
  startVerifyAppId,
  WEBDAV_SCHEDULE_OPTIONS,
  type WebdavSchedule,
} from '../lib/pluginWorkbenches';
import { encodeQrMatrix } from '../lib/qrSvg';
import {
  scheduleFocusFirstInvalidField,
  useFormValidation,
} from '../lib/useFormValidation';
import { useVisibilityPolling } from '../lib/visibilityPolling';
import {
  resolveWorkbenchRuntimeContext,
  type WorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../lib/workbenchClient';

export const CLOUDSYNC_TASK_POLL_INTERVAL_MS = 2500;

export function hasActiveCloudSyncTasks(
  tasks: ReadonlyArray<{ status?: string }>,
): boolean {
  return tasks.some(
    (task) =>
      task.status === 'queued' ||
      task.status === 'transferring' ||
      task.status === 'confirming',
  );
}

interface LiveCloudSyncStatusPayload {
  ok?: boolean;
  providerId?: string;
  poolReady?: boolean;
  phase?: CloudSyncViewPhase;
  savedAppId?: string;
  sessionEpoch?: number;
  qrCodeToken?: string | null;
  qrUrl?: string | null;
  qrExpired?: boolean;
  activeAccount?: Partial<CloudSyncAccountProfile> | null;
  tasks?: CloudSyncTask[];
  exceptionType?: CloudSyncExceptionType | null;
  reconciliationStatus?: 'confirmed_logged_out' | 'confirmed_connected' | 'unavailable';
  cleanupIncomplete?: boolean;
  pollStatus?: 'pending' | 'expired' | 'authorized' | 'stale';
  logoutFailure?: CloudSyncLogoutFailureType | string;
  error?: string;
  errorCode?: string;
}

interface LiveCloudDirectoriesPayload {
  ok?: boolean;
  path?: string;
  directories?: string[];
  error?: string;
}

interface LiveCloudTaskActionPayload {
  ok?: boolean;
  task?: CloudSyncTask;
  sessionEpoch?: number;
  error?: string;
}

const HISTORY_STATUS_META: Record<CloudSyncHistoryStatus, { label: string; pillClass: string }> = {
  transferred: { label: '已传输', pillClass: 'hg-pill-ok' },
  skipped: { label: '已跳过', pillClass: 'hg-pill-system' },
  conflicted: { label: '冲突副本', pillClass: 'hg-pill-warn' },
  failed: { label: '失败', pillClass: 'hg-pill-danger' },
};

const HISTORY_DIRECTION_LABEL: Record<CloudSyncDirection, string> = {
  upload: '上传',
  download: '下载',
  bidirectional: '双向',
};

function buildQrSvgPath(matrix: boolean[][]): string {
  const parts: string[] = [];
  for (let row = 0; row < matrix.length; row += 1) {
    const line = matrix[row];
    for (let col = 0; col < line.length; col += 1) {
      if (line[col]) {
        parts.push(`M${col} ${row}h1v1h-1z`);
      }
    }
  }
  return parts.join('');
}

function isValidCloudPhase(val: unknown): val is CloudSyncViewPhase {
  return (
    val === 'unconfigured' ||
    val === 'changing_app_id' ||
    val === 'qr_connecting' ||
    val === 'connected' ||
    val === 'exception'
  );
}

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
  const [newTaskModalOpen, setNewTaskModalOpen] = useState<boolean>(false);
  const [editingTaskId, setEditingTaskId] = useState<string | null>(null);
  const [taskModalTriggerId, setTaskModalTriggerId] = useState<string>('cloudsync-open-new-task-btn');
  const [newTaskName, setNewTaskName] = useState<string>(`${providerMeta.providerName}增量同步`);
  const [newTaskDirection, setNewTaskDirection] = useState<CloudSyncDirection>('upload');
  const [newTaskNasPath, setNewTaskNasPath] = useState<string>('');
  const [newTaskCloudPath, setNewTaskCloudPath] = useState<string>('');
  const [newTaskSchedule, setNewTaskSchedule] = useState<WebdavSchedule>('6h');
  const [newTaskDownloadConflictPolicy, setNewTaskDownloadConflictPolicy] =
    useState<CloudSyncDownloadConflictPolicy>('keep_both');
  const [confirmOverwriteConflict, setConfirmOverwriteConflict] = useState<boolean>(false);
  const [newTaskBidirConflictPolicy, setNewTaskBidirConflictPolicy] =
    useState<CloudSyncBidirectionalConflictPolicy>('conflict_copy');
  const newTaskFormRef = useRef<HTMLDivElement | null>(null);
  const newTaskErrorId = useId();
  const newTaskValidation = useFormValidation<
    'name' | 'nasPath' | 'cloudPath' | 'maxFileSize' | 'uploadLimit' | 'downloadLimit'
  >();
  const { reset: resetNewTaskValidation } = newTaskValidation;
  const [newTaskExcludeGlobs, setNewTaskExcludeGlobs] = useState<string>('');
  const [newTaskExcludeExtensions, setNewTaskExcludeExtensions] = useState<string>('');
  const [newTaskMaxFileSizeMb, setNewTaskMaxFileSizeMb] = useState<string>('0');
  const [newTaskUploadLimitKbps, setNewTaskUploadLimitKbps] = useState<string>('0');
  const [newTaskDownloadLimitKbps, setNewTaskDownloadLimitKbps] = useState<string>('0');
  const [historyModalTask, setHistoryModalTask] = useState<CloudSyncTask | null>(null);
  const [historyModalTriggerId, setHistoryModalTriggerId] = useState<string>('');
  const [historyEntries, setHistoryEntries] = useState<CloudSyncHistoryEntry[]>([]);
  const [historyPage, setHistoryPage] = useState<number>(1);
  const [historyTotal, setHistoryTotal] = useState<number>(0);
  const [historyTotalPages, setHistoryTotalPages] = useState<number>(1);
  const [historyLoading, setHistoryLoading] = useState<boolean>(false);
  const [historyError, setHistoryError] = useState<string | null>(null);
  const [logoutActionError, setLogoutActionError] = useState<string | null>(null);
  const [folderPickerOpen, setFolderPickerOpen] = useState<boolean>(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const toast = useToast();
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
  const dirBrowseControllerRef = useRef<AbortController | null>(null);
  const dirBrowseSeqRef = useRef<number>(0);
  const historyControllerRef = useRef<AbortController | null>(null);
  const historySeqRef = useRef<number>(0);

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
        setNewTaskNasPath((prev) => (prev && dirs.includes(prev) ? prev : prev || dirs[0] || ''));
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
    setNewTaskName(`${providerMeta.providerName}增量同步`);
    setEditingTaskId(null);
    setTaskModalTriggerId('cloudsync-open-new-task-btn');
    setNewTaskDirection('upload');
    setNewTaskNasPath('');
    setNewTaskCloudPath('');
    setNewTaskSchedule('6h');
    setNewTaskDownloadConflictPolicy('keep_both');
    setConfirmOverwriteConflict(false);
    setNewTaskBidirConflictPolicy('conflict_copy');
    resetNewTaskValidation();
    setNewTaskExcludeGlobs('');
    setNewTaskExcludeExtensions('');
    setNewTaskMaxFileSizeMb('0');
    setNewTaskUploadLimitKbps('0');
    setNewTaskDownloadLimitKbps('0');
    setHistoryModalTask(null);
    setHistoryEntries([]);
    setHistoryPage(1);
    setHistoryTotal(0);
    setHistoryTotalPages(1);
    setHistoryError(null);
    setLogoutActionError(null);
    setNewTaskModalOpen(false);
    setFolderPickerOpen(false);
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
    providerMeta.providerName,
    fetchLiveStatus,
    invalidatePendingStatus,
    invalidatePendingQrPoll,
    invalidatePendingDirBrowse,
    resetNewTaskValidation,
  ]);

  const activeTasks = getActiveAccountTasks(state);
  const hasActiveTasks =
    state.phase === 'connected' &&
    Boolean(state.activeAccount) &&
    hasActiveCloudSyncTasks(activeTasks);
  const logoutModalPresentation = getCloudLogoutModalPresentation(state);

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

  const handleCloseNewTaskModal = () => {
    if (mutationBusy || folderPickerOpen) {
      return;
    }
    newTaskValidation.reset();
    setConfirmOverwriteConflict(false);
    setEditingTaskId(null);
    setNewTaskModalOpen(false);
  };

  const handleOpenCreateTaskModal = () => {
    setEditingTaskId(null);
    setTaskModalTriggerId('cloudsync-open-new-task-btn');
    setNewTaskName(`${providerMeta.providerName}增量同步`);
    setNewTaskDirection('upload');
    setNewTaskNasPath((prev) => prev || nasDirectories[0] || '');
    setNewTaskCloudPath('');
    setNewTaskSchedule('6h');
    setNewTaskDownloadConflictPolicy('keep_both');
    setConfirmOverwriteConflict(false);
    setNewTaskBidirConflictPolicy('conflict_copy');
    setNewTaskExcludeGlobs('');
    setNewTaskExcludeExtensions('');
    setNewTaskMaxFileSizeMb('0');
    setNewTaskUploadLimitKbps('0');
    setNewTaskDownloadLimitKbps('0');
    newTaskValidation.reset();
    setNewTaskModalOpen(true);
  };

  const handleOpenEditTaskModal = (task: CloudSyncTask) => {
    setEditingTaskId(task.id);
    setTaskModalTriggerId(`cloudsync-task-edit-${task.id}`);
    setNewTaskName(task.name);
    setNewTaskDirection(task.direction);
    setNewTaskNasPath(task.nasPath);
    setNewTaskCloudPath(task.cloudPath);
    setNewTaskSchedule(task.schedule);
    const dlPolicy: CloudSyncDownloadConflictPolicy =
      task.conflictPolicy === 'skip' || task.conflictPolicy === 'overwrite' || task.conflictPolicy === 'keep_both'
        ? task.conflictPolicy
        : 'keep_both';
    const bidirPolicy: CloudSyncBidirectionalConflictPolicy =
      task.conflictPolicy === 'prefer_local' ||
      task.conflictPolicy === 'prefer_remote' ||
      task.conflictPolicy === 'conflict_copy'
        ? task.conflictPolicy
        : 'conflict_copy';
    setNewTaskDownloadConflictPolicy(dlPolicy);
    setConfirmOverwriteConflict(task.direction === 'download' && dlPolicy === 'overwrite');
    setNewTaskBidirConflictPolicy(bidirPolicy);
    setNewTaskExcludeGlobs((task.filters?.excludeGlobs ?? []).join('\n'));
    setNewTaskExcludeExtensions((task.filters?.excludeExtensions ?? []).join(', '));
    const maxBytes = task.filters?.maxFileSizeBytes ?? 0;
    setNewTaskMaxFileSizeMb(maxBytes > 0 ? String(Math.round((maxBytes / (1024 * 1024)) * 100) / 100) : '0');
    setNewTaskUploadLimitKbps(String(task.uploadLimitKbps ?? 0));
    setNewTaskDownloadLimitKbps(String(task.downloadLimitKbps ?? 0));
    newTaskValidation.reset();
    setNewTaskModalOpen(true);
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

  const handleSaveSyncTask = async () => {
    if (mutationBusy) {
      return;
    }
    newTaskValidation.setFieldErrors({}, null, false);
    if (!state.activeAccount) {
      newTaskValidation.setFormError('请先连接云盘账号后再保存同步任务。');
      return;
    }
    if (!newTaskName.trim()) {
      const msg = '请填写同步任务名称。';
      newTaskValidation.setFieldErrors({ name: msg }, null, true);
      scheduleFocusFirstInvalidField(() => newTaskFormRef.current);
      return;
    }
    if (!newTaskNasPath.trim() || !newTaskCloudPath.trim()) {
      const msg = '请完整填写 NAS 目录与网盘远端目录。';
      newTaskValidation.setFieldErrors(
        {
          ...(!newTaskNasPath.trim() ? { nasPath: msg } : {}),
          ...(!newTaskCloudPath.trim() ? { cloudPath: msg } : {}),
        },
        null,
        true,
      );
      scheduleFocusFirstInvalidField(() => newTaskFormRef.current);
      return;
    }
    if (
      newTaskDirection === 'download' &&
      newTaskDownloadConflictPolicy === 'overwrite' &&
      !confirmOverwriteConflict
    ) {
      newTaskValidation.setFormError('选择覆盖本地前，请先勾选确认将替换 NAS 本地已有同名文件。');
      return;
    }
    const maxFileSizeMbNum = Number(newTaskMaxFileSizeMb.trim() || '0');
    const uploadLimitNum = Number(newTaskUploadLimitKbps.trim() || '0');
    const downloadLimitNum = Number(newTaskDownloadLimitKbps.trim() || '0');
    const maxFileSizeInvalid = !Number.isFinite(maxFileSizeMbNum) || maxFileSizeMbNum < 0;
    const uploadLimitInvalid = !Number.isFinite(uploadLimitNum) || uploadLimitNum < 0;
    const downloadLimitInvalid = !Number.isFinite(downloadLimitNum) || downloadLimitNum < 0;
    if (maxFileSizeInvalid || uploadLimitInvalid || downloadLimitInvalid) {
      const msg = '单文件大小上限与限速数值须为大于等于 0 的有效数字（0 表示不限）。';
      newTaskValidation.setFieldErrors(
        {
          ...(maxFileSizeInvalid ? { maxFileSize: msg } : {}),
          ...(uploadLimitInvalid ? { uploadLimit: msg } : {}),
          ...(downloadLimitInvalid ? { downloadLimit: msg } : {}),
        },
        null,
        true,
      );
      scheduleFocusFirstInvalidField(() => newTaskFormRef.current);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      newTaskValidation.setFormError(
        formatBackendUnavailableMessage(
          `${editingTaskId ? '更新' : '创建'}${providerMeta.providerName}同步任务`,
        ),
      );
      return;
    }
    const filtersPayload = {
      excludeGlobs: parseCloudSyncRuleList(newTaskExcludeGlobs),
      excludeExtensions: normalizeCloudSyncExtensions(newTaskExcludeExtensions),
      maxFileSizeBytes: Math.round(maxFileSizeMbNum * 1024 * 1024),
    };
    const commonPayload = {
      name: newTaskName.trim(),
      direction: newTaskDirection,
      nasPath: newTaskNasPath.trim(),
      cloudPath: newTaskCloudPath.trim(),
      schedule: newTaskSchedule,
      ...(newTaskDirection === 'download'
        ? { conflictPolicy: newTaskDownloadConflictPolicy }
        : newTaskDirection === 'bidirectional'
          ? { conflictPolicy: newTaskBidirConflictPolicy }
          : {}),
      filters: filtersPayload,
      uploadLimitKbps: Math.round(uploadLimitNum),
      downloadLimitKbps: Math.round(downloadLimitNum),
      expectedAccountId: state.activeAccount.accountId,
      expectedSessionEpoch: sessionEpoch,
    };
    setMutationBusy(true);
    try {
      const endpoint = editingTaskId ? '/api/tasks/update' : '/api/tasks';
      const payload = editingTaskId ? { ...commonPayload, taskId: editingTaskId } : commonPayload;
      const res = await workbenchApiPost<LiveCloudTaskActionPayload>(ctx, endpoint, payload);
      if (!mountedRef.current) return;
      if (!res.ok || !res.data || res.data.ok !== true) {
        newTaskValidation.setFormError(
          res.error ?? `${editingTaskId ? '更新' : '创建'}${providerMeta.providerName}同步任务失败。`,
        );
        return;
      }
      const savedName = newTaskName.trim();
      const wasEditing = Boolean(editingTaskId);
      newTaskValidation.reset();
      setNewTaskDownloadConflictPolicy('keep_both');
      setConfirmOverwriteConflict(false);
      setNewTaskBidirConflictPolicy('conflict_copy');
      setEditingTaskId(null);
      setNewTaskModalOpen(false);
      await fetchLiveTasks({ advanceStatusSeq: true });
      toast(wasEditing ? `已更新同步任务「${savedName}」` : `已创建同步任务「${savedName}」`);
    } finally {
      if (mountedRef.current) {
        setMutationBusy(false);
      }
    }
  };

  const handleTaskAction = async (
    taskId: string,
    action: 'pause' | 'resume' | 'run_now' | 'delete',
  ): Promise<string | null> => {
    if (!state.activeAccount || mutationBusy) {
      return null;
    }
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      return formatBackendUnavailableMessage('更新同步任务');
    }
    const originEl = action === 'delete' ? getActiveElementInRoot(containerRef.current) : null;
    const candidateIds =
      action === 'delete'
        ? [
            ...resolveNeighborItemIds(getActiveAccountTasks(state), taskId).map(
              (id) => `cloudsync-task-delete-${id}`,
            ),
            'cloudsync-open-new-task-btn',
          ]
        : [];
    setMutationBusy(true);
    setActionError(null);
    try {
      const res = await workbenchApiPost<LiveCloudTaskActionPayload>(ctx, '/api/tasks/action', {
        taskId,
        action,
        expectedAccountId: state.activeAccount.accountId,
        expectedSessionEpoch: sessionEpoch,
      });
      if (!mountedRef.current) return null;
      if (!res.ok || !res.data || res.data.ok !== true) {
        const errMsg = res.error ?? '更新同步任务失败。';
        setActionError(errMsg);
        return errMsg;
      }
      await fetchLiveTasks({ advanceStatusSeq: true });
      const labelMap: Record<typeof action, string> = {
        pause: '已暂停同步任务',
        resume: '已恢复同步任务',
        run_now: '已触发立即同步',
        delete: '已删除同步任务',
      };
      toast(labelMap[action]);
      if (action === 'delete' && mountedRef.current) {
        scheduleFocusAfterRemoval(containerRef.current, candidateIds, originEl);
      }
      return null;
    } finally {
      if (mountedRef.current) {
        setMutationBusy(false);
      }
    }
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

  return (
    <div ref={containerRef} className="hg-workbench-stack" data-testid={`cloudsync-workbench-${providerId}`}>
      {actionError ? (
        <div className="hg-modal-danger-box" role="alert" data-testid="cloudsync-action-error">
          {actionError}
        </div>
      ) : null}

      {/* Top Account & Connection Card */}
      <section className="hg-dm-panel" data-testid="cloudsync-top-card">
        {/* Phase 1: Unconfigured or Changing App ID */}
        {state.phase === 'unconfigured' || state.phase === 'changing_app_id' ? (
          <div data-testid="cloudsync-appid-Config-view">
            <div className="hg-dm-panel-head">
              <div className="hg-dm-panel-title-wrap">
                <span className="hg-dm-section-icon">
                  <HyperGlassIcon name="plugin-backup" size={18} />
                </span>
                <div>
                  <h2 className="hg-dm-panel-title">{providerMeta.workbenchTitle}</h2>
                </div>
              </div>

              <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={loadingStatus || mutationBusy}
                  onClick={() => void fetchLiveStatus()}
                  data-testid="cloudsync-refresh-btn"
                >
                  {loadingStatus ? '刷新中…' : '刷新状态'}
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  onClick={() => setGuideExpanded((v) => !v)}
                  data-testid="cloudsync-toggle-guide-btn"
                >
                  查看申请说明
                </button>
              </div>
            </div>

            {hadPreviousConnection ? (
              <div
                className="hg-modal-info-box"
                style={{ marginBottom: 12 }}
                data-testid="cloudsync-change-appid-pre-notice"
              >
                更换成功后需重新扫码，已同步文件保留。
              </div>
            ) : null}

            {guideExpanded ? (
              <div
                className="hg-modal-info-box"
                style={{ marginBottom: 12 }}
                data-testid="cloudsync-appid-guide-box"
              >
                <strong style={{ display: 'block', marginBottom: 6, color: 'var(--text-primary)' }}>
                  {providerMeta.guideTitle}
                </strong>
                <div className="hg-completed-path-list">
                  {providerMeta.guideSteps.map((step) => (
                    <span key={step}>{step}</span>
                  ))}
                </div>
              </div>
            ) : null}

            <div className="hg-workbench-stack" style={{ gap: 12 }}>
              <div>
                <label className="hg-field-label" htmlFor={`appid-input-${providerId}`}>
                  App ID（当前已保存：<span className="hg-tabular-nums">{state.savedAppId || '未配置'}</span>）
                </label>
                <input
                  id={`appid-input-${providerId}`}
                  type="text"
                  className="hg-input hg-tabular-nums"
                  placeholder={providerMeta.appIdPlaceholder}
                  value={state.appIdInput}
                  onChange={(e) =>
                    setState((prev) => ({
                      ...prev,
                      appIdInput: e.target.value,
                      appIdVerifyError: null,
                    }))
                  }
                  data-testid="cloudsync-appid-input"
                />
              </div>

              {state.appIdVerifyError ? (
                <div
                  className="hg-modal-danger-box"
                  role="alert"
                  data-testid="cloudsync-appid-verify-error"
                >
                  {state.appIdVerifyError}
                </div>
              ) : null}

              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, justifyContent: 'space-between' }}>
                <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                  <button
                    type="button"
                    className="hg-btn hg-btn-primary"
                    disabled={state.isVerifyingAppId || mutationBusy}
                    onClick={() => void handleVerifyAndContinue()}
                    data-testid="cloudsync-verify-continue-btn"
                  >
                    {state.isVerifyingAppId ? '正在验证…' : '验证并继续'}
                  </button>
                  {state.activeAccount ? (
                    <button
                      type="button"
                      className="hg-btn"
                      onClick={() =>
                        setState((prev) => ({
                          ...prev,
                          phase: 'connected',
                          appIdInput: prev.savedAppId,
                          appIdVerifyError: null,
                        }))
                      }
                      data-testid="cloudsync-cancel-change-appid-btn"
                    >
                      返回已连接状态
                    </button>
                  ) : null}
                </div>
              </div>
            </div>
          </div>
        ) : null}

        {/* Phase 2: QR Connecting */}
        {state.phase === 'qr_connecting' ? (
          <div data-testid="cloudsync-qr-connecting-view">
            <div className="hg-dm-panel-head">
              <div className="hg-dm-panel-title-wrap">
                <span className="hg-dm-section-icon">
                  <HyperGlassIcon name="qr-code" size={18} />
                </span>
                <div>
                  <h2 className="hg-dm-panel-title" data-testid="cloudsync-connect-heading">
                    {providerMeta.connectHeading}
                  </h2>
                  <div
                    className="hg-status-chip hg-tabular-nums"
                    style={{ marginTop: 4, fontSize: 12.5, color: 'var(--text-secondary)', overflowWrap: 'anywhere', maxWidth: '100%' }}
                  >
                    当前 App ID：{state.savedAppId}
                  </div>
                </div>
              </div>

              <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                <span className="hg-dm-status-pill hg-pill-system" data-testid="cloudsync-qr-status-pill">
                  等待授权
                </span>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  onClick={handleOpenChangeAppId}
                  data-testid="cloudsync-qr-change-appid-btn"
                >
                  更换 App ID
                </button>
              </div>
            </div>

            <div
              style={{
                display: 'flex',
                flexDirection: 'column',
                alignItems: 'center',
                gap: 12,
                padding: '12px 0',
                minWidth: 0,
                maxWidth: '100%',
              }}
            >
              {/* Pure-white #FFFFFF quiet-zone QR box */}
              <div className="hg-qr-quiet-box" data-testid="cloudsync-qr-quiet-box">
                {qrUrl.startsWith('data:image/') ? (
                  <img
                    src={qrUrl}
                    width={136}
                    height={136}
                    alt={`${providerMeta.providerName}授权二维码`}
                  />
                ) : liveQrMatrix ? (
                  <svg
                    role="img"
                    width="136"
                    height="136"
                    viewBox={`-4 -4 ${liveQrMatrix.length + 8} ${liveQrMatrix.length + 8}`}
                    fill="none"
                    aria-label={`${providerMeta.providerName}授权二维码`}
                  >
                    <rect
                      x={-4}
                      y={-4}
                      width={liveQrMatrix.length + 8}
                      height={liveQrMatrix.length + 8}
                      fill="#FFFFFF"
                    />
                    <path
                      d={buildQrSvgPath(liveQrMatrix)}
                      fill="#111622"
                      shapeRendering="crispEdges"
                    />
                  </svg>
                ) : (
                  <span>{qrUrl ? '授权链接过长，无法显示二维码' : '等待授权二维码'}</span>
                )}
                {state.qrExpired ? (
                  <button
                    type="button"
                    className="hg-btn hg-btn-primary hg-btn-sm"
                    disabled={mutationBusy}
                    onClick={() => {
                      const ctx = resolveWorkbenchRuntimeContext(providerId);
                      if (!ctx) {
                        setActionError(formatBackendUnavailableMessage(`刷新${providerMeta.providerName}扫码授权码`));
                        return;
                      }
                      void handleStartLiveQrSession(ctx);
                    }}
                    data-testid="cloudsync-qr-refresh-btn"
                  >
                    二维码已过期 · 重新获取
                  </button>
                ) : null}
              </div>

              <p
                style={{ fontSize: 13, color: 'var(--text-secondary)', textAlign: 'center', margin: 0 }}
                data-testid="cloudsync-qr-mobile-hint"
              >
                {liveQrMatrix || qrUrl.startsWith('data:image/')
                  ? `请使用${providerMeta.providerName}手机客户端扫描上方二维码完成授权`
                  : '可重新获取授权二维码。'}
              </p>

              <p
                style={{
                  fontSize: 12,
                  color: 'var(--text-muted)',
                  textAlign: 'center',
                  margin: 0,
                  maxWidth: '100%',
                  overflowWrap: 'anywhere',
                  wordBreak: 'break-all',
                }}
                data-testid="cloudsync-qr-caption"
              >
                {qrUrl.startsWith('data:image/') ? '等待扫码授权'
                  : qrUrl
                    ? `等待扫码授权 · 授权链接：${qrUrl}`
                    : '等待 NAS 后端服务签发授权码'}
              </p>

              {/* Interactive authorization controls */}
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, justifyContent: 'center' }}>
                <button
                  type="button"
                  className="hg-btn hg-btn-primary hg-btn-sm"
                  disabled={mutationBusy}
                  onClick={() => void handlePollQrSession()}
                  data-testid="cloudsync-qr-poll-btn"
                >
                  检查扫码状态
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={mutationBusy}
                  onClick={() => {
                    const ctx = resolveWorkbenchRuntimeContext(providerId);
                    if (!ctx) {
                      setActionError(`当前尚未连接后端会话，无法刷新${providerMeta.providerName}扫码授权码。`);
                      return;
                    }
                    void handleStartLiveQrSession(ctx);
                  }}
                  data-testid="cloudsync-qr-refresh-live-btn"
                >
                  刷新二维码
                </button>
              </div>
            </div>
          </div>
        ) : null}

        {/* Phase 3: Connected State */}
        {state.phase === 'connected' && state.activeAccount ? (
          <div data-testid="cloudsync-connected-view">
            <div className="hg-dm-panel-head">
              <div className="hg-dm-panel-title-wrap">
                <span className="hg-dm-section-icon">
                  <HyperGlassIcon name="plugin-backup" size={18} />
                </span>
                <div>
                  <h2 className="hg-dm-panel-title">{providerMeta.workbenchTitle}</h2>
                  <div
                    className="hg-status-chip hg-tabular-nums"
                    style={{
                      marginTop: 4,
                      fontSize: 12.5,
                      color: 'var(--text-secondary)',
                      overflowWrap: 'anywhere',
                      maxWidth: '100%',
                    }}
                    data-testid="cloudsync-active-account-name"
                  >
                    当前账号：{state.activeAccount.accountName} · 容量 {state.activeAccount.quotaUsedText} /{' '}
                    {state.activeAccount.quotaTotalText} · App ID: {state.savedAppId}
                  </div>
                </div>
              </div>

              <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8 }}>
                <span
                  className="hg-dm-status-pill hg-pill-ok"
                  data-testid="cloudsync-connected-badge"
                >
                  ● 已连接
                </span>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={loadingStatus || mutationBusy}
                  onClick={() => void fetchLiveStatus()}
                  data-testid="cloudsync-refresh-btn"
                >
                  {loadingStatus ? '刷新中…' : '刷新状态'}
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  onClick={handleOpenChangeAppId}
                  data-testid="cloudsync-change-appid-btn"
                >
                  更换 App ID
                </button>
                <button
                  id="cloudsync-open-logout-modal-btn"
                  type="button"
                  className="hg-btn hg-btn-sm"
                  onClick={() => {
                    setLogoutActionError(null);
                    setState((prev) => openCloudLogoutModal(prev));
                  }}
                  data-testid="cloudsync-open-logout-modal-btn"
                >
                  退出账号
                </button>
              </div>
            </div>

            {cleanupIncomplete ? (
              <div
                className="hg-modal-danger-box"
                style={{ marginTop: 10, marginBottom: 10 }}
                data-testid="cloudsync-cleanup-incomplete-banner"
              >
                上次退出时本地缓存尚未清理完毕，请点击「退出账号」重新勾选彻底清理并完成收尾。
              </div>
            ) : null}

            {liveLoaded && !poolReady ? (
              <div
                className="hg-modal-info-box"
                style={{ marginTop: 10, marginBottom: 10 }}
                data-testid="cloudsync-pool-warning"
              >
                数据池 /nas/pool0/&lt;owner&gt;/data 当前未就绪，本地目录选择和任务执行将受限。
              </div>
            ) : null}

            <div
              style={{
                display: 'flex',
                flexWrap: 'wrap',
                alignItems: 'center',
                justifyContent: 'flex-end',
                gap: 8,
                paddingTop: 4,
              }}
            >
              <button
                id="cloudsync-open-new-task-btn"
                type="button"
                className="hg-btn hg-btn-primary hg-btn-sm"
                onClick={handleOpenCreateTaskModal}
                data-testid="cloudsync-open-new-task-btn"
              >
                <HyperGlassIcon name="plus" size={14} />
                <span>新建同步任务</span>
              </button>
            </div>
          </div>
        ) : null}

        {/* Phase 5: Exception Routing View */}
        {state.phase === 'exception' && state.exceptionType ? (
          (() => {
            const exc = getCloudExceptionPresentation(
              providerId,
              state.exceptionType,
              state.activeAccount?.accountName ?? null,
            );
            return (
              <div data-testid="cloudsync-exception-view">
                <div className="hg-dm-panel-head">
                  <div className="hg-dm-panel-title-wrap">
                    <span className="hg-dm-section-icon">
                      <HyperGlassIcon name="shield-check" size={18} />
                    </span>
                    <div>
                      <h2 className="hg-dm-panel-title">{providerMeta.workbenchTitle}</h2>
                      {exc.accountName ? (
                        <div style={{ fontSize: 12.5, color: 'var(--text-muted)' }}>
                          关联账号：{exc.accountName}
                        </div>
                      ) : null}
                    </div>
                  </div>
                  <span
                    className="hg-dm-status-pill hg-pill-warn"
                    data-testid="cloudsync-exception-badge"
                  >
                    {exc.badgeText}
                  </span>
                </div>

                <div className="hg-modal-info-box" style={{ marginBottom: 12 }}>
                  <p style={{ margin: 0 }} data-testid="cloudsync-exception-desc">
                    {exc.description}
                  </p>
                </div>

                <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap' }}>
                  <button
                    type="button"
                    className="hg-btn hg-btn-primary"
                    disabled={mutationBusy}
                    onClick={() => void handleExceptionPrimaryAction(exc.primaryAction)}
                    data-testid="cloudsync-exception-primary-btn"
                  >
                    {exc.primaryButtonLabel}
                  </button>
                  <button
                    type="button"
                    className="hg-btn"
                    disabled={loadingStatus || mutationBusy}
                    onClick={() => void fetchLiveStatus()}
                    data-testid="cloudsync-refresh-btn"
                  >
                    {loadingStatus ? '刷新中…' : '刷新状态'}
                  </button>
                </div>
              </div>
            );
          })()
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
          <div
            className="hg-modal-info-box"
            style={{ textAlign: 'center', padding: '24px 16px' }}
            data-testid="cloudsync-unconnected-tasks-placeholder"
          >
            连接账号后查看同步任务
          </div>
        ) : activeTasks.length === 0 ? (
          <div
            className="hg-modal-info-box"
            style={{ textAlign: 'center', padding: '24px 16px' }}
            data-testid="cloudsync-empty-account-tasks"
          >
            还没有同步任务
          </div>
        ) : (
          <div className="hg-dm-docker-list" data-testid="cloudsync-account-task-list">
            {activeTasks.map((task) => {
              const progress = resolveTaskProgressPresentation(
                task.percent,
                task.serverConfirmedCompleted,
                task.status,
              );
              const ruleChips = formatCloudSyncTaskRuleSummary(task);
              return (
                <div
                  key={task.id}
                  className="hg-dm-drive-card"
                  data-testid={`cloudsync-task-card-${task.id}`}
                >
                  <div className="hg-dm-drive-head">
                    <div className="hg-dm-drive-title-group">
                      <span className="hg-dm-drive-dev">{task.name}</span>
                      <span className="hg-dm-drive-model hg-tabular-nums">
                        {task.direction === 'bidirectional'
                          ? `NAS (${task.nasPath}) ⇄ ${providerMeta.providerName} (${task.cloudPath})`
                          : task.direction === 'upload'
                            ? `NAS (${task.nasPath}) → ${providerMeta.providerName} (${task.cloudPath})`
                            : `${providerMeta.providerName} (${task.cloudPath}) → NAS (${task.nasPath}) · ${getCloudSyncConflictPolicyOption(task.conflictPolicy).shortLabel}`}
                      </span>
                      {ruleChips.length > 0 ? (
                        <div
                          style={{
                            display: 'flex',
                            flexWrap: 'wrap',
                            gap: 6,
                            marginTop: 6,
                          }}
                          data-testid={`cloudsync-task-rules-${task.id}`}
                        >
                          {ruleChips.map((chip) => (
                            <span
                              key={chip}
                              className="hg-status-chip hg-tabular-nums"
                              style={{ fontSize: 11.5 }}
                            >
                              {chip}
                            </span>
                          ))}
                        </div>
                      ) : null}
                    </div>
                    <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8 }}>
                      <span
                        className={`hg-dm-status-pill ${
                          progress.tone === 'success'
                            ? 'hg-pill-ok'
                            : progress.tone === 'warning'
                              ? 'hg-pill-warn'
                              : progress.tone === 'danger'
                                ? 'hg-pill-danger'
                                : 'hg-pill-system'
                        }`}
                        data-testid={`cloudsync-task-status-${task.id}`}
                      >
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

      {/* Phase 4: Dual-Level Logout Confirmation Modal (In-Place Mutually Exclusive Replacement) */}
      <HyperGlassModal
        isOpen={state.logoutModalOpen}
        modalId={`cloudsync-logout-modal-${providerId}`}
        title={logoutModalPresentation.title}
        titleTestId="cloudsync-logout-title"
        closeDisabled={state.logoutBusy}
        closeAriaLabel="关闭退出账号确认弹窗"
        closeButtonAutoFocus
        closeTestId="cloudsync-logout-close-btn"
        triggerElementId="cloudsync-open-logout-modal-btn"
        backdropTestId="cloudsync-logout-modal"
        onClose={() => {
          setLogoutActionError(null);
          setState((prev) => closeCloudLogoutModal(prev));
        }}
        footer={
          <button
            type="button"
            disabled={state.logoutBusy}
            className={`hg-btn ${
              logoutModalPresentation.primaryButtonTone === 'danger'
                ? 'hg-btn-danger'
                : 'hg-btn-primary'
            }`}
            onClick={() => void handleConfirmLogout()}
            data-testid="cloudsync-logout-primary-btn"
          >
            {logoutModalPresentation.primaryButtonLabel}
          </button>
        }
      >
              <div className="hg-workbench-stack" style={{ gap: 12 }}>
                <HyperGlassCheckbox
                  id={`cloudsync-logout-wipe-${providerId}`}
                  checked={state.logoutWipeLocalData}
                  disabled={state.logoutBusy}
                  onChange={(checked) =>
                    setState((prev) => setCloudLogoutWipeOption(prev, checked))
                  }
                  label={logoutModalPresentation.checkboxLabel}
                  testId="cloudsync-logout-wipe-checkbox"
                />

                {/* In-Place Mutually Exclusive Body Copy & Completed Paths */}
                <div
                  className={
                    state.logoutWipeLocalData ? 'hg-modal-danger-box' : 'hg-modal-info-box'
                  }
                  data-testid="cloudsync-logout-body-box"
                >
                  <p style={{ margin: 0 }} data-testid="cloudsync-logout-body-copy">
                    {logoutModalPresentation.bodyCopy}
                  </p>

                  {logoutModalPresentation.showCompletedPaths ? (
                    <div style={{ marginTop: 10 }} data-testid="cloudsync-logout-completed-paths">
                      <div
                        style={{
                          fontSize: 12,
                          fontWeight: 600,
                          marginBottom: 4,
                          color: 'var(--text-primary)',
                        }}
                      >
                        {logoutModalPresentation.completedPathsHeader}
                      </div>
                      <div className="hg-completed-path-list hg-tabular-nums">
                        {logoutModalPresentation.formattedCompletedPaths.map((line) => (
                          <div key={line}>• {line}</div>
                        ))}
                      </div>
                    </div>
                  ) : null}
                </div>

                {logoutActionError ? (
                  <div
                    className="hg-modal-danger-box"
                    role="alert"
                    data-testid="cloudsync-logout-error-box"
                  >
                    {logoutActionError}
                  </div>
                ) : null}

                {/* Failure Recovery Banner if a logout error occurred (PR #29 Review Item 2) */}
                {logoutModalPresentation.recovery ? (
                  <div
                    className="hg-modal-danger-box"
                    role="alert"
                    data-testid="cloudsync-logout-recovery-box"
                  >
                    <div style={{ marginBottom: 8 }}>{logoutModalPresentation.recovery.message}</div>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm hg-btn-primary"
                      disabled={state.logoutBusy}
                      onClick={() =>
                        void handleLogoutRecoveryAction(logoutModalPresentation.recovery!.actionType)
                      }
                      data-testid="cloudsync-logout-recovery-action-btn"
                    >
                      {logoutModalPresentation.recovery.actionLabel}
                    </button>
                  </div>
                ) : null}
              </div>
      </HyperGlassModal>

      {/* Create / Edit Cloud Sync Task Modal */}
      <HyperGlassModal
        isOpen={newTaskModalOpen}
        modalId={`cloudsync-new-task-modal-${providerId}`}
        title={
          editingTaskId
            ? `编辑${providerMeta.providerName}同步任务`
            : `新建${providerMeta.providerName}同步任务`
        }
        coveredByNestedModal={folderPickerOpen}
        closeDisabled={mutationBusy}
        triggerElementId={taskModalTriggerId}
        backdropTestId="cloudsync-new-task-modal"
        closeAriaLabel={editingTaskId ? '关闭编辑同步任务弹窗' : '关闭新建同步任务弹窗'}
        closeButtonAutoFocus
        onClose={handleCloseNewTaskModal}
        footerError={newTaskValidation.activeError}
        footerErrorId={newTaskErrorId}
        footerErrorTestId="cloudsync-new-task-error"
        footer={({ onRequestClose }) => (
          <>
            <button type="button" className="hg-btn" disabled={mutationBusy} onClick={onRequestClose}>
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              disabled={mutationBusy}
              onClick={() => void handleSaveSyncTask()}
              data-testid="cloudsync-save-task-btn"
            >
              {mutationBusy ? '正在保存…' : editingTaskId ? '保存修改' : '保存任务'}
            </button>
          </>
        )}
      >
        <div ref={newTaskFormRef} className="hg-workbench-stack" style={{ gap: 14 }}>
              <div>
                <label className="hg-field-label" htmlFor="cloudsync-new-task-name">
                  任务名称
                </label>
                <input
                  id="cloudsync-new-task-name"
                  type="text"
                  className="hg-input"
                  disabled={mutationBusy}
                  value={newTaskName}
                  {...newTaskValidation.getFieldAriaProps('name', { errorId: newTaskErrorId })}
                  onChange={(e) => {
                    setNewTaskName(e.target.value);
                    newTaskValidation.clearFieldError('name');
                  }}
                  data-testid="cloudsync-new-task-name-input"
                />
              </div>

              <div>
                <span className="hg-field-label">同步方向</span>
                <SegmentedControl
                  role="radiogroup"
                  ariaLabel="云盘同步方向"
                  layout="equal"
                  wrapOnCompact
                  value={newTaskDirection}
                  onChange={(nextId) => {
                    const nextDir = nextId as CloudSyncDirection;
                    setNewTaskDirection(nextDir);
                    if (nextDir !== newTaskDirection) {
                      setNewTaskDownloadConflictPolicy('keep_both');
                      setNewTaskBidirConflictPolicy('conflict_copy');
                      setConfirmOverwriteConflict(false);
                    }
                    newTaskValidation.setFormError(null);
                  }}
                  options={[
                    {
                      id: 'upload',
                      label: '上传 (NAS→云)',
                    },
                    {
                      id: 'download',
                      label: '下载 (云→NAS)',
                    },
                    {
                      id: 'bidirectional',
                      label: '双向 (NAS⇄云)',
                    },
                  ]}
                />
              </div>

              {newTaskDirection === 'download' ? (
                <div
                  className="hg-workbench-stack"
                  style={{ gap: 10 }}
                  data-testid="cloudsync-conflict-policy-section"
                >
                  <div>
                    <span className="hg-field-label">本地文件冲突策略</span>
                    <SegmentedControl
                      role="radiogroup"
                      ariaLabel="下载文件冲突策略"
                      value={newTaskDownloadConflictPolicy}
                      onChange={(nextId) => {
                        setNewTaskDownloadConflictPolicy(nextId as CloudSyncDownloadConflictPolicy);
                        setConfirmOverwriteConflict(false);
                        newTaskValidation.setFormError(null);
                      }}
                      options={CLOUDSYNC_CONFLICT_POLICY_OPTIONS.map((opt) => ({
                        id: opt.id,
                        label: opt.label,
                      }))}
                    />
                  </div>
                  <div
                    className={
                      newTaskDownloadConflictPolicy === 'overwrite'
                        ? 'hg-modal-danger-box'
                        : 'hg-modal-info-box'
                    }
                    data-testid="cloudsync-conflict-policy-desc"
                  >
                    <p style={{ margin: 0 }}>
                      {getCloudSyncConflictPolicyOption(newTaskDownloadConflictPolicy).description}
                    </p>
                  </div>
                  {newTaskDownloadConflictPolicy === 'overwrite' ? (
                    <HyperGlassCheckbox
                      id={`cloudsync-confirm-overwrite-${providerId}`}
                      checked={confirmOverwriteConflict}
                      disabled={mutationBusy}
                      onChange={(checked) => {
                        setConfirmOverwriteConflict(checked);
                        newTaskValidation.setFormError(null);
                      }}
                      label="我已确认：覆盖策略会用云端文件替换 NAS 本地已有同名文件"
                      testId="cloudsync-confirm-overwrite-checkbox"
                    />
                  ) : null}
                </div>
              ) : null}

              {newTaskDirection === 'bidirectional' ? (
                <AdaptivePicker
                  label="双向冲突策略"
                  sheetTitle="选择双向同步冲突处理策略"
                  variant="dual-line"
                  options={CLOUD_SYNC_CONFLICT_POLICY_OPTIONS}
                  value={newTaskBidirConflictPolicy}
                  disabled={mutationBusy}
                  onChange={(nextPolicy) => {
                    setNewTaskBidirConflictPolicy(nextPolicy);
                    newTaskValidation.setFormError(null);
                  }}
                  testId="cloudsync-conflict-policy-picker"
                />
              ) : null}

              <div>
                <label className="hg-field-label" htmlFor="cloudsync-new-task-nas-path">
                  NAS 目录
                </label>
                <div className="hg-folder-new-row">
                  <input
                    id="cloudsync-new-task-nas-path"
                    type="text"
                    readOnly
                    className="hg-input hg-tabular-nums"
                    value={newTaskNasPath}
                    {...newTaskValidation.getFieldAriaProps('nasPath', { errorId: newTaskErrorId })}
                  />
                  <button
                    id="cloudsync-choose-nas-btn"
                    type="button"
                    className="hg-btn"
                    disabled={mutationBusy}
                    onClick={() => setFolderPickerOpen(true)}
                    data-testid="cloudsync-choose-nas-btn"
                  >
                    选择目录…
                  </button>
                </div>
              </div>

              <div>
                <label className="hg-field-label" htmlFor="cloudsync-new-task-cloud-path">
                  {providerMeta.providerName}目录
                </label>
                <div className="hg-folder-new-row">
                  <input
                    id="cloudsync-new-task-cloud-path"
                    type="text"
                    placeholder="/Backup/MiNAS_Photos"
                    className="hg-input hg-tabular-nums"
                    disabled={mutationBusy}
                    value={newTaskCloudPath}
                    {...newTaskValidation.getFieldAriaProps('cloudPath', { errorId: newTaskErrorId })}
                    onChange={(e) => {
                      setNewTaskCloudPath(e.target.value);
                      newTaskValidation.clearFieldError('cloudPath');
                    }}
                  />
                </div>
              </div>

              <TransferRouteSummary
                directionLabel={
                  newTaskDirection === 'upload'
                    ? `NAS → ${providerMeta.providerName} · 上传`
                    : newTaskDirection === 'bidirectional'
                      ? `NAS ⇄ ${providerMeta.providerName} · 双向同步`
                      : `${providerMeta.providerName} → NAS · 下载`
                }
                sourceLabel={newTaskDirection === 'bidirectional' ? '本地目录' : '来源'}
                destinationLabel={newTaskDirection === 'bidirectional' ? '云端目录' : '目的地'}
                source={
                  newTaskDirection === 'upload' || newTaskDirection === 'bidirectional'
                    ? newTaskNasPath.trim()
                      ? `NAS · ${newTaskNasPath.trim()}`
                      : 'NAS · 待选择'
                    : newTaskCloudPath.trim()
                      ? `${providerMeta.providerName} · ${newTaskCloudPath.trim()}`
                      : `${providerMeta.providerName} · 待选择`
                }
                destination={
                  newTaskDirection === 'upload' || newTaskDirection === 'bidirectional'
                    ? newTaskCloudPath.trim()
                      ? `${providerMeta.providerName} · ${newTaskCloudPath.trim()}`
                      : `${providerMeta.providerName} · 待选择`
                    : newTaskNasPath.trim()
                      ? `NAS · ${newTaskNasPath.trim()}`
                      : 'NAS · 待选择'
                }
                sourcePending={
                  newTaskDirection === 'upload' || newTaskDirection === 'bidirectional'
                    ? !newTaskNasPath.trim()
                    : !newTaskCloudPath.trim()
                }
                destinationPending={
                  newTaskDirection === 'upload' || newTaskDirection === 'bidirectional'
                    ? !newTaskCloudPath.trim()
                    : !newTaskNasPath.trim()
                }
                statusHint={
                  !newTaskNasPath.trim()
                    ? '请先选择 NAS 目录'
                    : !newTaskCloudPath.trim()
                      ? `请先填写${providerMeta.providerName}目录`
                      : null
                }
                testId="cloudsync-route-summary"
                directionTestId="cloudsync-summary-direction"
                sourceTestId="cloudsync-summary-source"
                destinationTestId="cloudsync-summary-destination"
                statusHintTestId="cloudsync-route-summary-hint"
              />

              <AdaptivePicker
                label="运行计划"
                sheetTitle="选择云同步运行计划"
                variant="wheel"
                options={WEBDAV_SCHEDULE_OPTIONS}
                value={newTaskSchedule}
                disabled={mutationBusy}
                onChange={(nextSchedule) => {
                  setNewTaskSchedule(nextSchedule);
                  newTaskValidation.setFormError(null);
                }}
                testId="cloudsync-schedule-picker"
              />
              {/* File exclusion rules */}
              <div>
                <label className="hg-field-label" htmlFor="cloudsync-exclude-globs">
                  排除路径 / Glob 规则（每行一条或逗号分隔）
                </label>
                <HyperGlassTextarea
                  id="cloudsync-exclude-globs"
                  variant="code"
                  rows={3}
                  disabled={mutationBusy}
                  placeholder={'*.tmp\n.DS_Store\n@eaDir/**'}
                  value={newTaskExcludeGlobs}
                  onChange={(e) => {
                    setNewTaskExcludeGlobs(e.target.value);
                    newTaskValidation.setFormError(null);
                  }}
                  data-testid="cloudsync-exclude-globs-input"
                />
              </div>

              <div>
                <label className="hg-field-label" htmlFor="cloudsync-exclude-extensions">
                  排除扩展名（逗号分隔，如 .tmp, .log, .part）
                </label>
                <input
                  id="cloudsync-exclude-extensions"
                  type="text"
                  className="hg-input hg-tabular-nums"
                  disabled={mutationBusy}
                  placeholder=".tmp, .log, .part"
                  value={newTaskExcludeExtensions}
                  onChange={(e) => {
                    setNewTaskExcludeExtensions(e.target.value);
                    newTaskValidation.setFormError(null);
                  }}
                  data-testid="cloudsync-exclude-extensions-input"
                />
              </div>

              {/* Size cap & bandwidth throttling */}
              <div
                style={{
                  display: 'grid',
                  gridTemplateColumns: 'repeat(auto-fit, minmax(150px, 1fr))',
                  gap: 12,
                }}
              >
                <div>
                  <label className="hg-field-label" htmlFor="cloudsync-max-file-size-mb">
                    单文件上限（0 不限）
                  </label>
                  <HyperGlassNumberInput
                    id="cloudsync-max-file-size-mb"
                    value={newTaskMaxFileSizeMb}
                    {...newTaskValidation.getFieldAriaProps('maxFileSize', {
                      errorId: newTaskErrorId,
                    })}
                    onChange={(val) => {
                      setNewTaskMaxFileSizeMb(val);
                      newTaskValidation.clearFieldError('maxFileSize');
                    }}
                    min={0}
                    step={50}
                    unit="MB"
                    stepperLabel="单文件上限"
                    disabled={mutationBusy}
                    data-testid="cloudsync-max-file-size-input"
                  />
                </div>
                <div>
                  <label className="hg-field-label" htmlFor="cloudsync-upload-limit-kbps">
                    上传限速（0 不限）
                  </label>
                  <HyperGlassNumberInput
                    id="cloudsync-upload-limit-kbps"
                    value={newTaskUploadLimitKbps}
                    {...newTaskValidation.getFieldAriaProps('uploadLimit', {
                      errorId: newTaskErrorId,
                    })}
                    onChange={(val) => {
                      setNewTaskUploadLimitKbps(val);
                      newTaskValidation.clearFieldError('uploadLimit');
                    }}
                    min={0}
                    step={128}
                    unit="KB/s"
                    stepperLabel="上传限速"
                    disabled={mutationBusy}
                    data-testid="cloudsync-upload-limit-input"
                  />
                </div>
                <div>
                  <label className="hg-field-label" htmlFor="cloudsync-download-limit-kbps">
                    下载限速（0 不限）
                  </label>
                  <HyperGlassNumberInput
                    id="cloudsync-download-limit-kbps"
                    value={newTaskDownloadLimitKbps}
                    {...newTaskValidation.getFieldAriaProps('downloadLimit', {
                      errorId: newTaskErrorId,
                    })}
                    onChange={(val) => {
                      setNewTaskDownloadLimitKbps(val);
                      newTaskValidation.clearFieldError('downloadLimit');
                    }}
                    min={0}
                    step={128}
                    unit="KB/s"
                    stepperLabel="下载限速"
                    disabled={mutationBusy}
                    data-testid="cloudsync-download-limit-input"
                  />
                </div>
              </div>
        </div>
      </HyperGlassModal>

      {/* Transfer History Modal */}
      <HyperGlassModal
        isOpen={Boolean(historyModalTask)}
        modalId={`cloudsync-history-modal-${providerId}`}
        title={historyModalTask ? `传输历史 · ${historyModalTask.name}` : '传输历史'}
        triggerElementId={historyModalTriggerId || undefined}
        backdropTestId="cloudsync-history-modal"
        closeAriaLabel="关闭传输历史弹窗"
        closeButtonAutoFocus
        onClose={handleCloseHistoryModal}
        footer={({ onRequestClose }) => (
          <div
            style={{
              display: 'flex',
              flexWrap: 'wrap',
              alignItems: 'center',
              justifyContent: 'space-between',
              gap: 10,
              width: '100%',
            }}
          >
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                disabled={historyLoading || historyPage <= 1 || !historyModalTask}
                onClick={() =>
                  historyModalTask && void fetchTaskHistory(historyModalTask.id, historyPage - 1)
                }
                data-testid="cloudsync-history-prev-btn"
              >
                上一页
              </button>
              <span
                className="hg-tabular-nums"
                style={{ fontSize: 12.5, color: 'var(--text-secondary)' }}
                data-testid="cloudsync-history-page-info"
              >
                第 {historyPage} / {historyTotalPages} 页（共 {historyTotal} 条）
              </span>
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                disabled={historyLoading || historyPage >= historyTotalPages || !historyModalTask}
                onClick={() =>
                  historyModalTask && void fetchTaskHistory(historyModalTask.id, historyPage + 1)
                }
                data-testid="cloudsync-history-next-btn"
              >
                下一页
              </button>
            </div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                disabled={historyLoading || !historyModalTask}
                onClick={() =>
                  historyModalTask && void fetchTaskHistory(historyModalTask.id, historyPage)
                }
                data-testid="cloudsync-history-refresh-btn"
              >
                {historyLoading ? '加载中…' : '刷新'}
              </button>
              <button type="button" className="hg-btn hg-btn-primary hg-btn-sm" onClick={onRequestClose}>
                关闭
              </button>
            </div>
          </div>
        )}
      >
        <div className="hg-workbench-stack" style={{ gap: 10 }}>
          {historyError ? (
            <div className="hg-modal-danger-box" role="alert" data-testid="cloudsync-history-error">
              {historyError}
            </div>
          ) : null}

          {historyLoading && historyEntries.length === 0 ? (
            <div className="hg-modal-info-box" style={{ textAlign: 'center', padding: '20px 16px' }}>
              正在读取传输历史…
            </div>
          ) : historyEntries.length === 0 ? (
            <div
              className="hg-modal-info-box"
              style={{ textAlign: 'center', padding: '20px 16px' }}
              data-testid="cloudsync-history-empty"
            >
              暂无传输历史记录
            </div>
          ) : (
            <div
              className="hg-workbench-stack"
              style={{ gap: 8 }}
              data-testid="cloudsync-history-list"
            >
              {historyEntries.map((entry) => {
                const statusMeta = HISTORY_STATUS_META[entry.status] ?? {
                  label: entry.status,
                  pillClass: 'hg-pill-system',
                };
                const dirLabel = HISTORY_DIRECTION_LABEL[entry.direction] ?? entry.direction;
                return (
                  <div
                    key={entry.id}
                    className="hg-dm-drive-card"
                    style={{ padding: '10px 12px' }}
                    data-testid={`cloudsync-history-row-${entry.id}`}
                  >
                    <div
                      style={{
                        display: 'flex',
                        flexWrap: 'wrap',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 8,
                      }}
                    >
                      <span
                        className="hg-tabular-nums"
                        style={{
                          fontWeight: 600,
                          fontSize: 13,
                          color: 'var(--text-primary)',
                          overflowWrap: 'anywhere',
                        }}
                      >
                        {entry.path}
                      </span>
                      <span className={`hg-dm-status-pill ${statusMeta.pillClass}`}>
                        {statusMeta.label}
                      </span>
                    </div>
                    <div
                      className="hg-tabular-nums"
                      style={{
                        display: 'flex',
                        flexWrap: 'wrap',
                        gap: 12,
                        marginTop: 4,
                        fontSize: 12,
                        color: 'var(--text-secondary)',
                      }}
                    >
                      <span>方向：{dirLabel}</span>
                      <span>大小：{formatCloudSyncBytes(entry.bytes)}</span>
                      <span>时间：{formatCloudSyncHistoryTimestamp(entry.timestamp)}</span>
                    </div>
                    {entry.reason ? (
                      <div
                        style={{
                          marginTop: 4,
                          fontSize: 12,
                          color: 'var(--text-muted)',
                          overflowWrap: 'anywhere',
                        }}
                      >
                        {entry.reason}
                      </div>
                    ) : null}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </HyperGlassModal>

      {folderPickerOpen ? (
        <FolderBrowserModal
          modalId="cloudsync-folder-modal-nas"
          title="选择 NAS 同步目录"
          storageLabel="小米 NAS 本地存储池"
          directories={nasDirectories}
          initialPath={newTaskNasPath}
          triggerElementId="cloudsync-choose-nas-btn"
          loadingDirectories={loadingDirectories}
          loadError={dirLoadError}
          onBrowseDirectory={handleBrowseNasDirectory}
          onCreateSubfolder={handleCreateNasSubfolder}
          onCancel={() => {
            invalidatePendingDirBrowse();
            setFolderPickerOpen(false);
          }}
          onConfirm={(selected) => {
            invalidatePendingDirBrowse();
            setNewTaskNasPath(selected);
            newTaskValidation.clearFieldError('nasPath');
            setFolderPickerOpen(false);
          }}
        />
      ) : null}

      <ConfirmActionModal {...confirmAction.modalProps} />
    </div>
  );
};
