import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  FolderBrowserModal,
  type FolderCreateSubfolderResponse,
} from '../components/FolderBrowserModal';
import { HyperGlassCheckbox } from '../components/HyperGlassCheckbox';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import { HyperGlassModal } from '../components/HyperGlassModal';
import { OperationProgressCard } from '../components/OperationProgressCard';
import { SegmentedControl } from '../components/SegmentedControl';
import {
  OPERATION_POLL_INTERVAL_MS,
  extractActiveOperationFromPayload,
  findConflictingOperation,
  isOperationActive,
  mergeOperationSnapshot,
  normalizeOperationList,
  selectVisibleOperations,
  type OperationSnapshot,
} from '../lib/operationState';
import {
  DEFAULT_NAS_DIRECTORIES,
  DOWNLOAD_FILTER_OPTIONS,
  DOWNLOAD_TASK_POLL_INTERVAL_MS,
  EMPTY_NAS_DIRECTORIES,
  type DownloadManagedEngineSnapshot,
  type DownloadTaskFilter,
  type DownloadTaskItem,
  filterDownloadTasks,
  formatWorkbenchMutationFeedback,
  hasActiveDownloadTasks,
  inferDownloadTaskName,
  normalizeDownloadEngineStatusPayload,
  resolveDownloadTaskCardModel,
  stepSpeedLimitValue,
  type WorkbenchExecutionMode,
} from '../lib/m5cWorkbenches';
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
  directories?: string[];
  operations?: unknown[];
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
  task?: DownloadTaskItem;
  speedLimits?: {
    downloadLimitMib?: number;
    uploadLimitMib?: number;
  };
  error?: string;
}

export interface DownloadWorkbenchProps {
  providerId: 'qbittorrent' | 'motrix';
  executionMode?: WorkbenchExecutionMode;
}

const SEED_QBITTORRENT_TASKS: DownloadTaskItem[] = [
  {
    id: 'qb-task-1',
    name: 'Ubuntu-24.04.2-live-server-arm64.iso',
    sourceUri:
      'magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&dn=Ubuntu-24.04.2-live-server-arm64.iso&tr=https%3A%2F%2Ftorrent.ubuntu.com%2Fannounce',
    sizeText: '2.64 GiB',
    downloadedBytes: 2610131927,
    totalBytes: 2834678415,
    downloadedSizeText: '2.43 GiB',
    downloadSpeedText: '38.4 MiB/s',
    uploadSpeedText: '4.2 MiB/s',
    etaText: '剩余 12 秒',
    percent: 92,
    serverConfirmedCompleted: false,
    status: 'transferring',
    category: 'downloading',
    savePath: '/nas/pool0/u10001/data/MediaLibrary',
    peersText: '种子 64 · 用户 18',
  },
  {
    id: 'qb-task-2',
    name: 'Xiaomi-NAS-4K-HDR-Demo-Reel-2026.mkv',
    sourceUri:
      'magnet:?xt=urn:btih:4c1d9e02aa7182f53a440d2109b8d47c9987a01b&dn=Xiaomi-NAS-4K-HDR-Demo-Reel-2026.mkv',
    sizeText: '18.50 GiB',
    downloadedSizeText: '18.50 GiB',
    downloadSpeedText: '0 B/s',
    uploadSpeedText: '1.8 MiB/s',
    etaText: '正在校验分片哈希',
    percent: 100,
    serverConfirmedCompleted: false,
    status: 'confirming',
    category: 'downloading',
    savePath: '/nas/pool0/u10001/data/FamilyVideo',
    peersText: '种子 42 · 用户 9',
  },
  {
    id: 'qb-task-3',
    name: 'OpenWrt-24.10-SDK-aarch64_cortex-a53.tar.zst',
    sourceUri:
      'magnet:?xt=urn:btih:91c22f10bb7e54308c9d7a2f1e08446c88a1c309&dn=OpenWrt-24.10-SDK-aarch64_cortex-a53.tar.zst',
    sizeText: '842 MiB',
    downloadedSizeText: '842 MiB',
    downloadSpeedText: '0 B/s',
    uploadSpeedText: '6.1 MiB/s',
    etaText: '分享率 2.40',
    percent: 100,
    serverConfirmedCompleted: true,
    status: 'completed',
    category: 'completed',
    engineStatus: 'uploading',
    savePath: '/nas/pool0/u10001/data/WorkArchive',
    peersText: '种子 19 · 用户 5',
  },
  {
    id: 'qb-task-4',
    name: 'Blender-4.4-Studio-Assets-Bundle.zip',
    sourceUri:
      'https://mirrors.xiaomi.example.com/assets/blender/Blender-4.4-Studio-Assets-Bundle.zip.torrent',
    sizeText: '6.10 GiB',
    downloadedSizeText: '2.81 GiB',
    downloadSpeedText: '0 B/s',
    uploadSpeedText: '0 B/s',
    etaText: '已手动暂停',
    percent: 46,
    serverConfirmedCompleted: false,
    status: 'paused',
    category: 'stopped',
    savePath: '/nas/pool0/u10001/data/Documents',
    peersText: '种子 0 · 用户 0',
  },
  {
    id: 'qb-task-5',
    name: 'ArchLinux-2026.11.01-aarch64-rootfs.tar.gz',
    sourceUri:
      'https://mirrors.xiaomi.example.com/archlinux/ArchLinux-2026.11.01-aarch64-rootfs.tar.gz.torrent',
    sizeText: '780 MiB',
    downloadedSizeText: '132 MiB',
    downloadSpeedText: '0 B/s',
    uploadSpeedText: '0 B/s',
    etaText: '文件缺失',
    errorMessage: '文件缺失',
    percent: 17,
    serverConfirmedCompleted: false,
    status: 'error',
    category: 'stopped',
    engineStatus: 'missingfiles',
    savePath: '/nas/pool0/u10001/data/Documents',
    peersText: '',
  },
];

const SEED_MOTRIX_TASKS: DownloadTaskItem[] = [
  {
    id: 'mx-task-1',
    name: 'Debian-13-Trixie-arm64-netinst.iso',
    sourceUri:
      'https://cdimage.debian.org/debian-cd/current/arm64/iso-cd/Debian-13-Trixie-arm64-netinst.iso',
    sizeText: '648 MiB',
    downloadedSizeText: '622 MiB',
    downloadSpeedText: '52.0 MiB/s',
    uploadSpeedText: '0 B/s',
    etaText: '剩余 4 秒 (16 线程 RPC)',
    percent: 96,
    serverConfirmedCompleted: false,
    status: 'transferring',
    category: 'downloading',
    savePath: '/nas/pool0/u10001/data/WorkArchive',
    peersText: 'HTTP/2 多连接并发 · 16 通道',
  },
  {
    id: 'mx-task-2',
    name: 'MiHome-Local-Firmware-Archive-2026Q1.tar.gz',
    sourceUri:
      'https://mirrors.xiaomi.example.com/firmware/MiHome-Local-Firmware-Archive-2026Q1.tar.gz',
    sizeText: '4.12 GiB',
    downloadedSizeText: '4.12 GiB',
    downloadSpeedText: '0 B/s',
    uploadSpeedText: '0 B/s',
    etaText: '正在合并 Aria2 分片文件',
    percent: 100,
    serverConfirmedCompleted: false,
    status: 'confirming',
    category: 'downloading',
    savePath: '/nas/pool0/u10001/data/Documents',
    peersText: 'Aria2 RPC · 校验阶段',
  },
  {
    id: 'mx-task-3',
    name: 'DaVinci-Resolve-Studio-Sample-LUTs.7z',
    sourceUri:
      'https://mirrors.xiaomi.example.com/media/DaVinci-Resolve-Studio-Sample-LUTs.7z',
    sizeText: '1.28 GiB',
    downloadedSizeText: '1.28 GiB',
    downloadSpeedText: '0 B/s',
    uploadSpeedText: '0 B/s',
    etaText: '已完成落盘校验',
    percent: 100,
    serverConfirmedCompleted: true,
    status: 'completed',
    category: 'completed',
    savePath: '/nas/pool0/u10001/data/MediaLibrary',
    peersText: 'SHA-256 一致',
  },
  {
    id: 'mx-task-4',
    name: 'Lossless-Classical-Symphony-Collection.flac.tar',
    sourceUri:
      'https://mirrors.xiaomi.example.com/audio/Lossless-Classical-Symphony-Collection.flac.tar',
    sizeText: '9.40 GiB',
    downloadedSizeText: '2.91 GiB',
    downloadSpeedText: '0 B/s',
    uploadSpeedText: '0 B/s',
    etaText: '队列已停止',
    percent: 31,
    serverConfirmedCompleted: false,
    status: 'paused',
    category: 'stopped',
    savePath: '/nas/pool0/u10001/data/MediaLibrary',
    peersText: '保留断点会话',
  },
  {
    id: 'mx-task-5',
    name: 'Fedora-42-Server-aarch64-dvd.iso',
    sourceUri: 'https://mirrors.xiaomi.example.com/fedora/Fedora-42-Server-aarch64-dvd.iso',
    sizeText: '2.40 GiB',
    downloadedSizeText: '590 MiB',
    downloadSpeedText: '0 B/s',
    uploadSpeedText: '0 B/s',
    etaText: '下载引擎异常',
    errorMessage: '下载引擎异常',
    percent: 24,
    serverConfirmedCompleted: false,
    status: 'error',
    category: 'stopped',
    engineStatus: 'error',
    savePath: '/nas/pool0/u10001/data/Documents',
    peersText: '',
  },
];

export const DownloadWorkbench: React.FC<DownloadWorkbenchProps> = ({
  providerId,
  executionMode = 'live',
}) => {
  const isQb = providerId === 'qbittorrent';
  const [filter, setFilter] = useState<DownloadTaskFilter>('all');
  const [tasks, setTasks] = useState<DownloadTaskItem[]>(() =>
    executionMode === 'demo' ? (isQb ? SEED_QBITTORRENT_TASKS : SEED_MOTRIX_TASKS) : [],
  );
  const [downloadLimitMib, setDownloadLimitMib] = useState<number>(isQb ? 80 : 120);
  const [uploadLimitMib, setUploadLimitMib] = useState<number>(isQb ? 20 : 30);
  const [newTaskModalOpen, setNewTaskModalOpen] = useState<boolean>(false);
  const [newTaskError, setNewTaskError] = useState<string | null>(null);
  const [folderModalOpen, setFolderModalOpen] = useState<boolean>(false);
  const [magnetOrUrl, setMagnetOrUrl] = useState<string>(() =>
    executionMode === 'demo'
      ? isQb
        ? 'magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&dn=Xiaomi-NAS-Linux-Image.iso'
        : 'https://mirrors.xiaomi.example.com/images/Xiaomi-NAS-SDK-2026.tar.zst'
      : '',
  );
  const [savePath, setSavePath] = useState<string>(() =>
    executionMode === 'demo' ? '/nas/pool0/u10001/data/MediaLibrary' : '',
  );
  const [notice, setNotice] = useState<string | null>(null);
  const [liveLoaded, setLiveLoaded] = useState<boolean>(false);
  const [poolReady, setPoolReady] = useState<boolean>(false);
  const [nasDirectories, setNasDirectories] = useState<readonly string[]>(() =>
    executionMode === 'demo' ? DEFAULT_NAS_DIRECTORIES : EMPTY_NAS_DIRECTORIES,
  );
  const [loadingStatus, setLoadingStatus] = useState<boolean>(false);
  const [loadingDirectories, setLoadingDirectories] = useState<boolean>(false);
  const [dirLoadError, setDirLoadError] = useState<string | null>(null);
  const [mutationBusy, setMutationBusy] = useState<boolean>(false);
  const statusRequestRef = useRef<AbortController | null>(null);
  const taskPollRef = useRef<AbortController | null>(null);
  const taskChangeRef = useRef(0);
  const beginMutation = () => {
    taskChangeRef.current++;
    taskPollRef.current?.abort();
    setMutationBusy(true);
  };
  const [engineSnapshot, setEngineSnapshot] = useState<DownloadManagedEngineSnapshot | null>(null);
  const [engineImageInput, setEngineImageInput] = useState<string>(() =>
    isQb
      ? 'lscr.io/linuxserver/qbittorrent:5.2.3_v2.0.14-ls474'
      : 'ghcr.io/agalwood/motrix-server:2.0.0-beta.40',
  );
  const [engineMirrorPrefix, setEngineMirrorPrefix] = useState<string>('');
  const [engineConfigExpanded, setEngineConfigExpanded] = useState<boolean>(false);
  const [natModalAction, setNatModalAction] = useState<'enable' | 'disable' | null>(null);
  const [natAckChecked, setNatAckChecked] = useState<boolean>(false);
  const [operations, setOperations] = useState<OperationSnapshot[]>([]);
  const [dismissedOpIds, setDismissedOpIds] = useState<string[]>([]);
  const sessionOpIdsRef = useRef<Set<string>>(new Set());
  const prevActiveOpsRef = useRef<Map<string, OperationSnapshot>>(new Map());

  const fetchLiveStatus = useCallback(async (): Promise<boolean> => {
    if (executionMode !== 'live') {
      return false;
    }
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      return false;
    }
    statusRequestRef.current?.abort();
    taskPollRef.current?.abort();
    const request = new AbortController();
    statusRequestRef.current = request;
    const taskChange = taskChangeRef.current;
    setLoadingStatus(true);
    try {
      const res = await workbenchApiGet<LiveDownloadStatusPayload>(ctx, '/api/status?filter=all', {
        signal: request.signal,
      });
      if (request.signal.aborted) return false;
      if (!res.ok || !res.data || res.data.ok !== true) {
        setNotice(res.error ?? `读取${isQb ? ' qBittorrent' : ' Motrix'} 状态失败。`);
        return false;
      }
      const payload = res.data;
      const dirs = Array.isArray(payload.directories)
        ? payload.directories.filter((d): d is string => typeof d === 'string' && d.trim().length > 0)
        : [];
      if (taskChange === taskChangeRef.current) {
        setTasks(Array.isArray(payload.tasks) ? payload.tasks : []);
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
      if (Array.isArray(payload.operations)) {
        const nextOps = normalizeOperationList(payload.operations);
        for (const op of nextOps) {
          if (isOperationActive(op)) {
            sessionOpIdsRef.current.add(op.operationId);
          }
        }
        setOperations(nextOps);
      }
      const engRes = await workbenchApiGet<Record<string, unknown>>(ctx, '/api/engine/status', {
        timeoutMs: 8000,
        signal: request.signal,
      });
      if (request.signal.aborted) return false;
      if (engRes.ok && engRes.data) {
        if (Array.isArray(engRes.data.operations)) {
          const engOps = normalizeOperationList(engRes.data.operations);
          for (const op of engOps) {
            if (isOperationActive(op)) {
              sessionOpIdsRef.current.add(op.operationId);
            }
          }
          setOperations(engOps);
        }
        const normalizedEng = normalizeDownloadEngineStatusPayload(engRes.data, providerId);
        if (normalizedEng) {
          setEngineSnapshot(normalizedEng);
          setEngineImageInput((prev) =>
            prev.trim()
              ? prev
              : normalizedEng.managedEngine.image || normalizedEng.managedEngine.defaultImage,
          );
        }
      }
      return true;
    } finally {
      if (statusRequestRef.current === request) {
        statusRequestRef.current = null;
        setLoadingStatus(false);
      }
    }
  }, [executionMode, isQb, providerId]);

  useEffect(() => {
    setFilter('all');
    setTasks(executionMode === 'demo' ? (isQb ? SEED_QBITTORRENT_TASKS : SEED_MOTRIX_TASKS) : []);
    setDownloadLimitMib(isQb ? 80 : 120);
    setUploadLimitMib(isQb ? 20 : 30);
    setNewTaskModalOpen(false);
    setNewTaskError(null);
    setFolderModalOpen(false);
    setMagnetOrUrl(
      executionMode === 'demo'
        ? isQb
          ? 'magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&dn=Xiaomi-NAS-Linux-Image.iso'
          : 'https://mirrors.xiaomi.example.com/images/Xiaomi-NAS-SDK-2026.tar.zst'
        : '',
    );
    setSavePath(executionMode === 'demo' ? '/nas/pool0/u10001/data/MediaLibrary' : '');
    setNotice(null);
    setLiveLoaded(false);
    setPoolReady(false);
    setNasDirectories(executionMode === 'demo' ? DEFAULT_NAS_DIRECTORIES : EMPTY_NAS_DIRECTORIES);
    setDirLoadError(null);
    setEngineSnapshot(null);
    setEngineImageInput(
      isQb
        ? 'lscr.io/linuxserver/qbittorrent:5.2.3_v2.0.14-ls474'
        : 'ghcr.io/agalwood/motrix-server:2.0.0-beta.40',
    );
    setEngineMirrorPrefix('');
    setEngineConfigExpanded(false);
    setNatModalAction(null);
    setNatAckChecked(false);
    setOperations([]);
    setDismissedOpIds([]);
    sessionOpIdsRef.current.clear();
    prevActiveOpsRef.current.clear();
    if (executionMode === 'live') {
      void fetchLiveStatus();
    }
    return () => statusRequestRef.current?.abort();
  }, [executionMode, fetchLiveStatus, isQb]);

  const handleCloseNewTaskModal = () => {
    if (folderModalOpen) {
      return;
    }
    setNewTaskModalOpen(false);
  };

  const handleCloseNatModal = () => {
    setNatModalAction(null);
    setNatAckChecked(false);
  };

  const recordIncomingOperation = useCallback((op: OperationSnapshot) => {
    sessionOpIdsRef.current.add(op.operationId);
    setDismissedOpIds((prev) => prev.filter((id) => id !== op.operationId));
    setOperations((prev) => mergeOperationSnapshot(prev, op));
  }, []);

  const handleDismissOperation = useCallback((operationId: string) => {
    setDismissedOpIds((prev) => (prev.includes(operationId) ? prev : [...prev, operationId]));
  }, []);

  useEffect(() => {
    const nextMap = new Map<string, OperationSnapshot>();
    for (const op of operations) {
      if (isOperationActive(op)) {
        nextMap.set(op.operationId, op);
      }
    }
    prevActiveOpsRef.current = nextMap;
  }, [operations]);

  const hasActiveOperations =
    executionMode === 'live' && operations.some((op) => isOperationActive(op));

  useEffect(() => {
    if (!hasActiveOperations || executionMode !== 'live' || typeof window === 'undefined') {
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
          for (const doneOp of finishedOps) {
            if (doneOp.operationStatus === 'succeeded') {
              setEngineConfigExpanded(false);
              setNotice(`受管 ${isQb ? 'qBittorrent' : 'Motrix'} 下载引擎容器已部署并启动`);
            } else {
              setNotice(doneOp.error || '受管下载引擎部署任务未完成');
            }
          }
          if (!cancelled) {
            void fetchLiveStatus();
          }
        }

        if (nextList.some((op) => isOperationActive(op)) && !cancelled) {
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
  }, [executionMode, fetchLiveStatus, hasActiveOperations, isQb, providerId]);

  const hasActiveTasks = executionMode === 'live' && hasActiveDownloadTasks(tasks);

  // Lightweight background polling while live tasks are actively transferring/confirming/queued
  useEffect(() => {
    if (!hasActiveTasks || mutationBusy || loadingStatus || typeof window === 'undefined') {
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      return;
    }
    let cancelled = false;
    let timerId: number | null = null;
    let activeController: AbortController | null = null;
    let refreshOnVisible = false;

    const clearScheduled = () => {
      if (timerId !== null) {
        window.clearTimeout(timerId);
        timerId = null;
      }
    };

    const scheduleNext = () => {
      clearScheduled();
      if (cancelled || (typeof document !== 'undefined' && document.hidden)) {
        return;
      }
      timerId = window.setTimeout(() => {
        void pollTasksOnce();
      }, DOWNLOAD_TASK_POLL_INTERVAL_MS);
    };

    const pollTasksOnce = async () => {
      clearScheduled();
      if (cancelled || activeController || (typeof document !== 'undefined' && document.hidden)) {
        return;
      }
      if (statusRequestRef.current) {
        scheduleNext();
        return;
      }
      const controller = new AbortController();
      activeController = controller;
      taskPollRef.current = controller;
      let shouldContinue = true;
      try {
        const res = await workbenchApiGet<LiveDownloadStatusPayload>(
          ctx,
          '/api/status?filter=all',
          { timeoutMs: 8000, signal: controller.signal },
        );
        if (cancelled || controller.signal.aborted) {
          return;
        }
        if (res.ok && res.data && res.data.ok === true) {
          const payload = res.data;
          const nextTasks = Array.isArray(payload.tasks) ? payload.tasks : [];
          setTasks(nextTasks);
          setPoolReady(Boolean(payload.poolReady));
          setLiveLoaded(true);
          shouldContinue = hasActiveDownloadTasks(nextTasks);
        }
      } finally {
        if (activeController === controller) {
          activeController = null;
        }
        if (taskPollRef.current === controller) {
          taskPollRef.current = null;
        }
        if (!cancelled && shouldContinue) {
          if (refreshOnVisible) {
            refreshOnVisible = false;
            void pollTasksOnce();
          } else {
            scheduleNext();
          }
        }
      }
    };

    const handleVisibilityChange = () => {
      if (cancelled || typeof document === 'undefined') {
        return;
      }
      if (document.hidden) {
        clearScheduled();
        activeController?.abort();
        return;
      }
      if (activeController) {
        refreshOnVisible = true;
      } else {
        void pollTasksOnce();
      }
    };

    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', handleVisibilityChange);
    }
    if (typeof document === 'undefined' || !document.hidden) {
      scheduleNext();
    }

    return () => {
      cancelled = true;
      clearScheduled();
      activeController?.abort();
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', handleVisibilityChange);
      }
    };
  }, [hasActiveTasks, loadingStatus, mutationBusy, providerId]);

  const activeEngineOp = useMemo(
    () => findConflictingOperation(operations, { kinds: ['engine_deploy'] }),
    [operations],
  );
  const visibleEngineOps = useMemo(
    () =>
      selectVisibleOperations(operations, {
        dismissedIds: dismissedOpIds,
        sessionOpIds: sessionOpIdsRef.current,
        kinds: ['engine_deploy'],
      }),
    [dismissedOpIds, operations],
  );

  const handleDeployManagedEngine = async () => {
    const actionLabel = `部署受管 ${isQb ? 'qBittorrent' : 'Motrix'} 下载引擎容器`;
    if (executionMode === 'demo') {
      setNotice(
        formatWorkbenchMutationFeedback(
          'demo',
          actionLabel,
          '演示模式下不拉取真实容器；真实设备将校验 /data >= 768 MiB 可用空间，按最小权限配置启动回环绑定容器。',
        ).message,
      );
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      setNotice(formatWorkbenchMutationFeedback('live', actionLabel, '').message);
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
          setEngineSnapshot(nextSnap);
        }
      }
      await fetchLiveStatus();
      setEngineConfigExpanded(false);
      setNotice(`受管 ${isQb ? 'qBittorrent' : 'Motrix'} 下载引擎容器已部署并启动`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleManagedEngineAction = async (action: 'start' | 'stop') => {
    const actionLabel = `${action === 'start' ? '启动' : '停止'}受管 ${isQb ? 'qBittorrent' : 'Motrix'} 容器`;
    if (executionMode === 'demo') {
      setNotice(formatWorkbenchMutationFeedback('demo', actionLabel, '演示模式预览。').message);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      setNotice(formatWorkbenchMutationFeedback('live', actionLabel, '').message);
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
          setEngineSnapshot(nextSnap);
        }
      }
      await fetchLiveStatus();
      setNotice(`已完成${actionLabel}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleUninstallManagedEngine = async () => {
    const actionLabel = `卸载受管 ${isQb ? 'qBittorrent' : 'Motrix'} 容器`;
    if (executionMode === 'demo') {
      setNotice(
        formatWorkbenchMutationFeedback(
          'demo',
          actionLabel,
          '真实设备仅移除带所有权标签的受管容器，完整保留已下载文件与配置目录。',
        ).message,
      );
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      setNotice(formatWorkbenchMutationFeedback('live', actionLabel, '').message);
      return;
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
        setNotice(res.error || '卸载受管下载引擎失败');
        return;
      }
      if (res.data.engineStatus) {
        const nextSnap = normalizeDownloadEngineStatusPayload(res.data.engineStatus, providerId);
        if (nextSnap) {
          setEngineSnapshot(nextSnap);
        }
      }
      await fetchLiveStatus();
      setNotice('已卸载受管下载引擎容器（全部已下载文件与引擎配置目录均已完整保留）');
    } finally {
      setMutationBusy(false);
    }
  };

  const handleConfirmBridgeNatMutation = async () => {
    if (!natModalAction || !natAckChecked) {
      return;
    }
    const targetEnabled = natModalAction === 'enable';
    const actionLabel = targetEnabled ? '开启宿主机 docker0 出网 NAT' : '撤销宿主机 docker0 出网 NAT';
    if (executionMode === 'demo') {
      handleCloseNatModal();
      setNotice(
        formatWorkbenchMutationFeedback(
          'demo',
          actionLabel,
          '演示模式下不会修改宿主机 iptables；真实设备仅操作单条 POSTROUTING MASQUERADE 规则且绝不改动 FORWARD 链。',
        ).message,
      );
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      handleCloseNatModal();
      setNotice(formatWorkbenchMutationFeedback('live', actionLabel, '').message);
      return;
    }
    beginMutation();
    try {
      const res = await workbenchApiPost<{ ok?: boolean }>(ctx, '/api/engine/bridge-nat', {
        enabled: targetEnabled,
        confirmNatMutation: true,
      });
      if (!res.ok || !res.data) {
        setNotice(res.error || `${actionLabel}失败`);
        return;
      }
      handleCloseNatModal();
      await fetchLiveStatus();
      setNotice(
        targetEnabled
          ? '已写入 docker0 POSTROUTING MASQUERADE 出网规则并持久化（未改动 FORWARD 链）'
          : '已撤销 docker0 POSTROUTING MASQUERADE 出网规则并清除开机重放标记',
      );
    } finally {
      setMutationBusy(false);
    }
  };

  const handleBrowseNasDirectory = async (dirPath: string) => {
    if (executionMode !== 'live') {
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      return;
    }
    setLoadingDirectories(true);
    setDirLoadError(null);
    const qs = dirPath ? `?parent=${encodeURIComponent(dirPath)}` : '';
    const res = await workbenchApiGet<LiveDownloadDirectoriesPayload>(ctx, `/api/directories${qs}`);
    setLoadingDirectories(false);
    if (!res.ok || !res.data || res.data.ok !== true) {
      setDirLoadError(res.error ?? '读取 NAS 目录失败');
      return;
    }
    const fetched = Array.isArray(res.data.directories)
      ? res.data.directories.filter((d): d is string => typeof d === 'string' && d.trim().length > 0)
      : [];
    setNasDirectories((prev) => Array.from(new Set([...prev, ...fetched])));
  };

  const handleCreateNasSubfolder = async (
    parentPath: string,
    name: string,
  ): Promise<FolderCreateSubfolderResponse> => {
    if (executionMode !== 'live') {
      return { ok: false, error: '当前非真实环境模式。' };
    }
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
    if (executionMode === 'live') {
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
      return;
    }
    const nextVal = stepSpeedLimitValue(downloadLimitMib, delta, 5, 500);
    const feedback = formatWorkbenchMutationFeedback(
      executionMode,
      `调整全局下载限速至 ${nextVal} MiB/s`,
      `已将全局下载限速调整为 ${nextVal} MiB/s`,
    );
    setNotice(feedback.message);
    if (!feedback.allowedInFrontend) {
      return;
    }
    setDownloadLimitMib(nextVal);
  };

  const handleStepUploadLimit = async (delta: number) => {
    if (executionMode === 'live') {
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
      return;
    }
    const nextVal = stepSpeedLimitValue(uploadLimitMib, delta, 1, 200);
    const feedback = formatWorkbenchMutationFeedback(
      executionMode,
      `调整全局上传限速至 ${nextVal} MiB/s`,
      `已将全局上传限速调整为 ${nextVal} MiB/s`,
    );
    setNotice(feedback.message);
    if (!feedback.allowedInFrontend) {
      return;
    }
    setUploadLimitMib(nextVal);
  };

  const handleTogglePauseResume = async (taskId: string) => {
    const target = tasks.find((t) => t.id === taskId);
    if (!target) {
      return;
    }
    const { primaryToggleAction, primaryToggleLabel } = resolveDownloadTaskCardModel(target, providerId);
    if (!primaryToggleAction) return;
    const actionText = `${primaryToggleLabel}任务`;
    if (executionMode === 'live') {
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
      return;
    }
    const feedback = formatWorkbenchMutationFeedback(
      executionMode,
      `${actionText}「${target.name}」`,
      `已${actionText}「${target.name}」`,
    );
    if (!feedback.allowedInFrontend) {
      setNotice(feedback.message);
      return;
    }
    setTasks((prev) =>
      prev.map((item) => {
        if (item.id !== taskId) {
          return item;
        }
        if (primaryToggleAction === 'resume') {
          return {
            ...item,
            category: 'downloading',
            status: 'transferring',
            errorMessage: '',
            downloadSpeedText: '24.6 MiB/s',
            etaText: '已恢复传输',
          };
        }
        return {
          ...item,
          category: 'stopped',
          status: 'paused',
          downloadSpeedText: '0 B/s',
          uploadSpeedText: '0 B/s',
          etaText: '已手动暂停',
        };
      }),
    );
    setNotice(feedback.message);
  };

  const handleDeleteTask = async (taskId: string) => {
    const target = tasks.find((t) => t.id === taskId);
    if (!target) {
      return;
    }
    if (executionMode === 'live') {
      const ctx = resolveWorkbenchRuntimeContext(providerId);
      if (!ctx) {
        setNotice('缺少下载后端会话上下文，无法删除下载任务。');
        return;
      }
      beginMutation();
      const res = await workbenchApiPost<LiveDownloadActionPayload>(ctx, '/api/tasks/action', {
        taskId,
        action: 'delete',
        deleteWithFiles: false,
      });
      setMutationBusy(false);
      if (!res.ok || !res.data || res.data.ok !== true) {
        setNotice(res.error ?? '删除下载任务失败。');
        return;
      }
      setTasks((prev) => prev.filter((item) => item.id !== taskId));
      setNotice(`已从下载队列移除「${target.name}」（保留已下载文件）。`);
      return;
    }
    setTasks((prev) => prev.filter((item) => item.id !== taskId));
    setNotice(`已移除任务「${target.name}」`);
  };

  const handleConfirmVerify = (taskId: string) => {
    const target = tasks.find((t) => t.id === taskId);
    const feedback = formatWorkbenchMutationFeedback(
      executionMode,
      `确认任务「${target?.name ?? taskId}」服务端落盘校验`,
      '已模拟服务端分片落盘校验完成，任务状态已更新为已完成。',
    );
    if (!feedback.allowedInFrontend) {
      setNotice(feedback.message);
      return;
    }
    setTasks((prev) =>
      prev.map((item) =>
        item.id === taskId
          ? {
              ...item,
              percent: 100,
              serverConfirmedCompleted: true,
              status: 'completed',
              category: 'completed',
              downloadSpeedText: '0 B/s',
              etaText: '服务端校验已完成',
            }
          : item,
      ),
    );
    setNotice(feedback.message);
  };

  const handleCopyTaskLink = async (
    task: DownloadTaskItem,
    sourceUri: string | null,
  ) => {
    if (!sourceUri) {
      setNotice(`任务「${task.name}」未记录原始下载链接。`);
      return;
    }
    let copied = false;
    try {
      if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(sourceUri);
        copied = true;
      }
    } catch {
      copied = false;
    }
    if (!copied && typeof document !== 'undefined') {
      try {
        const textarea = document.createElement('textarea');
        textarea.value = sourceUri;
        textarea.setAttribute('readonly', '');
        textarea.style.position = 'fixed';
        textarea.style.top = '-9999px';
        textarea.style.left = '-9999px';
        document.body.appendChild(textarea);
        textarea.select();
        copied = typeof document.execCommand === 'function' && document.execCommand('copy');
        document.body.removeChild(textarea);
      } catch {
        copied = false;
      }
    }
    if (copied) {
      setNotice(`已复制「${task.name}」的下载链接`);
    } else {
      setNotice(`当前环境不支持一键写入剪贴板，请鼠标悬浮或手动复制「${task.name}」的下载链接。`);
    }
  };

  const handleAddDownloadTask = async () => {
    const trimmed = magnetOrUrl.trim();
    if (!trimmed) {
      setNewTaskError('请先输入下载链接。');
      return;
    }
    const safeName = inferDownloadTaskName(trimmed, tasks.length + 1);
    if (executionMode === 'live') {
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
      const res = await workbenchApiPost<LiveDownloadActionPayload>(ctx, '/api/tasks', {
        sourceUri: trimmed,
        savePath,
      });
      setMutationBusy(false);
      if (!res.ok || !res.data || res.data.ok !== true) {
        setNewTaskError(res.error ?? '添加下载任务失败。');
        return;
      }
      setNewTaskModalOpen(false);
      setMagnetOrUrl('');
      const created = res.data.task;
      if (created) {
        setTasks((prev) => [created, ...prev.filter((item) => item.id !== created.id)]);
      }
      setNotice(`已添加下载任务「${res.data.task?.name ?? safeName}」至 ${savePath}`);
      return;
    }
    const feedback = formatWorkbenchMutationFeedback(
      executionMode,
      `新建下载任务「${safeName}」`,
      `已添加下载任务「${safeName}」至 ${savePath}`,
    );
    if (!feedback.allowedInFrontend) {
      setNewTaskModalOpen(false);
      setNotice(feedback.message);
      return;
    }

    const created: DownloadTaskItem = {
      id: `${providerId}-task-${Date.now()}`,
      name: safeName,
      sourceUri: trimmed,
      sizeText: '1.92 GiB',
      downloadedSizeText: '354 MiB',
      downloadSpeedText: '31.5 MiB/s',
      uploadSpeedText: isQb ? '2.4 MiB/s' : '0 B/s',
      etaText: '剩余 48 秒',
      percent: 18,
      serverConfirmedCompleted: false,
      status: 'transferring',
      category: 'downloading',
      savePath,
      peersText: isQb ? '种子 28 · 用户 11' : 'Aria2 RPC · 16 线程并发',
    };
    setTasks((prev) => [created, ...prev]);
    setNewTaskModalOpen(false);
    setNotice(feedback.message);
  };

  return (
    <div className="hg-workbench-stack" data-testid={`download-workbench-${providerId}`}>
      {notice ? (
        <div className="hg-modal-info-box" role="status" data-testid="download-workbench-notice">
          {notice}
        </div>
      ) : null}

      {/* Top Overview & Global Speed Stepper Controls */}
      <section className="hg-dm-panel">
        <div className="hg-dm-panel-head">
          <div className="hg-dm-panel-title-wrap">
            <span className="hg-dm-section-icon">
              <HyperGlassIcon name="plugin-download" size={18} />
            </span>
            <div>
              <h3 className="hg-dm-panel-title">
                {isQb ? 'qBittorrent 极速下载工作台' : 'Motrix 多协议下载工作台'}
              </h3>
            </div>
          </div>

          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, alignItems: 'center' }}>
            {executionMode === 'live' ? (
              <button
                type="button"
                className="hg-btn"
                disabled={loadingStatus || mutationBusy}
                onClick={() => void fetchLiveStatus()}
                data-testid="download-refresh-btn"
              >
                {loadingStatus ? '刷新中…' : '刷新状态'}
              </button>
            ) : null}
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

        {executionMode === 'live' && liveLoaded && !poolReady ? (
          <div className="hg-modal-info-box" style={{ marginBottom: 12 }} data-testid="download-pool-warning">
            数据池 `/nas/pool0/&lt;owner&gt;/data` 当前未就绪，创建目录或下载落盘可能受限。
          </div>
        ) : null}

        {/* Managed Download Engine Controller & Read-Only Bridge NAT Preflight */}
        <div
          className="hg-modal-info-box"
          style={{ marginBottom: 14 }}
          data-testid="download-managed-engine-panel"
        >
          <div className="hg-wb-toolbar">
            <div>
              <h4 className="hg-dm-panel-title">
                {executionMode === 'demo'
                  ? `受管下载引擎 · 演示预览（${isQb ? 'qBittorrent ARM64' : 'Motrix Server ARM64'}）`
                  : !engineSnapshot
                    ? '受管下载引擎 · 正在探测本地容器与网络环境'
                    : engineSnapshot.managedEngine.status === 'external_conflict'
                      ? `受管下载引擎 · 检测到外部同名容器 ${engineSnapshot.managedEngine.containerName}（已拒绝接管）`
                      : engineSnapshot.managedEngine.running
                        ? `受管下载引擎 · 运行中（${engineSnapshot.managedEngine.loopbackBind}）`
                        : engineSnapshot.managedEngine.exists
                          ? `受管下载引擎 · 已安装但已停止（${engineSnapshot.managedEngine.containerName}）`
                          : '受管下载引擎 · 尚未部署受管容器'}
              </h4>
              {executionMode === 'live' && engineSnapshot ? (
                <div
                  className="hg-status-strip hg-tabular-nums"
                  style={{ marginTop: 8, marginBottom: 0, padding: '6px 10px' }}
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
                </div>
              ) : null}
            </div>
            <div className="hg-wb-actions">
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                disabled={
                  Boolean(activeEngineOp) ||
                  mutationBusy ||
                  (executionMode === 'live' &&
                    engineSnapshot !== null &&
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
                  type="button"
                  className="hg-btn hg-btn-danger"
                  disabled={Boolean(activeEngineOp) || mutationBusy}
                  onClick={() => void handleUninstallManagedEngine()}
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
          {visibleEngineOps.length > 0 ? (
            <div className="hg-workbench-stack" style={{ marginTop: 10 }}>
              {visibleEngineOps.map((op) => (
                <OperationProgressCard
                  key={op.operationId}
                  operation={op}
                  onDismiss={handleDismissOperation}
                  testId="download-engine-operation-card"
                />
              ))}
            </div>
          ) : null}
          {engineConfigExpanded ? (
            <div className="hg-workbench-stack" style={{ marginTop: 10 }} data-testid="download-engine-image-form">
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
                {executionMode === 'demo' || liveLoaded ? `${downloadLimitMib} MiB/s` : '未读取'}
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
                {executionMode === 'demo' || liveLoaded ? `${uploadLimitMib} MiB/s` : '未读取'}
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

        {/* Task List with Type B Task Completion Progress Bars */}
        <div className="hg-dm-docker-list" data-testid="download-task-list">
          {visibleTasks.length === 0 ? (
            <div className="hg-modal-info-box" data-testid="download-live-empty-state">
              {executionMode === 'live'
                ? '尚未获取到真实下载引擎任务快照（真实设备模式下不展示任何模拟下载或已完成任务）。'
                : '当前筛选条件下暂无下载任务。'}
            </div>
          ) : null}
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
                      {model.isIndeterminateConfirm && executionMode === 'demo' ? (
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          onClick={() => handleConfirmVerify(task.id)}
                          data-testid={`download-confirm-verify-${task.id}`}
                        >
                          模拟服务端确认
                        </button>
                      ) : null}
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
                        type="button"
                        className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                        disabled={mutationBusy}
                        onClick={() => void handleDeleteTask(task.id)}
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

                <div className="hg-progress-track">
                  <div
                    className={`hg-progress-fill ${
                      model.percentTone === 'success'
                        ? 'hg-progress-tone-ok'
                        : model.percentTone === 'warning'
                          ? 'hg-progress-tone-warn'
                          : model.percentTone === 'danger'
                            ? 'hg-progress-tone-danger'
                            : 'hg-progress-tone-primary'
                    }`}
                    style={{ width: `${model.widthPercent}%` }}
                    data-testid={`download-progress-fill-${task.id}`}
                  />
                </div>
              </div>
            );
          })}
        </div>
      </section>

      {/* New Download Task Modal + Nested FolderBrowserModal */}
      <HyperGlassModal
        isOpen={newTaskModalOpen}
        modalId={`download-new-task-modal-${providerId}`}
        title={`新建${isQb ? ' qBittorrent 磁力/种子' : ' Motrix 多协议'}下载任务`}
        coveredByNestedModal={folderModalOpen}
        triggerElementId="download-open-new-task-btn"
        backdropTestId="download-new-task-modal"
        closeAriaLabel="关闭新建下载弹窗"
        closeTestId="download-new-task-close-btn"
        onClose={handleCloseNewTaskModal}
        footer={({ onRequestClose }) => (
          <>
            <button type="button" className="hg-btn" onClick={onRequestClose}>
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
            onChange={(e) => setMagnetOrUrl(e.target.value)}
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
              onClick={() => setFolderModalOpen(true)}
              data-testid="download-choose-folder-btn"
            >
              选择目录…
            </button>
          </div>
        </div>
        {newTaskError ? (
          <div role="alert" className="hg-modal-info-box">{newTaskError}</div>
        ) : null}
      </HyperGlassModal>

      {folderModalOpen ? (
        <FolderBrowserModal
          modalId="download-save-folder-modal"
          title="选择下载任务保存目录"
          storageLabel="小米 NAS 本地存储池"
          directories={executionMode === 'demo' ? DEFAULT_NAS_DIRECTORIES : nasDirectories}
          initialPath={savePath}
          triggerElementId="download-choose-folder-btn"
          executionMode={executionMode}
          loadingDirectories={executionMode === 'live' ? loadingDirectories : false}
          loadError={executionMode === 'live' ? dirLoadError : null}
          onBrowseDirectory={executionMode === 'live' ? handleBrowseNasDirectory : undefined}
          onCreateSubfolder={executionMode === 'live' ? handleCreateNasSubfolder : undefined}
          onCancel={() => setFolderModalOpen(false)}
          onConfirm={(selected) => {
            setSavePath(selected);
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
        triggerElementId="download-nat-open-modal-btn"
        backdropTestId="download-nat-uac-modal"
        closeAriaLabel="关闭网络变更授权弹窗"
        onClose={handleCloseNatModal}
        footer={({ onRequestClose }) => (
          <>
            <button type="button" className="hg-btn" onClick={onRequestClose}>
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
              {natModalAction === 'enable' ? '确认授权并开启 NAT' : '确认撤销 NAT 规则'}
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
            onChange={setNatAckChecked}
            testId="download-nat-uac-checkbox"
            label="我已确认上述单条 POSTROUTING MASQUERADE 变更范围，并主动授权执行本次操作"
          />
        </div>
      </HyperGlassModal>
    </div>
  );
};
