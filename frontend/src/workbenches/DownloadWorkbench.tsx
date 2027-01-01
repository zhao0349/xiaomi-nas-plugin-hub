import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ConfirmActionModal, useConfirmAction } from '../components/ConfirmActionModal';
import {
  FolderBrowserModal,
  type FolderCreateSubfolderResponse,
} from '../components/FolderBrowserModal';
import { HyperGlassCheckbox } from '../components/HyperGlassCheckbox';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import { HyperGlassModal } from '../components/HyperGlassModal';
import { useNotificationCenter } from '../components/NotificationCenterProvider';
import { ProgressBar } from '../components/ProgressBar';
import { WorkbenchListState } from '../components/WorkbenchListState';
import { SegmentedControl } from '../components/SegmentedControl';
import { copyTextToClipboard } from '../lib/clipboard';
import {
  OPERATION_POLL_INTERVAL_MS,
  extractActiveOperationFromPayload,
  findConflictingOperation,
  isOperationActive,
  mergeOperationSnapshot,
  normalizeOperationList,
  type OperationSnapshot,
} from '../lib/operationState';
import {
  DOWNLOAD_FILTER_OPTIONS,
  DOWNLOAD_TASK_POLL_INTERVAL_MS,
  EMPTY_NAS_DIRECTORIES,
  type DownloadManagedEngineSnapshot,
  type DownloadOrphanTaskItem,
  type DownloadTaskFilter,
  type DownloadTaskItem,
  filterDownloadTasks,
  formatBackendUnavailableMessage,
  formatDownloadDeleteNotice,
  formatDownloadOrphanClearNotice,
  formatDownloadOrphanSummary,
  hasActiveDownloadTasks,
  inferDownloadTaskName,
  isDownloadEngineHealthy,
  normalizeDownloadEngineStatusPayload,
  normalizeDownloadOrphanTasks,
  resolveDownloadDeleteModalModel,
  resolveDownloadTaskCardModel,
  stepSpeedLimitValue,
} from '../lib/pluginWorkbenches';
import { useVisibilityPolling } from '../lib/visibilityPolling';
import {
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../lib/workbenchClient';

interface LiveDownloadStatusPayload {
  ok?: boolean;
  providerId?: string;
  poolReady?: boolean;
  speedLimits?: {
    downloadLimitMib?: number;
    uploadLimitMib?: number;
  };
  tasks?: DownloadTaskItem[];
  orphanTasks?: DownloadOrphanTaskItem[];
  directories?: string[];
  operations?: unknown[];
  error?: string;
}

interface LiveDownloadOrphanClearPayload {
  ok?: boolean;
  clearedCount?: number;
  cleanedFilesCount?: number;
  tempCleanupSkipped?: boolean;
  orphanTasks?: DownloadOrphanTaskItem[];
  error?: string;
}

interface LiveDownloadDirectoriesPayload {
  ok?: boolean;
  path?: string;
  directories?: string[];
  error?: string;
}

interface LiveDownloadActionPayload {
  ok?: boolean;
  deletedTaskId?: string;
  deferredEngineCancel?: boolean;
  deferredFileCleanup?: boolean;
  fileCleanupSkipped?: boolean;
  unverifiedFilesKept?: number;
  task?: DownloadTaskItem;
  speedLimits?: {
    downloadLimitMib?: number;
    uploadLimitMib?: number;
  };
  error?: string;
}

export interface DownloadWorkbenchProps {
  providerId: 'qbittorrent' | 'motrix';
}

export interface DownloadLiveStatusFetchHandlers<TStatus, TEngine> {
  request: AbortController;
  isCurrentRequest: () => boolean;
  isMounted: () => boolean;
  fetchStatus: (signal: AbortSignal) => Promise<TStatus>;
  fetchEngine: (signal: AbortSignal) => Promise<TEngine>;
  onStatusResolved: (res: TStatus) => boolean;
  onStatusRejected?: (reason: unknown) => void;
  onTaskListSettled: () => void;
  onEngineResolved: (res: TEngine) => void;
  onEngineRejected?: (reason: unknown) => void;
  onAllSettled: () => void;
}

export async function runDownloadLiveStatusFetch<TStatus, TEngine>(
  handlers: DownloadLiveStatusFetchHandlers<TStatus, TEngine>,
): Promise<boolean> {
  const {
    request,
    isCurrentRequest,
    isMounted,
    fetchStatus,
    fetchEngine,
    onStatusResolved,
    onStatusRejected,
    onTaskListSettled,
    onEngineResolved,
    onEngineRejected,
    onAllSettled,
  } = handlers;

  const isStale = () =>
    request.signal.aborted || !isMounted() || !isCurrentRequest();

  try {
    const statusPromise = fetchStatus(request.signal);
    const enginePromise = fetchEngine(request.signal);

    const handleStatus = async (): Promise<boolean> => {
      try {
        const statusRes = await statusPromise;
        if (isStale()) {
          return false;
        }
        return onStatusResolved(statusRes);
      } catch (err) {
        if (!isStale()) {
          onStatusRejected?.(err);
        }
        return false;
      } finally {
        if (!isStale()) {
          onTaskListSettled();
        }
      }
    };

    const handleEngine = async (): Promise<void> => {
      try {
        const engineRes = await enginePromise;
        if (isStale()) {
          return;
        }
        onEngineResolved(engineRes);
      } catch (err) {
        if (!isStale()) {
          onEngineRejected?.(err);
        }
      }
    };

    const [statusSettled] = await Promise.allSettled([
      handleStatus(),
      handleEngine(),
    ]);
    if (isStale()) {
      return false;
    }
    return statusSettled.status === 'fulfilled' && statusSettled.value;
  } finally {
    if (isCurrentRequest()) {
      onAllSettled();
    }
  }
}

function formatDownloadLoadError(
  prefix: string,
  detail: string | null | undefined,
  suffix: string,
): string {
  const cleaned = typeof detail === 'string' ? detail.trim().replace(/[。.]$/, '') : '';
  return cleaned ? `${prefix}（${cleaned}），${suffix}` : `${prefix}，${suffix}`;
}

export const DownloadWorkbench: React.FC<DownloadWorkbenchProps> = ({
  providerId,
}) => {
  const isQb = providerId === 'qbittorrent';
  const confirmAction = useConfirmAction();
  const [filter, setFilter] = useState<DownloadTaskFilter>('all');
  const [tasks, setTasks] = useState<DownloadTaskItem[]>([]);
  const [orphanTasks, setOrphanTasks] = useState<DownloadOrphanTaskItem[]>([]);
  const [downloadLimitMib, setDownloadLimitMib] = useState<number>(isQb ? 80 : 120);
  const [uploadLimitMib, setUploadLimitMib] = useState<number>(isQb ? 20 : 30);
  const [newTaskModalOpen, setNewTaskModalOpen] = useState<boolean>(false);
  const [newTaskError, setNewTaskError] = useState<string | null>(null);
  const [folderModalOpen, setFolderModalOpen] = useState<boolean>(false);
  const [magnetOrUrl, setMagnetOrUrl] = useState<string>('');
  const [savePath, setSavePath] = useState<string>('');
  const { refresh: refreshNotifications, summary: notifSummary, toast } = useNotificationCenter();
  const notifActiveCountRef = useRef<number>(notifSummary.activeCount);
  notifActiveCountRef.current = notifSummary.activeCount;
  const followUpNotifTimerRef = useRef<number | null>(null);
  const scheduleNotificationRefresh = useCallback(() => {
    void refreshNotifications();
    if (typeof window !== 'undefined') {
      if (followUpNotifTimerRef.current !== null) {
        window.clearTimeout(followUpNotifTimerRef.current);
      }
      followUpNotifTimerRef.current = window.setTimeout(() => {
        followUpNotifTimerRef.current = null;
        void refreshNotifications();
      }, 300);
    }
  }, [refreshNotifications]);
  useEffect(() => () => {
    if (followUpNotifTimerRef.current !== null && typeof window !== 'undefined') {
      window.clearTimeout(followUpNotifTimerRef.current);
      followUpNotifTimerRef.current = null;
    }
  }, []);
  const setNotice = useCallback(
    (msg: string | null) => {
      if (msg) {
        toast(msg);
      }
    },
    [toast],
  );
  const [liveLoaded, setLiveLoaded] = useState<boolean>(false);
  const [statusLoadError, setStatusLoadError] = useState<string | null>(null);
  const [engineLoadError, setEngineLoadError] = useState<string | null>(null);
  const [poolReady, setPoolReady] = useState<boolean>(false);
  const [nasDirectories, setNasDirectories] = useState<readonly string[]>(EMPTY_NAS_DIRECTORIES);
  const [loadingStatus, setLoadingStatus] = useState<boolean>(
    () => typeof window !== 'undefined' && resolveWorkbenchRuntimeContext(providerId) !== null,
  );
  const [loadingTaskList, setLoadingTaskList] = useState<boolean>(
    () => typeof window !== 'undefined' && resolveWorkbenchRuntimeContext(providerId) !== null,
  );
  const [trackedProviderId, setTrackedProviderId] = useState(providerId);
  if (trackedProviderId !== providerId) {
    setTrackedProviderId(providerId);
    setTasks([]);
    setLiveLoaded(false);
    setStatusLoadError(null);
    setEngineLoadError(null);
    const hasRuntimeCtx =
      typeof window !== 'undefined' && resolveWorkbenchRuntimeContext(providerId) !== null;
    setLoadingStatus(hasRuntimeCtx);
    setLoadingTaskList(hasRuntimeCtx);
  }
  const [loadingDirectories, setLoadingDirectories] = useState<boolean>(false);
  const [dirLoadError, setDirLoadError] = useState<string | null>(null);
  const [mutationBusy, setMutationBusy] = useState<boolean>(false);
  const [deleteModalTask, setDeleteModalTask] = useState<DownloadTaskItem | null>(null);
  const [deleteWithFilesChecked, setDeleteWithFilesChecked] = useState<boolean>(true);
  const [deleteTaskError, setDeleteTaskError] = useState<string | null>(null);
  const statusRequestRef = useRef<AbortController | null>(null);
  const taskPollRef = useRef<AbortController | null>(null);
  const dirBrowseControllerRef = useRef<AbortController | null>(null);
  const dirBrowseSeqRef = useRef(0);
  const mountedRef = useRef(true);
  const taskChangeRef = useRef(0);
  const beginMutation = () => {
    taskChangeRef.current++;
    taskPollRef.current?.abort();
    setMutationBusy(true);
  };
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      dirBrowseControllerRef.current?.abort();
    };
  }, []);
  const [engineSnapshot, setEngineSnapshot] = useState<DownloadManagedEngineSnapshot | null>(null);
  const engineSnapshotRef = useRef<DownloadManagedEngineSnapshot | null>(null);
  engineSnapshotRef.current = engineSnapshot;
  const [engineImageInput, setEngineImageInput] = useState<string>(() =>
    isQb
      ? 'lscr.io/linuxserver/qbittorrent:5.2.3_v2.0.14-ls474'
      : 'ghcr.io/agalwood/motrix-server:2.0.0-beta.40',
  );
  const [engineMirrorPrefix, setEngineMirrorPrefix] = useState<string>('');
  const [engineConfigExpanded, setEngineConfigExpanded] = useState<boolean>(false);
  const [enginePanelExpanded, setEnginePanelExpanded] = useState<boolean>(false);
  const [natModalAction, setNatModalAction] = useState<'enable' | 'disable' | null>(null);
  const [natAckChecked, setNatAckChecked] = useState<boolean>(false);
  const [natModalError, setNatModalError] = useState<string | null>(null);
  const [operations, setOperations] = useState<OperationSnapshot[]>([]);
  const sessionOpIdsRef = useRef<Set<string>>(new Set());
  const prevActiveOpsRef = useRef<Map<string, OperationSnapshot>>(new Map());

  const fetchLiveStatus = useCallback(async (): Promise<boolean> => {
    const providerLabel = isQb ? 'qBittorrent' : 'Motrix';
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      setStatusLoadError(
        formatDownloadLoadError(
          `读取 ${providerLabel} 任务列表失败`,
          '缺少下载后端会话上下文',
          '请检查后端服务后重试。',
        ),
      );
      if (!engineSnapshotRef.current) {
        setEngineLoadError(
          formatDownloadLoadError(
            '无法探测本地容器与网络环境',
            '缺少下载后端会话上下文',
            '请检查插件服务后重试。',
          ),
        );
      }
      return false;
    }
    statusRequestRef.current?.abort();
    taskPollRef.current?.abort();
    const request = new AbortController();
    statusRequestRef.current = request;
    const taskChange = taskChangeRef.current;
    setLoadingStatus(true);
    setLoadingTaskList(true);
    setStatusLoadError(null);
    setEngineLoadError(null);
    const applyOperations = (rawOps: unknown) => {
      if (!Array.isArray(rawOps)) {
        return;
      }
      const nextOps = normalizeOperationList(rawOps);
      for (const op of nextOps) {
        if (isOperationActive(op)) {
          sessionOpIdsRef.current.add(op.operationId);
        }
      }
      setOperations(nextOps);
    };
    return runDownloadLiveStatusFetch({
      request,
      isCurrentRequest: () => statusRequestRef.current === request,
      isMounted: () => mountedRef.current,
      fetchStatus: (signal) =>
        workbenchApiGet<LiveDownloadStatusPayload>(ctx, '/api/status?filter=all', {
          signal,
        }),
      fetchEngine: (signal) =>
        workbenchApiGet<Record<string, unknown>>(ctx, '/api/engine/status', {
          timeoutMs: 8000,
          signal,
        }),
      onStatusResolved: (res) => {
        if (!res.ok || !res.data || res.data.ok !== true) {
          const statusErr = formatDownloadLoadError(
            `读取 ${providerLabel} 任务列表失败`,
            res.error,
            '请检查后端服务后重试。',
          );
          setStatusLoadError(statusErr);
          setNotice(statusErr);
          return false;
        }
        const payload = res.data;
        const dirs = Array.isArray(payload.directories)
          ? payload.directories.filter((d): d is string => typeof d === 'string' && d.trim().length > 0)
          : [];
        if (taskChange === taskChangeRef.current) {
          setTasks(Array.isArray(payload.tasks) ? payload.tasks : []);
          setOrphanTasks(normalizeDownloadOrphanTasks(payload.orphanTasks));
          if (typeof payload.speedLimits?.downloadLimitMib === 'number') {
            setDownloadLimitMib(payload.speedLimits.downloadLimitMib);
          }
          if (typeof payload.speedLimits?.uploadLimitMib === 'number') {
            setUploadLimitMib(payload.speedLimits.uploadLimitMib);
          }
        }
        setPoolReady(Boolean(payload.poolReady));
        setNasDirectories(dirs);
        setSavePath((prev) => (prev && dirs.includes(prev) ? prev : prev || dirs[0] || ''));
        setLiveLoaded(true);
        setStatusLoadError(null);
        if (taskChange === taskChangeRef.current) {
          applyOperations(payload.operations);
        }
        return true;
      },
      onStatusRejected: (reason) => {
        const errMsg = reason instanceof Error ? reason.message : undefined;
        const statusErr = formatDownloadLoadError(
          `读取 ${providerLabel} 任务列表失败`,
          errMsg,
          '请检查后端服务后重试。',
        );
        setStatusLoadError(statusErr);
        setNotice(statusErr);
      },
      onTaskListSettled: () => {
        setLoadingTaskList(false);
      },
      onEngineResolved: (engRes) => {
        if (engRes.ok && engRes.data) {
          if (taskChange === taskChangeRef.current) {
            applyOperations(engRes.data.operations);
          }
          const normalizedEng = normalizeDownloadEngineStatusPayload(engRes.data, providerId);
          if (normalizedEng) {
            engineSnapshotRef.current = normalizedEng;
            setEngineSnapshot(normalizedEng);
            setEngineLoadError(null);
            setEngineImageInput((prev) =>
              prev.trim()
                ? prev
                : normalizedEng.managedEngine.image || normalizedEng.managedEngine.defaultImage,
            );
            return;
          }
          setEngineLoadError(
            formatDownloadLoadError(
              '无法探测本地容器与网络环境',
              '受管引擎状态数据格式异常',
              '请检查插件服务后重试。',
            ),
          );
          return;
        }
        setEngineLoadError(
          formatDownloadLoadError(
            '无法探测本地容器与网络环境',
            engRes.error,
            '请检查插件服务后重试。',
          ),
        );
      },
      onEngineRejected: (reason) => {
        const errMsg = reason instanceof Error ? reason.message : undefined;
        setEngineLoadError(
          formatDownloadLoadError(
            '无法探测本地容器与网络环境',
            errMsg,
            '请检查插件服务后重试。',
          ),
        );
      },
      onAllSettled: () => {
        statusRequestRef.current = null;
        if (mountedRef.current) {
          setLoadingStatus(false);
        }
      },
    });
  }, [isQb, providerId, setNotice]);

  useEffect(() => {
    setFilter('all');
    setTasks([]);
    setOrphanTasks([]);
    setDownloadLimitMib(isQb ? 80 : 120);
    setUploadLimitMib(isQb ? 20 : 30);
    setNewTaskModalOpen(false);
    setNewTaskError(null);
    setFolderModalOpen(false);
    setMagnetOrUrl('');
    setSavePath('');
    setNotice(null);
    setLiveLoaded(false);
    setStatusLoadError(null);
    setEngineLoadError(null);
    setPoolReady(false);
    setNasDirectories(EMPTY_NAS_DIRECTORIES);
    setDirLoadError(null);
    setDeleteModalTask(null);
    setDeleteWithFilesChecked(true);
    setDeleteTaskError(null);
    engineSnapshotRef.current = null;
    setEngineSnapshot(null);
    setEngineImageInput(
      isQb
        ? 'lscr.io/linuxserver/qbittorrent:5.2.3_v2.0.14-ls474'
        : 'ghcr.io/agalwood/motrix-server:2.0.0-beta.40',
    );
    setEngineMirrorPrefix('');
    setEngineConfigExpanded(false);
    setEnginePanelExpanded(false);
    setNatModalAction(null);
    setNatAckChecked(false);
    setNatModalError(null);
    setOperations([]);
    sessionOpIdsRef.current.clear();
    prevActiveOpsRef.current.clear();
    void fetchLiveStatus();
    return () => {
      statusRequestRef.current?.abort();
      dirBrowseSeqRef.current += 1;
      dirBrowseControllerRef.current?.abort();
    };
  }, [fetchLiveStatus, isQb]);

  const invalidateDirBrowse = () => {
    dirBrowseSeqRef.current += 1;
    dirBrowseControllerRef.current?.abort();
    dirBrowseControllerRef.current = null;
    if (mountedRef.current) {
      setLoadingDirectories(false);
    }
  };

  const handleCloseNewTaskModal = () => {
    if (folderModalOpen || mutationBusy) {
      return;
    }
    setNewTaskError(null);
    setNewTaskModalOpen(false);
  };

  const handleCloseNatModal = () => {
    if (mutationBusy) {
      return;
    }
    setNatModalAction(null);
    setNatAckChecked(false);
    setNatModalError(null);
  };

  const recordIncomingOperation = useCallback((op: OperationSnapshot) => {
    sessionOpIdsRef.current.add(op.operationId);
    setOperations((prev) => mergeOperationSnapshot(prev, op));
    scheduleNotificationRefresh();
  }, [scheduleNotificationRefresh]);

  useEffect(() => {
    const nextMap = new Map<string, OperationSnapshot>();
    for (const op of operations) {
      if (isOperationActive(op)) {
        nextMap.set(op.operationId, op);
      }
    }
    prevActiveOpsRef.current = nextMap;
  }, [operations]);

  const hasActiveOperations = operations.some((op) => isOperationActive(op));

  useEffect(() => {
    if (!hasActiveOperations || typeof window === 'undefined') {
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      return;
    }
    let cancelled = false;
    let timerId: number | null = null;
    const controller = new AbortController();

    const pollOnce = async () => {
      if (cancelled || controller.signal.aborted) {
        return;
      }
      const res = await workbenchApiGet<{ ok?: boolean; operations?: unknown[] }>(
        ctx,
        '/api/engine/operations',
        { timeoutMs: 8000, signal: controller.signal },
      );
      if (cancelled || controller.signal.aborted) {
        return;
      }
      if (res.ok && res.data && Array.isArray(res.data.operations)) {
        const nextList = normalizeOperationList(res.data.operations);
        for (const op of nextList) {
          if (isOperationActive(op) || prevActiveOpsRef.current.has(op.operationId)) {
            sessionOpIdsRef.current.add(op.operationId);
          }
        }
        setOperations(nextList);

        const finishedOps: OperationSnapshot[] = [];
        for (const op of nextList) {
          if (!isOperationActive(op) && prevActiveOpsRef.current.has(op.operationId)) {
            prevActiveOpsRef.current.delete(op.operationId);
            finishedOps.push(op);
          }
        }

        if (finishedOps.length > 0) {
          scheduleNotificationRefresh();
          for (const doneOp of finishedOps) {
            if (doneOp.operationStatus === 'succeeded') {
              setEngineConfigExpanded(false);
              setEnginePanelExpanded(false);
              setNotice(`受管 ${isQb ? 'qBittorrent' : 'Motrix'} 下载引擎容器已部署并启动`);
            } else {
              setNotice(doneOp.error || '受管下载引擎部署任务未完成');
            }
          }
          if (!cancelled) {
            void fetchLiveStatus();
          }
        }

        const hasRunning = nextList.some((op) => isOperationActive(op));
        if (hasRunning && finishedOps.length === 0 && notifActiveCountRef.current === 0) {
          void refreshNotifications();
        }

        if (hasRunning && !cancelled) {
          timerId = window.setTimeout(() => {
            void pollOnce();
          }, OPERATION_POLL_INTERVAL_MS);
        }
        return;
      }

      if (!cancelled) {
        timerId = window.setTimeout(() => {
          void pollOnce();
        }, OPERATION_POLL_INTERVAL_MS);
      }
    };

    timerId = window.setTimeout(() => {
      void pollOnce();
    }, OPERATION_POLL_INTERVAL_MS);

    return () => {
      cancelled = true;
      controller.abort();
      if (timerId !== null) {
        window.clearTimeout(timerId);
      }
    };
  }, [fetchLiveStatus, hasActiveOperations, isQb, providerId, refreshNotifications, scheduleNotificationRefresh]);

  const hasActiveTasks = hasActiveDownloadTasks(tasks);

  // Lightweight background polling while live tasks are actively transferring/confirming/queued
  const ctx = typeof window === 'undefined' ? null : resolveWorkbenchRuntimeContext(providerId);
  const pollDownloadTasks = useCallback(
    async (signal: AbortSignal) => {
      const runtimeCtx = resolveWorkbenchRuntimeContext(providerId);
      if (!runtimeCtx) {
        return;
      }
      const res = await workbenchApiGet<LiveDownloadStatusPayload>(
        runtimeCtx,
        '/api/status?filter=all',
        { timeoutMs: 8000, signal },
      );
      if (signal.aborted) {
        return;
      }
      if (res.ok && res.data && res.data.ok === true) {
        const payload = res.data;
        const nextTasks = Array.isArray(payload.tasks) ? payload.tasks : [];
        setTasks(nextTasks);
        setOrphanTasks(normalizeDownloadOrphanTasks(payload.orphanTasks));
        setPoolReady(Boolean(payload.poolReady));
        setLiveLoaded(true);
        setStatusLoadError(null);
        return hasActiveDownloadTasks(nextTasks);
      }
      return true;
    },
    [providerId],
  );

  useVisibilityPolling({
    enabled: hasActiveTasks && !mutationBusy && !loadingStatus && Boolean(ctx),
    intervalMs: DOWNLOAD_TASK_POLL_INTERVAL_MS,
    poll: pollDownloadTasks,
    shouldSkip: () => Boolean(statusRequestRef.current),
    onControllerChange: (controller) => {
      taskPollRef.current = controller;
    },
  });

  const activeEngineOp = useMemo(
    () => findConflictingOperation(operations, { kinds: ['engine_deploy'] }),
    [operations],
  );

  const handleDeployManagedEngine = async () => {
    const actionLabel = `部署受管 ${isQb ? 'qBittorrent' : 'Motrix'} 下载引擎容器`;
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      setNotice(formatBackendUnavailableMessage(actionLabel));
      return;
    }
    beginMutation();
    setNotice(`正在提交受管 ${isQb ? 'qBittorrent' : 'Motrix'} 容器部署请求…`);
    try {
      const res = await workbenchApiPost<
        Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          operationId?: string;
          operationStatus?: string;
          engineStatus?: unknown;
        }
      >(ctx, '/api/engine/deploy', {
        image: engineImageInput.trim(),
        mirrorPrefix: engineMirrorPrefix.trim(),
        waitTimeoutSec: 0.4,
      });
      if (!res.ok || !res.data) {
        const conflictOp = extractActiveOperationFromPayload(res.data);
        if (conflictOp) {
          recordIncomingOperation(conflictOp);
        } else {
          scheduleNotificationRefresh();
        }
        setNotice(res.error || '受管下载引擎部署失败');
        return;
      }
      if (res.data.accepted || (res.data.operationId && res.data.operationStatus !== 'succeeded')) {
        const acceptedOp = extractActiveOperationFromPayload(res.data);
        if (acceptedOp) {
          recordIncomingOperation(acceptedOp);
        }
        setNotice(`已转入后台部署受管 ${isQb ? 'qBittorrent' : 'Motrix'} 引擎，可随时查看实时进度`);
        return;
      } else if (res.data.engineStatus) {
        const nextSnap = normalizeDownloadEngineStatusPayload(res.data.engineStatus, providerId);
        if (nextSnap) {
          engineSnapshotRef.current = nextSnap;
          setEngineSnapshot(nextSnap);
          setEngineLoadError(null);
        }
      }
      scheduleNotificationRefresh();
      await fetchLiveStatus();
      setEngineConfigExpanded(false);
      setNotice(`受管 ${isQb ? 'qBittorrent' : 'Motrix'} 下载引擎容器已部署并启动`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleManagedEngineAction = async (action: 'start' | 'stop') => {
    const actionLabel = `${action === 'start' ? '启动' : '停止'}受管 ${isQb ? 'qBittorrent' : 'Motrix'} 容器`;
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      setNotice(formatBackendUnavailableMessage(actionLabel));
      return;
    }
    beginMutation();
    try {
      const res = await workbenchApiPost<{ ok?: boolean; engineStatus?: unknown }>(
        ctx,
        '/api/engine/action',
        { action },
      );
      if (!res.ok || !res.data) {
        setNotice(res.error || `${actionLabel}失败`);
        return;
      }
      if (res.data.engineStatus) {
        const nextSnap = normalizeDownloadEngineStatusPayload(res.data.engineStatus, providerId);
        if (nextSnap) {
          engineSnapshotRef.current = nextSnap;
          setEngineSnapshot(nextSnap);
          setEngineLoadError(null);
        }
      }
      await fetchLiveStatus();
      setNotice(`已完成${actionLabel}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleUninstallManagedEngine = async (): Promise<string | null> => {
    const actionLabel = `卸载受管 ${isQb ? 'qBittorrent' : 'Motrix'} 容器`;
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      const errMsg = formatBackendUnavailableMessage(actionLabel);
      setNotice(errMsg);
      return errMsg;
    }
    beginMutation();
    setNotice('正在卸载受管下载引擎容器（已下载文件与配置目录将完整保留）…');
    try {
      const res = await workbenchApiPost<{ ok?: boolean; engineStatus?: unknown }>(
        ctx,
        '/api/engine/uninstall',
        {},
      );
      if (!res.ok || !res.data) {
        const errMsg = res.error || '卸载受管下载引擎失败';
        setNotice(errMsg);
        return errMsg;
      }
      if (res.data.engineStatus) {
        const nextSnap = normalizeDownloadEngineStatusPayload(res.data.engineStatus, providerId);
        if (nextSnap) {
          engineSnapshotRef.current = nextSnap;
          setEngineSnapshot(nextSnap);
          setEngineLoadError(null);
        }
      }
      await fetchLiveStatus();
      setNotice('已卸载受管下载引擎容器（全部已下载文件与引擎配置目录均已完整保留）');
      return null;
    } finally {
      setMutationBusy(false);
    }
  };

  const handleConfirmBridgeNatMutation = async () => {
    if (!natModalAction || !natAckChecked || mutationBusy) {
      return;
    }
    setNatModalError(null);
    const targetEnabled = natModalAction === 'enable';
    const actionLabel = targetEnabled ? '开启宿主机 docker0 出网 NAT' : '撤销宿主机 docker0 出网 NAT';
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      setNatModalError(formatBackendUnavailableMessage(actionLabel));
      return;
    }
    beginMutation();
    try {
      const res = await workbenchApiPost<{ ok?: boolean }>(ctx, '/api/engine/bridge-nat', {
        enabled: targetEnabled,
        confirmNatMutation: true,
      });
      if (!mountedRef.current) return;
      if (!res.ok || !res.data) {
        setNatModalError(res.error || `${actionLabel}失败`);
        return;
      }
      setNatModalAction(null);
      setNatAckChecked(false);
      setNatModalError(null);
      await fetchLiveStatus();
      setNotice(
        targetEnabled
          ? '已写入 docker0 POSTROUTING MASQUERADE 出网规则并持久化（未改动 FORWARD 链）'
          : '已撤销 docker0 POSTROUTING MASQUERADE 出网规则并清除开机重放标记',
      );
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
      const res = await workbenchApiGet<LiveDownloadDirectoriesPayload>(ctx, `/api/directories${qs}`, {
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
      return { ok: false, error: '缺少真实下载后端会话上下文。' };
    }
    const res = await workbenchApiPost<LiveDownloadDirectoriesPayload>(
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

  const visibleTasks = filterDownloadTasks(tasks, filter);

  const handleStepDownloadLimit = async (delta: number) => {
    if (!liveLoaded) {
      setNotice('尚未读取到真实下载引擎限速状态，请先刷新状态。');
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      setNotice('缺少下载后端会话上下文，无法保存全局下载限速。');
      return;
    }
    const nextVal = stepSpeedLimitValue(downloadLimitMib, delta, 5, 500);
    beginMutation();
    const res = await workbenchApiPost<LiveDownloadActionPayload>(ctx, '/api/limits', {
      downloadLimitMib: nextVal,
    });
    setMutationBusy(false);
    if (!res.ok || !res.data || res.data.ok !== true) {
      setNotice(res.error ?? '调整全局下载限速失败。');
      return;
    }
    const confirmed = res.data.speedLimits?.downloadLimitMib ?? nextVal;
    setDownloadLimitMib(confirmed);
    setNotice(`已将全局下载限速调整为 ${confirmed} MiB/s`);
  };

  const handleStepUploadLimit = async (delta: number) => {
    if (!liveLoaded) {
      setNotice('尚未读取到真实下载引擎限速状态，请先刷新状态。');
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      setNotice('缺少下载后端会话上下文，无法保存全局上传限速。');
      return;
    }
    const nextVal = stepSpeedLimitValue(uploadLimitMib, delta, 1, 200);
    beginMutation();
    const res = await workbenchApiPost<LiveDownloadActionPayload>(ctx, '/api/limits', {
      uploadLimitMib: nextVal,
    });
    setMutationBusy(false);
    if (!res.ok || !res.data || res.data.ok !== true) {
      setNotice(res.error ?? '调整全局上传限速失败。');
      return;
    }
    const confirmed = res.data.speedLimits?.uploadLimitMib ?? nextVal;
    setUploadLimitMib(confirmed);
    setNotice(`已将全局上传限速调整为 ${confirmed} MiB/s`);
  };

  const handleTogglePauseResume = async (taskId: string) => {
    const target = tasks.find((t) => t.id === taskId);
    if (!target) {
      return;
    }
    const { primaryToggleAction, primaryToggleLabel } = resolveDownloadTaskCardModel(target, providerId);
    if (!primaryToggleAction) return;
    const actionText = `${primaryToggleLabel}任务`;
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      setNotice('缺少下载后端会话上下文，无法操作下载任务。');
      return;
    }
    beginMutation();
    const res = await workbenchApiPost<LiveDownloadActionPayload>(ctx, '/api/tasks/action', {
      taskId,
      action: primaryToggleAction,
      deleteWithFiles: false,
    });
    setMutationBusy(false);
    if (!res.ok || !res.data || res.data.ok !== true) {
      setNotice(res.error ?? `${actionText}失败。`);
      return;
    }
    const updated = res.data.task;
    if (updated) {
      setTasks((prev) => prev.map((item) => (item.id === taskId ? updated : item)));
    }
    setNotice(`已${actionText}「${target.name}」`);
  };

  const deleteModalModel = deleteModalTask
    ? resolveDownloadDeleteModalModel(deleteModalTask)
    : null;

  const handleOpenDeleteModal = (task: DownloadTaskItem) => {
    const model = resolveDownloadDeleteModalModel(task);
    setDeleteModalTask(task);
    setDeleteWithFilesChecked(model.defaultDeleteWithFiles);
    setDeleteTaskError(null);
  };

  const handleCloseDeleteModal = () => {
    if (mutationBusy) {
      return;
    }
    setDeleteModalTask(null);
    setDeleteTaskError(null);
  };

  const handleConfirmDeleteTask = async () => {
    const target = deleteModalTask;
    if (!target) {
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      setDeleteTaskError('缺少下载后端会话上下文，无法删除下载任务。');
      return;
    }
    beginMutation();
    setDeleteTaskError(null);
    const deleteWithFiles = deleteWithFilesChecked;
    const res = await workbenchApiPost<LiveDownloadActionPayload>(ctx, '/api/tasks/action', {
      taskId: target.id,
      action: 'delete',
      deleteWithFiles,
      expectedCompleted: resolveDownloadDeleteModalModel(target).isCompleted,
    });
    setMutationBusy(false);
    if (!res.ok || !res.data || res.data.ok !== true) {
      if (res.errorCode === 'DELETE_SCOPE_CHANGED') {
        setDeleteModalTask(null);
        setNotice(res.error ?? '下载状态已变化，请重新打开删除确认。');
        await fetchLiveStatus();
        return;
      }
      setDeleteTaskError(res.error ?? '删除下载任务失败。');
      return;
    }
    setTasks((prev) => prev.filter((item) => item.id !== target.id));
    setDeleteModalTask(null);
    setDeleteTaskError(null);
    setNotice(
      formatDownloadDeleteNotice(target, {
        deleteWithFiles,
        deferredEngineCancel: Boolean(res.data.deferredEngineCancel),
        deferredFileCleanup: Boolean(res.data.deferredFileCleanup),
        fileCleanupSkipped: res.data.fileCleanupSkipped,
        unverifiedFilesKept: res.data.unverifiedFilesKept,
      }),
    );
  };

  const handleClearOrphanTasks = async (): Promise<string | null> => {
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      const errMsg = '缺少下载后端会话上下文，无法清除引擎残留任务。';
      setNotice(errMsg);
      return errMsg;
    }
    beginMutation();
    try {
      const res = await workbenchApiPost<LiveDownloadOrphanClearPayload>(
        ctx,
        '/api/tasks/orphans/clear',
        { deleteTempFiles: true },
      );
      if (!res.ok || !res.data || res.data.ok !== true) {
        const errMsg = res.error ?? '清除下载引擎残留任务失败。';
        setNotice(errMsg);
        return errMsg;
      }
      setOrphanTasks(normalizeDownloadOrphanTasks(res.data.orphanTasks));
      setNotice(
        formatDownloadOrphanClearNotice({
          clearedCount: res.data.clearedCount,
          cleanedFilesCount: res.data.cleanedFilesCount,
          tempCleanupSkipped: res.data.tempCleanupSkipped,
        }),
      );
      return null;
    } finally {
      setMutationBusy(false);
    }
  };

  const handleCopyTaskLink = async (
    task: DownloadTaskItem,
    sourceUri: string | null,
  ) => {
    if (!sourceUri) {
      setNotice(`任务「${task.name}」未记录原始下载链接。`);
      return;
    }
    const copied = await copyTextToClipboard(sourceUri);
    if (copied) {
      setNotice(`已复制「${task.name}」的下载链接`);
    } else {
      setNotice(`当前环境不支持一键写入剪贴板，请鼠标悬浮或手动复制「${task.name}」的下载链接。`);
    }
  };

  const handleAddDownloadTask = async () => {
    if (mutationBusy) {
      return;
    }
    setNewTaskError(null);
    const trimmed = magnetOrUrl.trim();
    if (!trimmed) {
      setNewTaskError('请先输入下载链接。');
      return;
    }
    const safeName = inferDownloadTaskName(trimmed, tasks.length + 1);
    if (!savePath.trim()) {
      setNewTaskError('请先选择 NAS 落盘保存目录。');
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      setNewTaskError('缺少下载后端会话上下文，无法创建下载任务。');
      return;
    }
    beginMutation();
    try {
      const res = await workbenchApiPost<LiveDownloadActionPayload>(ctx, '/api/tasks', {
        sourceUri: trimmed,
        savePath,
      });
      if (!mountedRef.current) return;
      if (!res.ok || !res.data || res.data.ok !== true) {
        setNewTaskError(res.error ?? '添加下载任务失败。');
        return;
      }
      setNewTaskError(null);
      setNewTaskModalOpen(false);
      setMagnetOrUrl('');
      const created = res.data.task;
      if (created) {
        setTasks((prev) => [created, ...prev.filter((item) => item.id !== created.id)]);
      }
      setNotice(`已添加下载任务「${res.data.task?.name ?? safeName}」至 ${savePath}`);
    } finally {
      if (mountedRef.current) {
        setMutationBusy(false);
      }
    }
  };

  return (
    <div className="hg-workbench-stack" data-testid={`download-workbench-${providerId}`}>
      {/* Top Overview & Global Speed Stepper Controls */}
      <section className="hg-dm-panel">
        <div className="hg-dm-panel-head">
          <div className="hg-dm-panel-title-wrap">
            <span className="hg-dm-section-icon">
              <HyperGlassIcon name="plugin-download" size={18} />
            </span>
            <div>
              <h2 className="hg-dm-panel-title">
                {isQb ? 'qBittorrent 极速下载工作台' : 'Motrix 多协议下载工作台'}
              </h2>
            </div>
          </div>

          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, alignItems: 'center' }}>
            <button
              type="button"
              className="hg-btn"
              disabled={loadingStatus || mutationBusy}
              onClick={() => void fetchLiveStatus()}
              data-testid="download-refresh-btn"
            >
              {loadingStatus ? '刷新中…' : '刷新状态'}
            </button>
            <button
              id="download-open-new-task-btn"
              type="button"
              className="hg-btn hg-btn-primary"
              onClick={() => {
                setNewTaskError(null);
                setNewTaskModalOpen(true);
              }}
              data-testid="download-open-new-task-btn"
            >
              <HyperGlassIcon name="plus" size={15} />
              <span>新建下载任务</span>
            </button>
          </div>
        </div>

        {liveLoaded && !poolReady ? (
          <div className="hg-modal-info-box" style={{ marginBottom: 12 }} data-testid="download-pool-warning">
            数据池 /nas/pool0/&lt;owner&gt;/data 当前未就绪，创建目录或下载落盘可能受限。
          </div>
        ) : null}

        {/* Managed Download Engine Controller & Read-Only Bridge NAT Preflight */}
        {(() => {
          const downloadEngineHealthy = isDownloadEngineHealthy(
            engineSnapshot,
            Boolean(activeEngineOp),
          );
          const isEnginePanelOpen = engineSnapshot
            ? !downloadEngineHealthy || Boolean(engineLoadError) || enginePanelExpanded
            : Boolean(activeEngineOp) || Boolean(engineLoadError) || enginePanelExpanded;
          const engineStatusBadge = !engineSnapshot
            ? engineLoadError
              ? { label: '探测失败', tone: 'hg-pill-danger' }
              : loadingStatus
                ? { label: '探测中', tone: 'hg-pill-neutral' }
                : { label: '未探测', tone: 'hg-pill-neutral' }
            : engineSnapshot.managedEngine.status === 'external_conflict'
              ? { label: '命名冲突', tone: 'hg-pill-danger' }
              : !engineSnapshot.diskSpace.sufficient
                ? { label: '空间不足', tone: 'hg-pill-warn' }
                : engineSnapshot.managedEngine.running
                  ? engineSnapshot.managedEngine.idleIoHardening.needsRedeploy
                    ? { label: '待重新部署', tone: 'hg-pill-warn' }
                    : { label: '● 运行中', tone: 'hg-pill-ok' }
                  : engineSnapshot.managedEngine.exists
                    ? { label: '已停止', tone: 'hg-pill-warn' }
                    : { label: '未部署', tone: 'hg-pill-warn' };
          const engineBarTitle =
            !engineSnapshot && engineLoadError
              ? '受管下载引擎 · 状态探测失败'
              : '受管下载引擎';
          const engineBarMeta = !engineSnapshot
            ? engineLoadError
              ? ''
              : loadingStatus
                ? '正在探测本地容器与网络环境'
                : '尚未探测本地容器与网络环境'
            : engineSnapshot.managedEngine.status === 'external_conflict'
              ? `外部同名容器 ${engineSnapshot.managedEngine.containerName}（已拒绝接管）`
              : engineSnapshot.managedEngine.running
                ? engineSnapshot.managedEngine.loopbackBind
                : engineSnapshot.managedEngine.exists
                  ? engineSnapshot.managedEngine.containerName
                  : '尚未部署受管容器';
          const deployIsPrimary = Boolean(engineSnapshot && !engineSnapshot.managedEngine.exists);

          return (
            <div
              className="hg-modal-info-box hg-engine-bar"
              style={{ marginBottom: 14 }}
              data-testid="download-managed-engine-panel"
            >
              <div className="hg-engine-bar-head">
                <div className="hg-engine-bar-summary">
                  <span
                    className={`hg-dm-status-pill ${engineStatusBadge.tone}`}
                    data-testid="download-engine-status-pill"
                  >
                    {engineStatusBadge.label}
                  </span>
                  <h3 className="hg-engine-bar-title">{engineBarTitle}</h3>
                  {engineBarMeta ? (
                    <span className="hg-engine-bar-meta hg-tabular-nums">{engineBarMeta}</span>
                  ) : null}
                </div>
                {!engineLoadError && (downloadEngineHealthy || !engineSnapshot) ? (
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm hg-engine-bar-toggle"
                    aria-expanded={isEnginePanelOpen}
                    onClick={() => setEnginePanelExpanded((prev) => !prev)}
                    data-testid="download-engine-panel-toggle"
                  >
                    <span>{isEnginePanelOpen ? '收起管理' : '引擎管理'}</span>
                    <HyperGlassIcon
                      name="chevron-down"
                      size={14}
                      className={isEnginePanelOpen ? 'hg-chevron-rotated' : ''}
                    />
                  </button>
                ) : null}
              </div>

              {isEnginePanelOpen ? (
                <div className="hg-engine-bar-body" data-testid="download-managed-engine-details">
                  <div className="hg-wb-toolbar">
                    <div>
                      {engineSnapshot ? (
                        <div
                          className="hg-status-strip hg-tabular-nums"
                          style={{ marginTop: 0, marginBottom: 0, padding: '6px 10px' }}
                        >
                          <span className="hg-status-chip">
                            /data 可用 {engineSnapshot.diskSpace.freeMiB} MiB（要求 ≥ {engineSnapshot.diskSpace.minRequiredMiB} MiB）
                          </span>
                          <span className="hg-status-chip">
                            {engineSnapshot.bridgeNat.docker0Cidr
                              ? `docker0：${engineSnapshot.bridgeNat.docker0Cidr}`
                              : 'docker0 未探测'}
                          </span>
                          <span className="hg-status-chip">
                            {engineSnapshot.bridgeNat.masqueradeRuleActive
                              ? '出网 NAT：已开启'
                              : engineSnapshot.bridgeNat.natNeeded
                                ? '出网 NAT：未开启（需授权）'
                                : '出网 NAT：未配置'}
                          </span>
                          <span className="hg-status-chip" data-testid="download-idle-io-chip">
                            {isQb
                              ? engineSnapshot.managedEngine.idleIoHardening.applied
                                ? '闲置降唤醒：已启用'
                                : engineSnapshot.managedEngine.idleIoHardening.needsRedeploy
                                  ? '闲置降唤醒：待重新部署生效'
                                  : '闲置降唤醒：默认启用'
                              : engineSnapshot.managedEngine.idleIoHardening.applied
                                ? '闲置减写盘：已启用'
                                : engineSnapshot.managedEngine.idleIoHardening.needsRedeploy
                                  ? '闲置减写盘：待重新部署生效'
                                  : '闲置减写盘：默认启用'}
                          </span>
                        </div>
                      ) : null}
                    </div>
                    <div className="hg-wb-actions">
                      <button
                        type="button"
                        className={deployIsPrimary ? 'hg-btn hg-btn-primary' : 'hg-btn'}
                        disabled={
                          Boolean(activeEngineOp) ||
                          mutationBusy ||
                          (engineSnapshot !== null &&
                            !engineSnapshot.diskSpace.sufficient)
                        }
                        onClick={() => void handleDeployManagedEngine()}
                        data-testid="download-engine-deploy-btn"
                      >
                        <span>
                          {activeEngineOp
                            ? '正在部署受管引擎…'
                            : engineSnapshot?.managedEngine.exists
                              ? '重新部署受管容器'
                              : '部署受管引擎'}
                        </span>
                      </button>
                      <button
                        type="button"
                        className="hg-btn"
                        aria-expanded={engineConfigExpanded}
                        aria-controls={`download-engine-image-form-${providerId}`}
                        disabled={Boolean(activeEngineOp) || mutationBusy}
                        onClick={() => setEngineConfigExpanded((prev) => !prev)}
                        data-testid="download-engine-config-toggle"
                      >
                        <span>{engineConfigExpanded ? '收起镜像选项' : '镜像与加速源'}</span>
                      </button>
                      {engineSnapshot?.managedEngine.canStart ? (
                        <button
                          type="button"
                          className="hg-btn"
                          disabled={Boolean(activeEngineOp) || mutationBusy}
                          onClick={() => void handleManagedEngineAction('start')}
                          data-testid="download-engine-start-btn"
                        >
                          <span>启动容器</span>
                        </button>
                      ) : null}
                      {engineSnapshot?.managedEngine.canStop ? (
                        <button
                          type="button"
                          className="hg-btn"
                          disabled={Boolean(activeEngineOp) || mutationBusy}
                          onClick={() => void handleManagedEngineAction('stop')}
                          data-testid="download-engine-stop-btn"
                        >
                          <span>停止容器</span>
                        </button>
                      ) : null}
                      {engineSnapshot?.managedEngine.canUninstall ? (
                        <button
                          id={`download-engine-uninstall-btn-${providerId}`}
                          type="button"
                          className="hg-btn hg-btn-danger-subtle"
                          disabled={Boolean(activeEngineOp) || mutationBusy}
                          onClick={() => {
                            const engineLabel = isQb ? 'qBittorrent' : 'Motrix';
                            confirmAction.requestConfirm({
                              modalId: `download-confirm-uninstall-engine-modal-${providerId}`,
                              title: `卸载受管 ${engineLabel} 容器`,
                              subtitle:
                                engineSnapshot.managedEngine.containerName ||
                                `受管 ${engineLabel} 下载引擎`,
                              warning:
                                '卸载后将立即停止并移除受管下载引擎容器，正在进行的下载任务会中断；已经下载到小米 NAS 存储池的文件与引擎配置目录会完整保留，不会被删除。',
                              confirmLabel: '确认卸载容器',
                              busyLabel: '正在卸载容器…',
                              triggerElementId: `download-engine-uninstall-btn-${providerId}`,
                              onConfirm: () => handleUninstallManagedEngine(),
                            });
                          }}
                          data-testid="download-engine-uninstall-btn"
                        >
                          <span>卸载受管容器</span>
                        </button>
                      ) : null}
                      <button
                        id="download-nat-open-modal-btn"
                        type="button"
                        className="hg-btn"
                        disabled={Boolean(activeEngineOp) || mutationBusy}
                        onClick={() => {
                          setNatAckChecked(false);
                          setNatModalAction(
                            engineSnapshot?.bridgeNat.masqueradeRuleActive ? 'disable' : 'enable',
                          );
                        }}
                        data-testid="download-nat-open-modal-btn"
                      >
                        <span>
                          {engineSnapshot?.bridgeNat.masqueradeRuleActive
                            ? '撤销 docker0 出网 NAT'
                            : '配置 docker0 出网 NAT'}
                        </span>
                      </button>
                    </div>
                  </div>
                  {engineLoadError ? (
                    <div
                      className="hg-modal-danger-box hg-inline-alert-row"
                      role="alert"
                      data-testid="download-engine-load-error"
                    >
                      <div className="hg-inline-alert-main">
                        <HyperGlassIcon name="alert-triangle" size={16} className="hg-inline-alert-icon" />
                        <span className="hg-inline-alert-text">{engineLoadError}</span>
                      </div>
                      <button
                        type="button"
                        className="hg-btn hg-btn-sm hg-inline-alert-action"
                        disabled={loadingStatus || mutationBusy}
                        onClick={() => void fetchLiveStatus()}
                        data-testid="download-engine-retry-btn"
                      >
                        {loadingStatus ? '探测中…' : '重试探测'}
                      </button>
                    </div>
                  ) : null}
                  {engineSnapshot?.managedEngine.idleIoHardening.needsRedeploy &&
                  engineSnapshot.managedEngine.idleIoHardening.summary ? (
                    <p
                      className="hg-field-label"
                      style={{ marginTop: 8, marginBottom: 0, color: 'var(--status-warn-text)' }}
                      data-testid="download-idle-io-hint"
                    >
                      {engineSnapshot.managedEngine.idleIoHardening.summary}
                    </p>
                  ) : null}
                  {engineConfigExpanded ? (
                    <div id={`download-engine-image-form-${providerId}`} className="hg-workbench-stack" style={{ marginTop: 10 }} data-testid="download-engine-image-form">
                      <div>
                        <label className="hg-field-label" htmlFor={`download-engine-image-${providerId}`}>
                          容器镜像引用（支持官方推荐 ARM64 镜像或自定义镜像名）
                        </label>
                        <input
                          id={`download-engine-image-${providerId}`}
                          type="text"
                          className="hg-input hg-tabular-nums"
                          value={engineImageInput}
                          onChange={(e) => setEngineImageInput(e.target.value)}
                          data-testid="download-engine-image-input"
                        />
                      </div>
                      <div>
                        <label className="hg-field-label" htmlFor={`download-engine-mirror-${providerId}`}>
                          镜像加速前缀（可选，例如 docker.m.daocloud.io，不含 https://）
                        </label>
                        <input
                          id={`download-engine-mirror-${providerId}`}
                          type="text"
                          className="hg-input hg-tabular-nums"
                          placeholder="可选：留空则直接拉取上方镜像引用"
                          value={engineMirrorPrefix}
                          onChange={(e) => setEngineMirrorPrefix(e.target.value)}
                          data-testid="download-engine-mirror-input"
                        />
                      </div>
                    </div>
                  ) : null}
                </div>
              ) : null}
            </div>
          );
        })()}

        {/* Category I Inline SegmentedControl + Custom Stepper Speed Limits */}
        <div className="hg-wb-toolbar" style={{ marginBottom: 14 }}>
          <SegmentedControl
            ariaLabel="下载任务状态筛选"
            dataTestId="download-status-segmented"
            value={filter}
            onChange={(nextId) => setFilter(nextId as DownloadTaskFilter)}
            options={DOWNLOAD_FILTER_OPTIONS.map((opt) => ({
              id: opt.value,
              label: opt.label,
              testId: `download-filter-${opt.value}`,
            }))}
          />

          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'center' }}>
            <div className="hg-stepper-box" data-testid="download-speed-stepper">
              <span style={{ fontSize: 12, color: 'var(--text-secondary)', fontWeight: 600 }}>
                下载限速
              </span>
              <button
                type="button"
                className="hg-stepper-btn"
                aria-label="降低下载限速"
                disabled={mutationBusy}
                onClick={() => void handleStepDownloadLimit(-10)}
                data-testid="download-limit-dec-btn"
              >
                −
              </button>
              <span className="hg-stepper-val" data-testid="download-limit-value">
                {liveLoaded ? `${downloadLimitMib} MiB/s` : '未读取'}
              </span>
              <button
                type="button"
                className="hg-stepper-btn"
                aria-label="提高下载限速"
                disabled={mutationBusy}
                onClick={() => void handleStepDownloadLimit(10)}
                data-testid="download-limit-inc-btn"
              >
                +
              </button>
            </div>

            <div className="hg-stepper-box" data-testid="upload-speed-stepper">
              <span style={{ fontSize: 12, color: 'var(--text-secondary)', fontWeight: 600 }}>
                上传限速
              </span>
              <button
                type="button"
                className="hg-stepper-btn"
                aria-label="降低上传限速"
                disabled={mutationBusy}
                onClick={() => void handleStepUploadLimit(-5)}
                data-testid="upload-limit-dec-btn"
              >
                −
              </button>
              <span className="hg-stepper-val" data-testid="upload-limit-value">
                {liveLoaded ? `${uploadLimitMib} MiB/s` : '未读取'}
              </span>
              <button
                type="button"
                className="hg-stepper-btn"
                aria-label="提高上传限速"
                disabled={mutationBusy}
                onClick={() => void handleStepUploadLimit(5)}
                data-testid="upload-limit-inc-btn"
              >
                +
              </button>
            </div>
          </div>
        </div>

        {orphanTasks.length > 0 ? (
          <div
            className="hg-modal-info-box"
            role="status"
            data-testid="download-orphan-banner"
            style={{
              display: 'flex',
              flexWrap: 'wrap',
              alignItems: 'center',
              justifyContent: 'space-between',
              gap: 10,
              marginBottom: 12,
            }}
          >
            <div style={{ flex: '1 1 260px', fontSize: 13, lineHeight: 1.5 }}>
              检测到下载引擎中存在 {orphanTasks.length} 个未登记的残留任务（
              {formatDownloadOrphanSummary(orphanTasks)}），可能仍在后台下载或于重启后恢复。
            </div>
            <button
              id={`download-clear-orphans-btn-${providerId}`}
              type="button"
              className="hg-btn hg-btn-sm hg-btn-danger-subtle"
              disabled={mutationBusy}
              onClick={() => {
                confirmAction.requestConfirm({
                  modalId: `download-confirm-clear-orphans-modal-${providerId}`,
                  title: '清除残留下载任务',
                  subtitle: `共 ${orphanTasks.length} 个未登记残留任务`,
                  warning:
                    '清除后将从下载引擎移除这些未登记的残留任务，并删除对应的未完成临时文件；已登记的正常下载任务及已完成的文件不受影响。',
                  confirmLabel: '确认清除残留任务',
                  busyLabel: '正在清除…',
                  triggerElementId: `download-clear-orphans-btn-${providerId}`,
                  onConfirm: () => handleClearOrphanTasks(),
                });
              }}
              data-testid="download-clear-orphans-btn"
            >
              {mutationBusy ? '清除中…' : '一键清除残留任务'}
            </button>
          </div>
        ) : null}

        {/* Task List with Type B Task Completion Progress Bars */}
        <div className="hg-dm-docker-list" data-testid="download-task-list">
          {statusLoadError ? (
            <div
              className="hg-modal-danger-box hg-inline-alert-row"
              role="alert"
              style={{ marginTop: 0 }}
              data-testid="download-status-load-error"
            >
              <div className="hg-inline-alert-main">
                <HyperGlassIcon name="alert-triangle" size={16} className="hg-inline-alert-icon" />
                <span className="hg-inline-alert-text">{statusLoadError}</span>
              </div>
              <button
                type="button"
                className="hg-btn hg-btn-sm hg-inline-alert-action"
                disabled={loadingStatus || mutationBusy}
                onClick={() => void fetchLiveStatus()}
                data-testid="download-status-retry-btn"
              >
                {loadingStatus ? '加载中…' : '重新加载'}
              </button>
            </div>
          ) : null}
          {!statusLoadError || visibleTasks.length > 0 ? (
            <WorkbenchListState
              isLoading={loadingTaskList}
              isLoaded={liveLoaded}
              isEmpty={visibleTasks.length === 0}
              loadingText="正在读取下载引擎任务列表…"
              errorText="尚未获取到下载引擎任务列表，请刷新重试。"
              emptyText="当前筛选条件下暂无下载任务。"
              testId="download-live-empty-state"
            >
              {visibleTasks.map((task) => {
            const model = resolveDownloadTaskCardModel(task, providerId);
            return (
              <div
                key={task.id}
                className="hg-dm-drive-card hg-dl-task-card"
                data-testid={`download-task-card-${task.id}`}
              >
                <div className="hg-dl-task-top">
                  <div className="hg-dl-task-main">
                    <div className="hg-dl-task-header">
                      <span
                        className={`hg-dl-status-badge is-${model.statusTone}`}
                        data-testid={`download-task-badge-${task.id}`}
                      >
                        {model.statusLabel}
                      </span>
                      <span
                        className="hg-dl-task-title"
                        title={task.name}
                        data-testid={`download-task-title-${task.id}`}
                      >
                        {task.name}
                      </span>
                    </div>

                    <div className="hg-dl-task-metrics hg-tabular-nums">
                      <span>
                        ↓ {task.downloadSpeedText} · ↑ {task.uploadSpeedText}
                      </span>
                      <span>·</span>
                      <span data-testid={`download-task-size-${task.id}`}>
                        {model.sizeProgressText}
                      </span>
                      {model.errorReason ? (
                        <>
                          <span>·</span>
                          <span
                            className="hg-dl-error-reason"
                            data-testid={`download-task-error-${task.id}`}
                          >
                            {model.errorReason}
                          </span>
                        </>
                      ) : null}
                      {model.activityText ? (
                        <>
                          <span>·</span>
                          <span>{model.activityText}</span>
                        </>
                      ) : null}
                    </div>

                    <div className="hg-dl-task-path-row hg-tabular-nums">
                      <span
                        className="hg-dl-path-text"
                        title={model.sourceUri ?? undefined}
                        data-testid={`download-task-uri-${task.id}`}
                      >
                        下载地址：{model.sourceUri ?? '未记录'}
                      </span>
                    </div>

                    <div className="hg-dl-task-path-row hg-tabular-nums">
                      <span
                        className="hg-dl-path-text"
                        title={task.savePath}
                        data-testid={`download-task-savepath-${task.id}`}
                      >
                        落盘路径：{task.savePath}
                      </span>
                    </div>
                  </div>

                  <div className="hg-dl-task-side">
                    <div className="hg-dl-task-actions">
                      <button
                        type="button"
                        className="hg-btn hg-btn-sm"
                        disabled={!model.canCopyLink}
                        onClick={() => void handleCopyTaskLink(task, model.sourceUri)}
                        title={model.canCopyLink ? '复制完整下载链接' : '该任务未记录原始下载链接'}
                        data-testid={`download-copy-link-${task.id}`}
                      >
                        复制下载链接
                      </button>
                      {model.primaryToggleLabel ? (
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          disabled={mutationBusy}
                          onClick={() => void handleTogglePauseResume(task.id)}
                          data-testid={`download-toggle-pause-${task.id}`}
                        >
                          {model.primaryToggleLabel}
                        </button>
                      ) : null}
                      <button
                        id={`download-delete-task-btn-${task.id}`}
                        type="button"
                        className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                        disabled={mutationBusy}
                        onClick={() => handleOpenDeleteModal(task)}
                        data-testid={`download-delete-task-${task.id}`}
                      >
                        删除
                      </button>
                    </div>

                    <span
                      className={`hg-dm-status-pill hg-dl-percent-pill hg-tabular-nums ${
                        model.percentTone === 'success'
                          ? 'hg-pill-ok'
                          : model.percentTone === 'warning'
                            ? 'hg-pill-warn'
                            : model.percentTone === 'danger'
                              ? 'hg-pill-danger'
                              : 'hg-pill-system'
                      }`}
                      data-testid={`download-task-status-${task.id}`}
                    >
                      {model.percentText}
                    </span>
                  </div>
                </div>

                <ProgressBar
                  trackOnly
                  ariaLabel={`${task.name} 下载进度`}
                  fillTestId={`download-progress-fill-${task.id}`}
                  model={{
                    kind: 'task',
                    fillPercent: model.widthPercent,
                    tone:
                      model.percentTone === 'success'
                        ? 'ok'
                        : model.percentTone === 'warning'
                          ? 'warn'
                          : model.percentTone === 'danger'
                            ? 'danger'
                            : 'primary',
                    valueLabel: model.percentText,
                    statusLabel: null,
                    captionLabel: null,
                  }}
                />
              </div>
            );
          })}
            </WorkbenchListState>
          ) : null}
        </div>
      </section>

      {/* New Download Task Modal + Nested FolderBrowserModal */}
      <HyperGlassModal
        isOpen={newTaskModalOpen}
        modalId={`download-new-task-modal-${providerId}`}
        title={`新建${isQb ? ' qBittorrent 磁力/种子' : ' Motrix 多协议'}下载任务`}
        coveredByNestedModal={folderModalOpen}
        closeDisabled={mutationBusy}
        triggerElementId="download-open-new-task-btn"
        backdropTestId="download-new-task-modal"
        closeAriaLabel="关闭新建下载弹窗"
        closeTestId="download-new-task-close-btn"
        onClose={handleCloseNewTaskModal}
        footer={({ onRequestClose }) => (
          <>
            <button type="button" className="hg-btn" disabled={mutationBusy} onClick={onRequestClose}>
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              disabled={mutationBusy}
              onClick={() => void handleAddDownloadTask()}
              data-testid="download-submit-task-btn"
            >
              {mutationBusy ? '正在添加…' : '立即添加任务'}
            </button>
          </>
        )}
      >
        <div className="hg-workbench-stack" style={{ gap: 14 }}>
          <div>
            <label className="hg-field-label" htmlFor="download-url-input">
              {isQb
                ? '下载链接（magnet:? 磁力链接或 HTTP / HTTPS 种子文件地址）'
                : '下载链接（magnet:? 磁力链接或 HTTP / HTTPS 文件直链）'}
            </label>
            <input
              id="download-url-input"
              type="text"
              className="hg-input hg-tabular-nums"
              placeholder={
                isQb
                  ? '例如 https://example.org/image.torrent，种子地址可无 .torrent 后缀'
                  : '输入 HTTP / HTTPS 下载链接或 magnet:? 磁力链接'
              }
              value={magnetOrUrl}
              onChange={(e) => {
                setMagnetOrUrl(e.target.value);
                setNewTaskError(null);
              }}
              data-testid="download-url-input"
            />
          </div>

          <div>
            <label className="hg-field-label" htmlFor="download-save-path-input">
              NAS 落盘保存目录
            </label>
            <div className="hg-folder-new-row">
              <input
                id="download-save-path-input"
                type="text"
                readOnly
                className="hg-input hg-tabular-nums"
                value={savePath}
                data-testid="download-save-path-input"
              />
              <button
                id="download-choose-folder-btn"
                type="button"
                className="hg-btn"
                disabled={mutationBusy}
                onClick={() => setFolderModalOpen(true)}
                data-testid="download-choose-folder-btn"
              >
                选择目录…
              </button>
            </div>
          </div>
          {newTaskError ? (
            <div role="alert" className="hg-modal-danger-box">{newTaskError}</div>
          ) : null}
        </div>
      </HyperGlassModal>

      {folderModalOpen ? (
        <FolderBrowserModal
          modalId="download-save-folder-modal"
          title="选择下载任务保存目录"
          storageLabel="小米 NAS 本地存储池"
          directories={nasDirectories}
          initialPath={savePath}
          triggerElementId="download-choose-folder-btn"
          loadingDirectories={loadingDirectories}
          loadError={dirLoadError}
          onBrowseDirectory={handleBrowseNasDirectory}
          onCreateSubfolder={handleCreateNasSubfolder}
          onCancel={() => {
            invalidateDirBrowse();
            setFolderModalOpen(false);
          }}
          onConfirm={(selected) => {
            invalidateDirBrowse();
            setSavePath(selected);
            setNewTaskError(null);
            setFolderModalOpen(false);
          }}
        />
      ) : null}

      {/* UAC Double-Confirmation Modal for Opt-In docker0 Bridge NAT */}
      <HyperGlassModal
        isOpen={natModalAction !== null}
        modalId={`download-nat-uac-modal-${providerId}`}
        title={
          natModalAction === 'enable'
            ? '系统网络变更授权 · 开启 docker0 出网 NAT'
            : '系统网络变更授权 · 撤销 docker0 出网 NAT'
        }
        closeDisabled={mutationBusy}
        triggerElementId="download-nat-open-modal-btn"
        backdropTestId="download-nat-uac-modal"
        closeAriaLabel="关闭网络变更授权弹窗"
        onClose={handleCloseNatModal}
        footer={({ onRequestClose }) => (
          <>
            <button type="button" className="hg-btn" disabled={mutationBusy} onClick={onRequestClose}>
              取消
            </button>
            <button
              type="button"
              className={
                natModalAction === 'enable' ? 'hg-btn hg-btn-primary' : 'hg-btn hg-btn-danger'
              }
              disabled={!natAckChecked || mutationBusy}
              onClick={() => void handleConfirmBridgeNatMutation()}
              data-testid="download-nat-uac-confirm-btn"
            >
              {mutationBusy ? '处理中…' : (natModalAction === 'enable' ? '确认授权并开启 NAT' : '确认撤销 NAT 规则')}
            </button>
          </>
        )}
      >
        <div className="hg-modal-info-box" style={{ marginTop: 0 }}>
          {natModalAction === 'enable'
            ? `本操作将仅在宿主机 iptables nat 表追加单条规则：POSTROUTING -s ${engineSnapshot?.bridgeNat.docker0Cidr || '172.17.0.0/16'} ! -o docker0 -j MASQUERADE，并写入 /data/plugin/xiaomi-docker-bridge-nat.json（enabled=true）供重启后恢复重放。绝不修改 FORWARD 链。`
            : `本操作将从宿主机 iptables nat 表移除 POSTROUTING -s ${engineSnapshot?.bridgeNat.docker0Cidr || '172.17.0.0/16'} ! -o docker0 -j MASQUERADE 规则，并将 /data/plugin/xiaomi-docker-bridge-nat.json 置为 enabled=false，停止开机自动重放。绝不修改 FORWARD 链。`}
        </div>
        <div style={{ marginTop: 12 }}>
          <HyperGlassCheckbox
            id="download-nat-uac-ack"
            checked={natAckChecked}
            disabled={mutationBusy}
            onChange={(checked) => {
              setNatAckChecked(checked);
              setNatModalError(null);
            }}
            testId="download-nat-uac-checkbox"
            label="我已确认上述单条 POSTROUTING MASQUERADE 变更范围，并主动授权执行本次操作"
          />
        </div>
        {natModalError ? (
          <div role="alert" className="hg-modal-danger-box" style={{ marginTop: 12 }}>
            {natModalError}
          </div>
        ) : null}
      </HyperGlassModal>

      <HyperGlassModal
        isOpen={deleteModalTask !== null}
        modalId={`download-delete-task-modal-${providerId}`}
        title={deleteModalModel?.title ?? '删除下载任务'}
        subtitle={deleteModalTask?.name}
        triggerElementId={
          deleteModalTask ? `download-delete-task-btn-${deleteModalTask.id}` : undefined
        }
        closeDisabled={mutationBusy}
        closeAriaLabel="关闭删除任务确认弹窗"
        dialogTestId="download-delete-task-modal"
        onClose={handleCloseDeleteModal}
        footer={({ onRequestClose }) => (
          <>
            <button
              type="button"
              className="hg-btn"
              disabled={mutationBusy}
              onClick={onRequestClose}
            >
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-danger"
              disabled={mutationBusy}
              onClick={() => void handleConfirmDeleteTask()}
              data-testid="download-delete-confirm-btn"
            >
              {mutationBusy ? '删除中…' : (deleteModalModel?.confirmLabel ?? '确认删除')}
            </button>
          </>
        )}
      >
        <div className="hg-modal-info-box" style={{ marginTop: 0 }}>
          {deleteModalModel?.description}
        </div>
        <div style={{ marginTop: 12 }}>
          <HyperGlassCheckbox
            id={`download-delete-with-files-${providerId}`}
            checked={deleteWithFilesChecked}
            disabled={mutationBusy}
            onChange={setDeleteWithFilesChecked}
            testId="download-delete-with-files-checkbox"
            label={deleteModalModel?.checkboxLabel ?? '同时删除未完成的临时文件'}
          />
          {deleteModalModel?.checkboxHint ? (
            <div className="hg-field-hint" style={{ paddingLeft: 28 }}>
              {deleteModalModel.checkboxHint}
            </div>
          ) : null}
        </div>
        {deleteTaskError ? (
          <div role="alert" className="hg-modal-danger-box" style={{ marginTop: 12 }}>
            {deleteTaskError}
          </div>
        ) : null}
      </HyperGlassModal>

      <ConfirmActionModal {...confirmAction.modalProps} />
    </div>
  );
};
