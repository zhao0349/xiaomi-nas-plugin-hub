import React, { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { ConfirmActionModal, useConfirmAction } from '../components/ConfirmActionModal';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import { useNotificationCenter } from '../components/NotificationCenterProvider';
import {
  WorkbenchErrorState,
  type WorkbenchLoadStatus,
} from '../components/WorkbenchErrorState';
import { EMPTY_NAS_DIRECTORIES } from '../lib/folderBrowserState';
import {
  OPERATION_POLL_INTERVAL_MS,
  findConflictingOperation,
  isOperationActive,
  mergeOperationSnapshot,
  normalizeOperationList,
  type OperationSnapshot,
} from '../lib/operationState';
import { useFormValidation } from '../lib/useFormValidation';
import { useVisibilityPolling } from '../lib/visibilityPolling';
import {
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
} from '../lib/workbenchClient';
import {
  type DownloadTaskSortBy,
  type DownloadTaskSortDirection,
  type DownloadTorrentSubmissionItem,
  type UnconfirmedDownloadSubmitItem,
  filterAndSortDownloadTasks,
} from './download/batchModel';
import { DownloadEngineSection } from './download/DownloadEngineSection';
import { DownloadNewTaskModal } from './download/DownloadNewTaskModal';
import { DownloadSpeedScheduleModal } from './download/DownloadSpeedScheduleModal';
import { DownloadTaskListSection } from './download/DownloadTaskListSection';
import {
  DOWNLOAD_TASK_POLL_INTERVAL_MS,
  type DownloadManagedEngineSnapshot,
  type DownloadOrphanTaskItem,
  type DownloadTaskFilter,
  type DownloadTaskItem,
  formatDownloadLoadError,
  hasActiveDownloadTasks,
  normalizeDownloadEngineStatusPayload,
  normalizeDownloadOrphanTasks,
  resolveDownloadDeleteModalModel,
  resolveDownloadSummaryError,
  resolveDownloadTaskCardModel,
} from './download/model';
import {
  type DownloadSpeedStatusSnapshot,
  createInitialDownloadSpeedStatus,
  mergeDownloadSpeedStatusSnapshot,
  scheduleWindowsToHourGrid,
} from './download/speedScheduleModel';
import {
  DEFAULT_ENGINE_IMAGES,
  type DownloadLiveStatusFetchHandlers,
  type DownloadLiveStatusFetchSummary,
  type DownloadWorkbenchProps,
  type LiveDownloadStatusPayload,
  runDownloadLiveStatusFetch,
} from './download/types';
import { useDownloadEngineActions } from './download/useDownloadEngineActions';
import { useDownloadTaskActions } from './download/useDownloadTaskActions';

export {
  type DownloadLiveStatusFetchHandlers,
  type DownloadLiveStatusFetchSummary,
  type DownloadWorkbenchProps,
  runDownloadLiveStatusFetch,
};

export const DownloadWorkbench: React.FC<DownloadWorkbenchProps> = ({
  providerId,
}) => {
  const isQb = providerId === 'qbittorrent';
  const confirmAction = useConfirmAction();
  const [filter, setFilter] = useState<DownloadTaskFilter>('all');
  const [searchQuery, setSearchQuery] = useState<string>('');
  const [sortBy, setSortBy] = useState<DownloadTaskSortBy>('default');
  const [sortDirection, setSortDirection] = useState<DownloadTaskSortDirection>('asc');
  const [tasks, setTasks] = useState<DownloadTaskItem[]>([]);
  const [orphanTasks, setOrphanTasks] = useState<DownloadOrphanTaskItem[]>([]);
  const [speedStatus, setSpeedStatus] = useState<DownloadSpeedStatusSnapshot>(() =>
    createInitialDownloadSpeedStatus(isQb ? 80 : 120, isQb ? 20 : 30),
  );
  const { downloadLimitMib, uploadLimitMib, speedSchedule } = speedStatus;

  const [scheduleModalOpen, setScheduleModalOpen] = useState<boolean>(false);
  const [scheduleDraftEnabled, setScheduleDraftEnabled] = useState<boolean>(false);
  const [scheduleDraftAltDl, setScheduleDraftAltDl] = useState<number>(isQb ? 40 : 60);
  const [scheduleDraftAltUl, setScheduleDraftAltUl] = useState<number>(isQb ? 10 : 15);
  const [scheduleDraftGrid, setScheduleDraftGrid] = useState<boolean[][]>(() =>
    scheduleWindowsToHourGrid([]),
  );
  const [scheduleModalError, setScheduleModalError] = useState<string | null>(null);

  const [newTaskModalOpen, setNewTaskModalOpen] = useState<boolean>(false);
  const newTaskFormRef = useRef<HTMLDivElement | null>(null);
  const newTaskErrorId = useId();
  const newTaskValidation = useFormValidation<'url' | 'savePath'>();
  const { reset: resetNewTaskValidation } = newTaskValidation;
  const [unconfirmedSubmitItems, setUnconfirmedSubmitItems] = useState<UnconfirmedDownloadSubmitItem[]>([]);
  const [folderModalOpen, setFolderModalOpen] = useState<boolean>(false);
  const [magnetOrUrl, setMagnetOrUrl] = useState<string>('');
  const [selectedTorrents, setSelectedTorrents] = useState<DownloadTorrentSubmissionItem<File>[]>([]);
  const torrentSeqRef = useRef<number>(0);
  const torrentFileInputRef = useRef<HTMLInputElement | null>(null);
  const containerRef = useRef<HTMLDivElement | null>(null);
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
  const [loadStatus, setLoadStatus] = useState<WorkbenchLoadStatus>('loading');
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
    setLoadStatus('loading');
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
  const [engineImageInput, setEngineImageInput] = useState<string>(
    () => DEFAULT_ENGINE_IMAGES[providerId],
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

  const fetchLiveStatus = useCallback(async (
    onTasksLoaded?: (loadedTasks: DownloadTaskItem[]) => void,
  ): Promise<boolean> => {
    const providerLabel = isQb ? 'qBittorrent' : 'Motrix';
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      statusRequestRef.current?.abort();
      statusRequestRef.current = null;
      taskPollRef.current?.abort();
      taskPollRef.current = null;
      setLoadingStatus(false);
      setLoadingTaskList(false);
      setStatusLoadError(
        formatDownloadLoadError(
          `读取 ${providerLabel} 任务列表失败`,
          '缺少下载后端会话上下文',
          '请检查后端服务后重试。',
        ),
      );
      setEngineLoadError(
        formatDownloadLoadError(
          '无法探测本地容器与网络环境',
          '缺少下载后端会话上下文',
          '请检查插件服务后重试。',
        ),
      );
      setLoadStatus('error');
      return false;
    }
    statusRequestRef.current?.abort();
    taskPollRef.current?.abort();
    const request = new AbortController();
    statusRequestRef.current = request;
    const taskChange = taskChangeRef.current;
    setLoadingStatus(true);
    setLoadingTaskList(true);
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
        const loadedTasks = Array.isArray(payload.tasks) ? payload.tasks : [];
        if (taskChange === taskChangeRef.current) {
          setTasks(loadedTasks);
          setOrphanTasks(normalizeDownloadOrphanTasks(payload.orphanTasks));
          setSpeedStatus((prev) => mergeDownloadSpeedStatusSnapshot(prev, payload));
        }
        onTasksLoaded?.(loadedTasks);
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
            return true;
          }
          setEngineLoadError(
            formatDownloadLoadError(
              '无法探测本地容器与网络环境',
              '受管引擎状态数据格式异常',
              '请检查插件服务后重试。',
            ),
          );
          return false;
        }
        setEngineLoadError(
          formatDownloadLoadError(
            '无法探测本地容器与网络环境',
            engRes.error,
            '请检查插件服务后重试。',
          ),
        );
        return false;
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
      onSummary: ({ statusOk, engineOk }) => {
        setLoadStatus(statusOk && engineOk ? 'ready' : 'error');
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
    setSearchQuery('');
    setSortBy('default');
    setSortDirection('asc');
    setTasks([]);
    setOrphanTasks([]);
    setSpeedStatus(createInitialDownloadSpeedStatus(isQb ? 80 : 120, isQb ? 20 : 30));
    setScheduleModalOpen(false);
    setScheduleModalError(null);
    setNewTaskModalOpen(false);
    resetNewTaskValidation();
    setUnconfirmedSubmitItems([]);
    setFolderModalOpen(false);
    setMagnetOrUrl('');
    setSelectedTorrents([]);
    setSavePath('');
    setNotice(null);
    setLiveLoaded(false);
    setLoadStatus('loading');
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
    setEngineImageInput(DEFAULT_ENGINE_IMAGES[providerId]);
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
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing DownloadWorkbench reset effect deps; defer semantic review to dedicated follow-up.
  }, [fetchLiveStatus, isQb, resetNewTaskValidation]);

  const invalidateDirBrowse = () => {
    dirBrowseSeqRef.current += 1;
    dirBrowseControllerRef.current?.abort();
    dirBrowseControllerRef.current = null;
    if (mountedRef.current) {
      setLoadingDirectories(false);
    }
  };

  const handleCloseNewTaskModal = () => {
    if (folderModalOpen || mutationBusy) return;
    newTaskValidation.reset();
    setNewTaskModalOpen(false);
  };

  const handleCloseNatModal = () => {
    if (mutationBusy) return;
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
    if (!hasActiveOperations || typeof window === 'undefined') return;
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) return;
    let cancelled = false;
    let timerId: number | null = null;
    const controller = new AbortController();

    const pollOnce = async () => {
      if (cancelled || controller.signal.aborted) return;
      const res = await workbenchApiGet<{ ok?: boolean; operations?: unknown[] }>(
        ctx,
        '/api/engine/operations',
        { timeoutMs: 8000, signal: controller.signal },
      );
      if (cancelled || controller.signal.aborted) return;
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
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing DownloadWorkbench operation polling effect deps; defer semantic review to dedicated follow-up.
  }, [fetchLiveStatus, hasActiveOperations, isQb, providerId, refreshNotifications, scheduleNotificationRefresh]);

  const hasActiveTasks = hasActiveDownloadTasks(tasks);
  const shouldPollStatus = hasActiveTasks || speedSchedule.enabled;
  const ctx = typeof window === 'undefined' ? null : resolveWorkbenchRuntimeContext(providerId);

  const pollDownloadTasks = useCallback(
    async (signal: AbortSignal) => {
      const runtimeCtx = resolveWorkbenchRuntimeContext(providerId);
      if (!runtimeCtx) return;
      const res = await workbenchApiGet<LiveDownloadStatusPayload>(
        runtimeCtx,
        '/api/status?filter=all',
        { timeoutMs: 8000, signal },
      );
      if (signal.aborted) return;
      if (res.ok && res.data && res.data.ok === true) {
        const payload = res.data;
        const nextTasks = Array.isArray(payload.tasks) ? payload.tasks : [];
        setTasks(nextTasks);
        setOrphanTasks(normalizeDownloadOrphanTasks(payload.orphanTasks));
        setSpeedStatus((prev) => mergeDownloadSpeedStatusSnapshot(prev, payload));
        setPoolReady(Boolean(payload.poolReady));
        setLiveLoaded(true);
        setStatusLoadError(null);
        const scheduleEnabled =
          payload.speedSchedule && typeof payload.speedSchedule === 'object'
            ? Boolean((payload.speedSchedule as { enabled?: unknown }).enabled)
            : speedSchedule.enabled;
        return hasActiveDownloadTasks(nextTasks) || scheduleEnabled;
      }
      return true;
    },
    [providerId, speedSchedule.enabled],
  );

  useVisibilityPolling({
    enabled: shouldPollStatus && !mutationBusy && !loadingStatus && Boolean(ctx),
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

  const visibleTasks = useMemo(
    () =>
      filterAndSortDownloadTasks(tasks, {
        filter,
        searchQuery,
        sortBy,
        sortDirection,
      }),
    [tasks, filter, searchQuery, sortBy, sortDirection],
  );

  const pausableVisibleIds = useMemo(
    () =>
      visibleTasks
        .filter((task) => resolveDownloadTaskCardModel(task, providerId).primaryToggleAction === 'pause')
        .map((task) => task.id),
    [visibleTasks, providerId],
  );

  const resumableVisibleIds = useMemo(
    () =>
      visibleTasks
        .filter((task) => resolveDownloadTaskCardModel(task, providerId).primaryToggleAction === 'resume')
        .map((task) => task.id),
    [visibleTasks, providerId],
  );

  const engineActions = useDownloadEngineActions({
    providerId,
    isQb,
    mutationBusy,
    engineImageInput,
    engineMirrorPrefix,
    natModalAction,
    natAckChecked,
    containerRef,
    mountedRef,
    engineSnapshotRef,
    beginMutation,
    setMutationBusy,
    setNotice,
    setEngineSnapshot,
    setEngineLoadError,
    setEngineConfigExpanded,
    setNatModalAction,
    setNatAckChecked,
    setNatModalError,
    recordIncomingOperation,
    scheduleNotificationRefresh,
    fetchLiveStatus,
  });

  const taskActions = useDownloadTaskActions({
    providerId,
    tasks,
    pausableVisibleIds,
    resumableVisibleIds,
    liveLoaded,
    loadingStatus,
    mutationBusy,
    downloadLimitMib,
    uploadLimitMib,
    scheduleDraftEnabled,
    scheduleDraftAltDl,
    scheduleDraftAltUl,
    scheduleDraftGrid,
    deleteModalTask,
    deleteWithFilesChecked,
    magnetOrUrl,
    selectedTorrents,
    unconfirmedSubmitItems,
    savePath,
    nasDirectories,
    newTaskFormRef,
    newTaskValidation,
    torrentSeqRef,
    torrentFileInputRef,
    dirBrowseControllerRef,
    dirBrowseSeqRef,
    mountedRef,
    beginMutation,
    setMutationBusy,
    setNotice,
    setTasks,
    setOrphanTasks,
    setSpeedStatus,
    setScheduleModalOpen,
    setScheduleModalError,
    setNewTaskModalOpen,
    setMagnetOrUrl,
    setSelectedTorrents,
    setUnconfirmedSubmitItems,
    setDeleteModalTask,
    setDeleteTaskError,
    setNasDirectories,
    setLoadingDirectories,
    setDirLoadError,
    fetchLiveStatus,
  });

  const handleOpenScheduleModal = () => {
    setScheduleDraftEnabled(speedSchedule.enabled);
    setScheduleDraftAltDl(speedSchedule.altDownloadLimitMib);
    setScheduleDraftAltUl(speedSchedule.altUploadLimitMib);
    setScheduleDraftGrid(scheduleWindowsToHourGrid(speedSchedule.windows));
    setScheduleModalError(null);
    setScheduleModalOpen(true);
  };

  const handleToggleScheduleCell = (dayIdx: number, hourIdx: number) => {
    setScheduleDraftGrid((prev) =>
      prev.map((row, d) => (d === dayIdx ? row.map((cell, h) => (h === hourIdx ? !cell : cell)) : row)),
    );
  };

  const handleApplySchedulePreset = (preset: 'weekday_night' | 'daily_night' | 'all_day' | 'clear') => {
    const next = Array.from({ length: 7 }, (_, d) =>
      Array.from({ length: 24 }, (_, h) => {
        if (preset === 'clear') return false;
        if (preset === 'all_day') return true;
        if (preset === 'daily_night') return h < 8;
        return d < 5 && h < 8;
      }),
    );
    setScheduleDraftGrid(next);
  };

  const handleOpenDeleteModal = (task: DownloadTaskItem) => {
    const model = resolveDownloadDeleteModalModel(task);
    setDeleteModalTask(task);
    setDeleteWithFilesChecked(model.defaultDeleteWithFiles);
    setDeleteTaskError(null);
  };

  const handleCloseDeleteModal = () => {
    if (mutationBusy) return;
    setDeleteModalTask(null);
    setDeleteTaskError(null);
  };

  const handleRequestUninstallEngine = () => {
    const engineLabel = isQb ? 'qBittorrent' : 'Motrix';
    confirmAction.requestConfirm({
      modalId: `download-confirm-uninstall-engine-modal-${providerId}`,
      title: `卸载受管 ${engineLabel} 容器`,
      subtitle:
        engineSnapshot?.managedEngine.containerName ||
        `受管 ${engineLabel} 下载引擎`,
      warning:
        '卸载后将立即停止并移除受管下载引擎容器，正在进行的下载任务会中断；已经下载到小米 NAS 存储池的文件与引擎配置目录会完整保留，不会被删除。',
      confirmLabel: '确认卸载容器',
      busyLabel: '正在卸载容器…',
      triggerElementId: `download-engine-uninstall-btn-${providerId}`,
      onConfirm: () => engineActions.handleUninstallManagedEngine(),
    });
  };

  const handleRequestClearOrphans = () => {
    confirmAction.requestConfirm({
      modalId: `download-confirm-clear-orphans-modal-${providerId}`,
      title: '清除残留下载任务',
      subtitle: `共 ${orphanTasks.length} 个未登记残留任务`,
      warning:
        '清除后将从下载引擎移除这些未登记的残留任务，并删除对应的未完成临时文件；已登记的正常下载任务及已完成的文件不受影响。',
      confirmLabel: '确认清除残留任务',
      busyLabel: '正在清除…',
      triggerElementId: `download-clear-orphans-btn-${providerId}`,
      onConfirm: () => taskActions.handleClearOrphanTasks(),
    });
  };

  const summaryError = resolveDownloadSummaryError(statusLoadError, engineLoadError);

  return (
    <div
      ref={containerRef}
      className="hg-workbench-stack"
      data-testid={`download-workbench-${providerId}`}
      data-load-status={loadStatus}
    >
      {summaryError ? (
        <WorkbenchErrorState
          variant="inline"
          message={summaryError}
          onRetry={() => void fetchLiveStatus()}
          retrying={loadingStatus}
          testId={`download-error-banner-${providerId}`}
          retryTestId={`download-error-retry-${providerId}`}
        />
      ) : null}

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
                newTaskValidation.reset();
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

        <DownloadEngineSection
          providerId={providerId}
          isQb={isQb}
          engineSnapshot={engineSnapshot}
          engineLoadError={engineLoadError}
          loadingStatus={loadingStatus}
          mutationBusy={mutationBusy}
          activeEngineOp={activeEngineOp}
          enginePanelExpanded={enginePanelExpanded}
          setEnginePanelExpanded={setEnginePanelExpanded}
          engineConfigExpanded={engineConfigExpanded}
          setEngineConfigExpanded={setEngineConfigExpanded}
          engineImageInput={engineImageInput}
          setEngineImageInput={setEngineImageInput}
          engineMirrorPrefix={engineMirrorPrefix}
          setEngineMirrorPrefix={setEngineMirrorPrefix}
          natModalAction={natModalAction}
          setNatModalAction={setNatModalAction}
          natAckChecked={natAckChecked}
          setNatAckChecked={setNatAckChecked}
          natModalError={natModalError}
          setNatModalError={setNatModalError}
          onDeploy={() => void engineActions.handleDeployManagedEngine()}
          onEngineAction={(action) => void engineActions.handleManagedEngineAction(action)}
          onRequestUninstall={handleRequestUninstallEngine}
          onRetryStatus={() => void fetchLiveStatus()}
          onCloseNatModal={handleCloseNatModal}
          onConfirmBridgeNat={() => void engineActions.handleConfirmBridgeNatMutation()}
        />

        <DownloadTaskListSection
          providerId={providerId}
          filter={filter}
          setFilter={setFilter}
          searchQuery={searchQuery}
          setSearchQuery={setSearchQuery}
          sortBy={sortBy}
          setSortBy={setSortBy}
          sortDirection={sortDirection}
          setSortDirection={setSortDirection}
          visibleTasks={visibleTasks}
          pausableCount={pausableVisibleIds.length}
          resumableCount={resumableVisibleIds.length}
          orphanTasks={orphanTasks}
          speedStatus={speedStatus}
          liveLoaded={liveLoaded}
          loadingStatus={loadingStatus}
          loadingTaskList={loadingTaskList}
          statusLoadError={statusLoadError}
          mutationBusy={mutationBusy}
          deleteModalTask={deleteModalTask}
          deleteWithFilesChecked={deleteWithFilesChecked}
          setDeleteWithFilesChecked={setDeleteWithFilesChecked}
          deleteTaskError={deleteTaskError}
          onStepDownloadLimit={(delta) => void taskActions.handleStepDownloadLimit(delta)}
          onStepUploadLimit={(delta) => void taskActions.handleStepUploadLimit(delta)}
          onBulkTaskAction={(action) => void taskActions.handleBulkTaskAction(action)}
          onOpenScheduleModal={handleOpenScheduleModal}
          onRequestClearOrphans={handleRequestClearOrphans}
          onRetryStatus={() => void fetchLiveStatus()}
          onCopyTaskLink={(task, uri) => void taskActions.handleCopyTaskLink(task, uri)}
          onTogglePauseResume={(taskId) => void taskActions.handleTogglePauseResume(taskId)}
          onOpenDeleteModal={handleOpenDeleteModal}
          onCloseDeleteModal={handleCloseDeleteModal}
          onConfirmDeleteTask={() => void taskActions.handleConfirmDeleteTask()}
        />
      </section>

      <DownloadNewTaskModal
        providerId={providerId}
        isQb={isQb}
        isOpen={newTaskModalOpen}
        folderModalOpen={folderModalOpen}
        setFolderModalOpen={setFolderModalOpen}
        mutationBusy={mutationBusy}
        loadingStatus={loadingStatus}
        newTaskFormRef={newTaskFormRef}
        newTaskErrorId={newTaskErrorId}
        newTaskValidation={newTaskValidation}
        magnetOrUrl={magnetOrUrl}
        setMagnetOrUrl={setMagnetOrUrl}
        selectedTorrents={selectedTorrents}
        setSelectedTorrents={setSelectedTorrents}
        torrentFileInputRef={torrentFileInputRef}
        savePath={savePath}
        setSavePath={setSavePath}
        unconfirmedSubmitItems={unconfirmedSubmitItems}
        setUnconfirmedSubmitItems={setUnconfirmedSubmitItems}
        nasDirectories={nasDirectories}
        loadingDirectories={loadingDirectories}
        dirLoadError={dirLoadError}
        onClose={handleCloseNewTaskModal}
        onSubmit={() => void taskActions.handleAddDownloadTask()}
        onSelectTorrentFiles={taskActions.handleSelectTorrentFiles}
        onRefreshUnconfirmed={() => void taskActions.handleRefreshUnconfirmedItems()}
        onBrowseDirectory={taskActions.handleBrowseNasDirectory}
        onCreateSubfolder={taskActions.handleCreateNasSubfolder}
        onInvalidateDirBrowse={invalidateDirBrowse}
      />

      <DownloadSpeedScheduleModal
        providerId={providerId}
        isOpen={scheduleModalOpen}
        mutationBusy={mutationBusy}
        scheduleDraftEnabled={scheduleDraftEnabled}
        setScheduleDraftEnabled={setScheduleDraftEnabled}
        scheduleDraftAltDl={scheduleDraftAltDl}
        setScheduleDraftAltDl={setScheduleDraftAltDl}
        scheduleDraftAltUl={scheduleDraftAltUl}
        setScheduleDraftAltUl={setScheduleDraftAltUl}
        scheduleDraftGrid={scheduleDraftGrid}
        scheduleModalError={scheduleModalError}
        onClose={() => {
          if (!mutationBusy) {
            setScheduleModalOpen(false);
            setScheduleModalError(null);
          }
        }}
        onSave={() => void taskActions.handleSaveSchedule()}
        onToggleCell={handleToggleScheduleCell}
        onApplyPreset={handleApplySchedulePreset}
      />

      <ConfirmActionModal {...confirmAction.modalProps} />
    </div>
  );
};
