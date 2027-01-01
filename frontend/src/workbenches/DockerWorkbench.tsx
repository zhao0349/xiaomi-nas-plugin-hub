import { mergeOperationDetails, mergeOverviewOperations } from '../lib/dockerOperationState';
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AdaptivePicker } from '../components/AdaptivePicker';
import { ConfirmActionModal, useConfirmAction } from '../components/ConfirmActionModal';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import { HyperGlassModal } from '../components/HyperGlassModal';
import { useNotificationCenter } from '../components/NotificationCenterProvider';
import {
  SegmentedControl,
  segmentedPanelId,
  segmentedTabId,
} from '../components/SegmentedControl';
import {
  OPERATION_POLL_INTERVAL_MS,
  extractActiveOperationFromPayload,
  findConflictingOperation,
  isOperationActive,
  mergeOperationSnapshot,
  normalizeOperationList,
  normalizeOperationSnapshot,
  type OperationSnapshot,
} from '../lib/operationState';
import {
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../lib/workbenchClient';
import { formatBackendUnavailableMessage } from '../lib/pluginWorkbenches';
import {
  DOCKER_IMAGE_SORT_OPTIONS,
  isProtectedDockerContainer,
  needsNewComposeDigestConfirmation,
  normalizeDockerComposeEnginePayload,
  normalizeDockerContainersList,
  normalizeDockerImagesList,
  normalizeDockerOverviewPayload,
  normalizeDockerPendingContainerUpgrades,
  parseHostPrivilegeConfirmPayload,
  resolveDockerTabRefreshScope,
  sortDockerImages,
  type DockerComposeEngineStatus,
  type DockerComposeStackItem,
  type DockerContainerItem,
  type DockerHostPrivilegeStatus,
  type DockerImageItem,
  type DockerImageSortOrder,
  type DockerLiveSnapshotSeed,
  type DockerPendingContainerUpgradeItem,
  type DockerRestartPolicy,
  type DockerUnconfirmedComposeDeploymentItem,
} from './docker/model';
import {
  filterSelectedContainerIds,
  shouldConfirmComposeStackNameSwitch,
} from './docker/composeModel';
import {
  normalizeDockerNetworksPayload,
  normalizeDockerVolumesPayload,
  type DockerNetworkItem,
  type DockerVolumeItem,
} from './docker/topologyModel';
import { ContainersTab } from './docker/ContainersTab';
import { ImagesTab } from './docker/ImagesTab';
import { ComposeTab } from './docker/ComposeTab';
import { VolumesTab } from './docker/VolumesTab';
import { HostPrivilegeModals } from './docker/HostPrivilegeModals';
import { useHostPrivilegeWorkflow } from './docker/useHostPrivilegeWorkflow';
import { TopologyModals, useTopologyModals } from './docker/TopologyModals';
import {
  ContainerActionModals,
  useContainerActionModals,
} from './docker/ContainerActionModals';
import {
  ContainerLogsModal,
  useContainerLogsModal,
} from './docker/ContainerLogsModal';

const RECOVERY_STATE_LABELS: Record<string, string> = {
  running: '运行中', created: '已创建未启动', exited: '已停止', paused: '已暂停',
  restarting: '正在重启', dead: '已失效', removing: '正在移除',
};

function unexpectedRecoveryState(tx: DockerPendingContainerUpgradeItem): boolean {
  return tx.backupExists && !(tx.wasRunning ? tx.newContainerState === 'running'
    : ['created', 'exited'].includes(tx.newContainerState));
}

export interface DockerWorkbenchProps {
  initialLiveSnapshot?: DockerLiveSnapshotSeed | null;
}

export const DockerWorkbench: React.FC<DockerWorkbenchProps> = ({
  initialLiveSnapshot = null,
}) => {
  const confirmAction = useConfirmAction();
  const [activeTab, setActiveTab] = useState<'containers' | 'images' | 'compose' | 'volumes'>(
    'containers',
  );
  const [containers, setContainers] = useState<DockerContainerItem[]>(() =>
    initialLiveSnapshot ? initialLiveSnapshot.containers : [],
  );
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [imageSort, setImageSort] = useState<DockerImageSortOrder>('pulled_desc');
  const [images, setImages] = useState<DockerImageItem[]>(
    () => initialLiveSnapshot?.images ?? [],
  );
  const [volumes, setVolumes] = useState<DockerVolumeItem[]>(
    () => initialLiveSnapshot?.volumes ?? [],
  );
  const [networks, setNetworks] = useState<DockerNetworkItem[]>(
    () => initialLiveSnapshot?.networks ?? [],
  );
  const [composeStacks, setComposeStacks] = useState<DockerComposeStackItem[]>(
    () => initialLiveSnapshot?.composeStacks ?? [],
  );
  const [unconfirmedComposeDeployments, setUnconfirmedComposeDeployments] = useState<
    DockerUnconfirmedComposeDeploymentItem[]
  >(() => initialLiveSnapshot?.unconfirmedComposeDeployments ?? []);
  const [pendingContainerUpgrades, setPendingContainerUpgrades] = useState<
    DockerPendingContainerUpgradeItem[]
  >(() => initialLiveSnapshot?.pendingContainerUpgrades ?? []);
  const [composeEngine, setComposeEngine] = useState<DockerComposeEngineStatus | null>(
    () => initialLiveSnapshot?.composeEngine ?? null,
  );
  const [composeCustomOpen, setComposeCustomOpen] = useState(false);
  const [composeEnginePanelExpanded, setComposeEnginePanelExpanded] = useState(false);
  const [containerStackFilter, setContainerStackFilter] = useState<string | null>(null);
  const [pendingStackNameFill, setPendingStackNameFill] = useState<string | null>(null);
  const [composeCustomUrl, setComposeCustomUrl] = useState('');
  const [composeCustomSha256, setComposeCustomSha256] = useState('');
  const [liveSnapshotLoaded, setLiveSnapshotLoaded] = useState<boolean>(
    () => initialLiveSnapshot !== null,
  );
  const [composeStackName, setComposeStackName] = useState('');
  const [composeYaml, setComposeYaml] = useState('');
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
  const setStatusNotice = useCallback(
    (msg: string | null) => {
      if (msg) {
        toast(msg);
      }
    },
    [toast],
  );
  const [mutationBusy, setMutationBusy] = useState<boolean>(false);
  const [refreshingOverview, setRefreshingOverview] = useState<boolean>(false);
  const [refreshingComposeEngine, setRefreshingComposeEngine] = useState<boolean>(false);
  const mountedRef = useRef<boolean>(true);
  const overviewControllerRef = useRef<AbortController | null>(null);
  const imagesControllerRef = useRef<AbortController | null>(null);
  const topologyControllerRef = useRef<AbortController | null>(null);
  const composeEngineControllerRef = useRef<AbortController | null>(null);
  const toolbarRefreshSeqRef = useRef(0);
  const overviewSeqRef = useRef(0);
  const imagesSeqRef = useRef(0);
  const topologySeqRef = useRef(0);
  const composeEngineSeqRef = useRef(0);
  const containersRevisionRef = useRef(0);
  const imagesRevisionRef = useRef(0);
  const topologyRevision = useRef(0);
  const composeEngineRevisionRef = useRef(0);
  const hostPrivilegeRevisionRef = useRef(0);
  const imageSortRef = useRef<DockerImageSortOrder>(imageSort);
  imageSortRef.current = imageSort;
  const fetchLiveOverviewRef = useRef<(opts?: { clearNoticeOnSuccess?: boolean }) => Promise<boolean>>(
    async () => false,
  );
  const fetchLiveTopologyRef = useRef<
    (opts?: {
      clearNoticeOnSuccess?: boolean;
      targets?: 'volumes' | 'networks' | 'both';
      silentErrors?: boolean;
    }) => Promise<boolean>
  >(async () => false);
  const recordIncomingOperationRef = useRef<(op: OperationSnapshot) => void>(() => undefined);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      overviewControllerRef.current?.abort();
      overviewControllerRef.current = null;
      imagesControllerRef.current?.abort();
      imagesControllerRef.current = null;
      topologyControllerRef.current?.abort();
      topologyControllerRef.current = null;
      composeEngineControllerRef.current?.abort();
      composeEngineControllerRef.current = null;
    };
  }, []);
  const [operations, setOperations] = useState<OperationSnapshot[]>([]);
  const sessionOpIdsRef = useRef<Set<string>>(new Set());
  const trackedOpIdsRef = useRef(new Set<string>());
  const [hasTrackedOperations, setHasTrackedOperations] = useState(false);
  const pendingOpContextRef = useRef<
    Map<
      string,
      {
        kind: 'compose_up' | 'compose_engine_install';
        stackName?: string;
        yaml?: string;
        customUrl?: string;
        customSha256?: string;
        confirmedSha256?: string;
        confirmHostPrivilege?: boolean;
      }
    >
  >(new Map());

  const hostPriv = useHostPrivilegeWorkflow({
    initialHostPrivilege: initialLiveSnapshot?.hostPrivilege ?? null,
    hostPrivilegeRevisionRef,
    mutationBusy,
    setMutationBusy,
    setStatusNotice,
    fetchLiveOverviewRef,
  });
  const {
    hostPrivilege,
    hostPrivPendingRemainingSec,
    hostPrivSyncUiMode,
    hostPrivPanelOpen,
    setHostPrivPanelOpen,
    hostPrivBannerRef,
    hostPrivBannerHighlighted,
    hostPrivConfirm,
    setHostPrivConfirm,
    applyHostPrivilegeSnapshot,
    resetHostPrivilegeState,
    fetchHostPrivilegeStatus,
    handleCopySshCommand,
    handleOpenHostPrivilegeRequestModal,
    handleOpenHostPrivilegeRevokeModal,
    handleCancelPendingHostPrivilege,
  } = hostPriv;

  const topologyModals = useTopologyModals({
    mutationBusy,
    setMutationBusy,
    setVolumes,
    setNetworks,
    topologyRevisionRef: topologyRevision,
    setStatusNotice,
    fetchLiveTopology: (opts) => fetchLiveTopologyRef.current(opts),
  });
  const {
    syncRemoveTopologyTarget,
    resetTopologyModals,
    handleOpenCreateVolumeModal,
    handleOpenCreateNetworkModal,
    handleOpenRemoveTopologyModal,
  } = topologyModals;

  const logsModal = useContainerLogsModal({
    containers,
    setStatusNotice,
  });
  const {
    handleOpenLogsModal,
    closeIfMatchingContainer,
    resetAllLogsState,
  } = logsModal;

  const containerModals = useContainerActionModals({
    containers,
    setContainers,
    setSelectedIds,
    containersRevisionRef,
    mountedRef,
    mutationBusy,
    setMutationBusy,
    setStatusNotice,
    fetchLiveOverview: (opts) => fetchLiveOverviewRef.current(opts),
    fetchLiveTopology: (opts) => fetchLiveTopologyRef.current(opts),
    recordIncomingOperation: (op) => recordIncomingOperationRef.current(op),
    scheduleNotificationRefresh,
    onContainerRemoved: closeIfMatchingContainer,
  });
  const {
    resetContainerActionModals,
    handleOpenRemoveContainerModal,
    handleOpenProtectedRestartModal,
    handleOpenUpgradeModal,
  } = containerModals;

  useEffect(() => {
    setContainers(initialLiveSnapshot ? initialLiveSnapshot.containers : []);
    setImages(initialLiveSnapshot?.images ?? []);
    setVolumes(initialLiveSnapshot?.volumes ?? []);
    setNetworks(initialLiveSnapshot?.networks ?? []);
    resetTopologyModals();
    resetContainerActionModals();
    resetAllLogsState();
    setComposeStacks(initialLiveSnapshot?.composeStacks ?? []);
    setUnconfirmedComposeDeployments(initialLiveSnapshot?.unconfirmedComposeDeployments ?? []);
    setPendingContainerUpgrades(initialLiveSnapshot?.pendingContainerUpgrades ?? []);
    setComposeEngine(initialLiveSnapshot?.composeEngine ?? null);
    resetHostPrivilegeState(initialLiveSnapshot?.hostPrivilege ?? null);
    setComposeCustomOpen(false);
    setComposeEnginePanelExpanded(false);
    setContainerStackFilter(null);
    setPendingStackNameFill(null);
    setComposeCustomUrl('');
    setComposeCustomSha256('');
    setLiveSnapshotLoaded(initialLiveSnapshot !== null);
    setSelectedIds([]);
    setComposeStackName('');
    setComposeYaml('');
    overviewControllerRef.current?.abort();
    overviewControllerRef.current = null;
    imagesControllerRef.current?.abort();
    imagesControllerRef.current = null;
    topologyControllerRef.current?.abort();
    topologyControllerRef.current = null;
    composeEngineControllerRef.current?.abort();
    composeEngineControllerRef.current = null;
    setStatusNotice(null);
    setMutationBusy(false);
    setRefreshingOverview(false);
    setRefreshingComposeEngine(false);
    toolbarRefreshSeqRef.current += 1;
    overviewSeqRef.current += 1;
    imagesSeqRef.current += 1;
    topologySeqRef.current += 1;
    composeEngineSeqRef.current += 1;
    containersRevisionRef.current += 1;
    imagesRevisionRef.current += 1;
    topologyRevision.current += 1;
    composeEngineRevisionRef.current += 1;
    hostPrivilegeRevisionRef.current += 1;
    setOperations([]);
    sessionOpIdsRef.current.clear();
    trackedOpIdsRef.current.clear();
    setHasTrackedOperations(false);
    pendingOpContextRef.current.clear();
  }, [initialLiveSnapshot, resetAllLogsState, resetContainerActionModals, resetHostPrivilegeState, resetTopologyModals, setStatusNotice]);

  const trackActiveOperation = useCallback((op: OperationSnapshot) => {
    if (isOperationActive(op) && !sessionOpIdsRef.current.has(op.operationId)) {
      sessionOpIdsRef.current.add(op.operationId);
      trackedOpIdsRef.current.add(op.operationId);
      setHasTrackedOperations(true);
    }
  }, []);
  const fetchLiveOverview = useCallback(
    async (opts?: {
      signal?: AbortSignal;
      clearNoticeOnSuccess?: boolean;
    }) => {
      if (typeof window === 'undefined') {
        return false;
      }
      const ctx = resolveWorkbenchRuntimeContext('dockerctl');
      if (!ctx) {
        return false;
      }
      overviewControllerRef.current?.abort();
      const controller = new AbortController();
      overviewControllerRef.current = controller;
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
      const seq = ++overviewSeqRef.current;
      const toolbarSeq = ++toolbarRefreshSeqRef.current;
      const containersRev = containersRevisionRef.current;
      const imagesRev = imagesRevisionRef.current;
      const topoRev = topologyRevision.current;
      const composeEngineRev = composeEngineRevisionRef.current;
      const hpRev = hostPrivilegeRevisionRef.current;
      setRefreshingOverview(true);
      try {
        const res = await workbenchApiGet<Record<string, unknown>>(
          ctx,
          '/api/overview',
          { timeoutMs: 8000, signal: controller.signal },
        );
        if (controller.signal.aborted || seq !== overviewSeqRef.current || !mountedRef.current) {
          return false;
        }
        if (!res.ok || !res.data || res.data.ok !== true) {
          setStatusNotice(
            res.timedOut
              ? '读取 Docker 实时状态超时，当前保持原状态等待重试'
              : res.error || `读取 Docker 实时状态失败 (${res.status || '异常'})`,
          );
          return false;
        }
        const normalized = normalizeDockerOverviewPayload(res.data);
        if (!normalized) {
          setStatusNotice('读取 Docker 实时状态返回格式异常');
          return false;
        }
        setLiveSnapshotLoaded(true);
        if (containersRev === containersRevisionRef.current) {
          containersRevisionRef.current += 1;
          setContainers(normalized.containers);
        }
        if (imagesRev === imagesRevisionRef.current) {
          imagesRevisionRef.current += 1;
          setImages(normalized.images);
        }
        if (topoRev === topologyRevision.current) {
          topologyRevision.current += 1;
          setVolumes(normalized.volumes);
          setNetworks(normalized.networks);
          syncRemoveTopologyTarget(normalized.volumes, normalized.networks);
        }
        setComposeStacks(normalized.composeStacks);
        setUnconfirmedComposeDeployments(normalized.unconfirmedComposeDeployments);
        setPendingContainerUpgrades(normalized.pendingContainerUpgrades);
        if (composeEngineRev === composeEngineRevisionRef.current) {
          composeEngineRevisionRef.current += 1;
          setComposeEngine(normalized.composeEngine);
        }
        if (hpRev === hostPrivilegeRevisionRef.current) {
          hostPrivilegeRevisionRef.current += 1;
          applyHostPrivilegeSnapshot(normalized.hostPrivilege);
        }
        if (Array.isArray(res.data.operations)) {
          const nextOps = normalizeOperationList(res.data.operations);
          for (const op of nextOps) {
            trackActiveOperation(op);
          }
          setOperations((prev) => mergeOverviewOperations(nextOps, prev, sessionOpIdsRef.current));
        }
        if (opts?.clearNoticeOnSuccess !== false) {
          setStatusNotice(null);
        }
        return true;
      } finally {
        opts?.signal?.removeEventListener('abort', onExternalAbort);
        if (overviewControllerRef.current === controller) {
          overviewControllerRef.current = null;
        }
        if (toolbarSeq === toolbarRefreshSeqRef.current && mountedRef.current) {
          setRefreshingOverview(false);
        }
      }
    },
    [applyHostPrivilegeSnapshot, setStatusNotice, syncRemoveTopologyTarget, trackActiveOperation],
  );

  const fetchLiveImages = useCallback(
    async (opts?: {
      signal?: AbortSignal;
      clearNoticeOnSuccess?: boolean;
      showRefreshSpinner?: boolean;
      sortOrder?: DockerImageSortOrder;
    }) => {
      if (typeof window === 'undefined') {
        return false;
      }
      const ctx = resolveWorkbenchRuntimeContext('dockerctl');
      if (!ctx) {
        return false;
      }
      imagesControllerRef.current?.abort();
      const controller = new AbortController();
      imagesControllerRef.current = controller;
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
      const seq = ++imagesSeqRef.current;
      const imagesRev = imagesRevisionRef.current;
      const toolbarSeq = opts?.showRefreshSpinner ? ++toolbarRefreshSeqRef.current : null;
      if (toolbarSeq !== null) {
        setRefreshingOverview(true);
      }
      const sortOrder = opts?.sortOrder ?? imageSortRef.current;
      try {
        const res = await workbenchApiGet<{ ok?: boolean; images?: unknown[]; error?: string }>(
          ctx,
          `/api/images?sort=${encodeURIComponent(sortOrder)}`,
          { timeoutMs: 8000, signal: controller.signal },
        );
        if (controller.signal.aborted || seq !== imagesSeqRef.current || !mountedRef.current) {
          return false;
        }
        if (!res.ok || !res.data || res.data.ok !== true) {
          setStatusNotice(
            res.timedOut
              ? '读取 Docker 镜像列表超时，请稍后重试'
              : res.error || `读取 Docker 镜像列表失败 (${res.status || '异常'})`,
          );
          return false;
        }
        const nextImages = normalizeDockerImagesList(res.data.images);
        if (!nextImages) {
          setStatusNotice('读取 Docker 镜像列表返回格式异常');
          return false;
        }
        if (imagesRev === imagesRevisionRef.current) {
          imagesRevisionRef.current += 1;
          setImages(nextImages);
        }
        if (opts?.clearNoticeOnSuccess !== false) {
          setStatusNotice(null);
        }
        return true;
      } finally {
        opts?.signal?.removeEventListener('abort', onExternalAbort);
        if (imagesControllerRef.current === controller) {
          imagesControllerRef.current = null;
        }
        if (toolbarSeq !== null && toolbarSeq === toolbarRefreshSeqRef.current && mountedRef.current) {
          setRefreshingOverview(false);
        }
      }
    },
    [setStatusNotice],
  );

  const fetchLiveTopology = useCallback(
    async (opts?: {
      signal?: AbortSignal;
      clearNoticeOnSuccess?: boolean;
      showRefreshSpinner?: boolean;
      silentErrors?: boolean;
      targets?: 'both' | 'volumes' | 'networks';
    }) => {
      if (typeof window === 'undefined') {
        return false;
      }
      const ctx = resolveWorkbenchRuntimeContext('dockerctl');
      if (!ctx) {
        return false;
      }
      const targets = opts?.targets ?? 'both';
      const wantVolumes = targets === 'both' || targets === 'volumes';
      const wantNetworks = targets === 'both' || targets === 'networks';
      topologyControllerRef.current?.abort();
      const controller = new AbortController();
      topologyControllerRef.current = controller;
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
      const seq = ++topologySeqRef.current;
      const topoRev = topologyRevision.current;
      const toolbarSeq = opts?.showRefreshSpinner ? ++toolbarRefreshSeqRef.current : null;
      if (toolbarSeq !== null) {
        setRefreshingOverview(true);
      }
      try {
        const volumesPromise = wantVolumes
          ? workbenchApiGet<{ ok?: boolean; volumes?: unknown[]; error?: string }>(
              ctx,
              '/api/volumes',
              { timeoutMs: 8000, signal: controller.signal },
            )
          : null;
        const networksPromise = wantNetworks
          ? workbenchApiGet<{ ok?: boolean; networks?: unknown[]; error?: string }>(
              ctx,
              '/api/networks',
              { timeoutMs: 8000, signal: controller.signal },
            )
          : null;
        const [volRes, netRes] = await Promise.all([volumesPromise, networksPromise]);
        if (controller.signal.aborted || seq !== topologySeqRef.current || !mountedRef.current) {
          return false;
        }
        const errors: string[] = [];
        let nextVolumes: DockerVolumeItem[] | null = null;
        let nextNetworks: DockerNetworkItem[] | null = null;
        if (wantVolumes) {
          if (
            !volRes ||
            !volRes.ok ||
            !volRes.data ||
            volRes.data.ok !== true ||
            !Array.isArray(volRes.data.volumes)
          ) {
            errors.push(
              volRes?.timedOut ? '读取存储卷列表超时' : volRes?.error || '读取存储卷列表失败',
            );
          } else {
            nextVolumes = normalizeDockerVolumesPayload(volRes.data.volumes);
          }
        }
        if (wantNetworks) {
          if (
            !netRes ||
            !netRes.ok ||
            !netRes.data ||
            netRes.data.ok !== true ||
            !Array.isArray(netRes.data.networks)
          ) {
            errors.push(
              netRes?.timedOut ? '读取网络列表超时' : netRes?.error || '读取网络列表失败',
            );
          } else {
            nextNetworks = normalizeDockerNetworksPayload(netRes.data.networks);
          }
        }
        if (topoRev === topologyRevision.current && (nextVolumes !== null || nextNetworks !== null)) {
          topologyRevision.current += 1;
          if (nextVolumes !== null) {
            setVolumes(nextVolumes);
          }
          if (nextNetworks !== null) {
            setNetworks(nextNetworks);
          }
          syncRemoveTopologyTarget(nextVolumes, nextNetworks);
        }
        if (errors.length > 0) {
          if (!opts?.silentErrors) {
            setStatusNotice(`${errors.join('；')}，请稍后重试`);
          }
          return false;
        }
        if (opts?.clearNoticeOnSuccess !== false) {
          setStatusNotice(null);
        }
        return true;
      } finally {
        opts?.signal?.removeEventListener('abort', onExternalAbort);
        if (topologyControllerRef.current === controller) {
          topologyControllerRef.current = null;
        }
        if (toolbarSeq !== null && toolbarSeq === toolbarRefreshSeqRef.current && mountedRef.current) {
          setRefreshingOverview(false);
        }
      }
    },
    [setStatusNotice, syncRemoveTopologyTarget],
  );

  const fetchLiveComposeEngine = useCallback(
    async (opts?: {
      signal?: AbortSignal;
      clearNoticeOnSuccess?: boolean;
      showSpinner?: boolean;
      forceRefresh?: boolean;
    }) => {
      if (typeof window === 'undefined') {
        return false;
      }
      const ctx = resolveWorkbenchRuntimeContext('dockerctl');
      if (!ctx) {
        return false;
      }
      composeEngineControllerRef.current?.abort();
      const controller = new AbortController();
      composeEngineControllerRef.current = controller;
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
      const seq = ++composeEngineSeqRef.current;
      const engRev = composeEngineRevisionRef.current;
      if (opts?.showSpinner) {
        setRefreshingComposeEngine(true);
      }
      try {
        const res = await workbenchApiGet<{ ok?: boolean; composeEngine?: unknown; error?: string }>(
          ctx,
          opts?.forceRefresh ? '/api/compose/engine?refresh=1' : '/api/compose/engine',
          { timeoutMs: 8000, signal: controller.signal },
        );
        if (controller.signal.aborted || seq !== composeEngineSeqRef.current || !mountedRef.current) {
          return false;
        }
        if (!res.ok || !res.data || res.data.ok !== true) {
          setStatusNotice(
            res.timedOut
              ? '探测 Compose 引擎状态超时，请稍后重试'
              : res.error || `探测 Compose 引擎状态失败 (${res.status || '异常'})`,
          );
          return false;
        }
        const nextEng = normalizeDockerComposeEnginePayload(res.data.composeEngine);
        if (!nextEng) {
          setStatusNotice('探测 Compose 引擎状态返回格式异常');
          return false;
        }
        if (engRev === composeEngineRevisionRef.current) {
          composeEngineRevisionRef.current += 1;
          setComposeEngine(nextEng);
        }
        if (opts?.clearNoticeOnSuccess !== false) {
          setStatusNotice(null);
        }
        return true;
      } finally {
        opts?.signal?.removeEventListener('abort', onExternalAbort);
        if (composeEngineControllerRef.current === controller) {
          composeEngineControllerRef.current = null;
        }
        if (seq === composeEngineSeqRef.current && mountedRef.current) {
          setRefreshingComposeEngine(false);
        }
      }
    },
    [setStatusNotice],
  );

  fetchLiveOverviewRef.current = fetchLiveOverview;
  fetchLiveTopologyRef.current = fetchLiveTopology;
  // Probe live backend /api/overview when mounted under valid standalone/gateway route
  useEffect(() => {
    if (typeof window === 'undefined') {
      return;
    }
    const controller = new AbortController();
    void fetchLiveOverview({ signal: controller.signal });
    return () => {
      controller.abort();
    };
  }, [fetchLiveOverview]);

  const sortedImages = useMemo(
    () => sortDockerImages(images, imageSort),
    [images, imageSort],
  );

  const toggleSelectContainer = (id: string) => {
    setSelectedIds((prev) =>
      prev.includes(id) ? prev.filter((item) => item !== id) : [...prev, id],
    );
  };

  const inferStackName = useCallback((): string => {
    const manual = composeStackName.trim().toLowerCase();
    if (manual) {
      return manual;
    }
    const nameMatch = composeYaml.match(/^name[ \t]*:[ \t]*['"]?([A-Za-z0-9][A-Za-z0-9_-]{1,63})['"]?[ \t]*(?:#.*)?\r?$/m);
    if (nameMatch) {
      return nameMatch[1].toLowerCase();
    }
    return '';
  }, [composeStackName, composeYaml]);

  const recordIncomingOperation = useCallback((op: OperationSnapshot) => {
    trackActiveOperation(op);
    sessionOpIdsRef.current.add(op.operationId);
    if (!isOperationActive(op) || trackedOpIdsRef.current.has(op.operationId)) {
      setOperations((prev) => mergeOperationSnapshot(prev, op));
    }
    scheduleNotificationRefresh();
  }, [scheduleNotificationRefresh, trackActiveOperation]);

  useEffect(() => {
    if (!hasTrackedOperations || typeof window === 'undefined') {
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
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
      const details = await Promise.all(Array.from(trackedOpIdsRef.current, async (id) => {
        const res = await workbenchApiGet<Record<string, unknown>>(
          ctx,
          `/api/operations?id=${encodeURIComponent(id)}`,
          { timeoutMs: 8000, signal: controller.signal },
        );
        return { id, res };
      }));
      if (cancelled || controller.signal.aborted) {
        return;
      }
      const updates = new Map<string, OperationSnapshot | null>();
      let refreshScope: 'none' | 'images' | 'compose_engine' | 'overview' = 'none';
      const mergeRefreshScope = (
        current: 'none' | 'images' | 'compose_engine' | 'overview',
        next: 'images' | 'compose_engine' | 'overview',
      ): 'images' | 'compose_engine' | 'overview' => (current === 'none' || current === next ? next : 'overview');
      let notifRefreshNeeded = false;
      let terminalNotifRefreshNeeded = false;
      for (const { id, res } of details) {
        if (res.status === 404 && res.errorCode === 'OPERATION_NOT_FOUND') {
          trackedOpIdsRef.current.delete(id);
          pendingOpContextRef.current.delete(id);
          updates.set(id, null);
          setStatusNotice('后台任务记录已过期，无法取得最终状态');
          refreshScope = mergeRefreshScope(refreshScope, 'overview');
          terminalNotifRefreshNeeded = true;
          continue;
        }
        const operation = res.ok ? normalizeOperationSnapshot(res.data) : null;
        if (!operation || operation.operationId !== id) {
          continue;
        }
        updates.set(id, operation);
        if (isOperationActive(operation)) {
          if (notifActiveCountRef.current === 0) {
            notifRefreshNeeded = true;
          }
          continue;
        }
        trackedOpIdsRef.current.delete(id);
        terminalNotifRefreshNeeded = true;
        const pendingCtx = pendingOpContextRef.current.get(operation.operationId);
        pendingOpContextRef.current.delete(operation.operationId);
        if (operation.operationStatus === 'succeeded') {
          if (operation.kind === 'pull_image') {
            refreshScope = mergeRefreshScope(refreshScope, 'images');
            setStatusNotice(`已完成镜像拉取：${operation.target}`);
          } else if (operation.kind === 'container_upgrade') {
            refreshScope = mergeRefreshScope(refreshScope, 'overview');
            const rawRes =
              res.data && typeof res.data.result === 'object' && res.data.result !== null
                ? (res.data.result as Record<string, unknown>)
                : null;
            const summary =
              rawRes && typeof rawRes.healthVerificationSummary === 'string' && rawRes.healthVerificationSummary.trim()
                ? rawRes.healthVerificationSummary.trim()
                : operation.detail || `容器 ${operation.target} 升级完成`;
            setStatusNotice(summary);
          } else if (operation.kind === 'compose_up') {
            refreshScope = mergeRefreshScope(refreshScope, 'overview');
            setStatusNotice(`已验证并部署 Compose 编排栈：${operation.target}`);
          } else if (operation.kind === 'compose_engine_install') {
            refreshScope = mergeRefreshScope(refreshScope, 'compose_engine');
            setComposeCustomOpen(false);
            setStatusNotice('已完成受管 Compose 引擎在线安装与校验');
          } else {
            refreshScope = mergeRefreshScope(refreshScope, 'overview');
          }
        } else if (
          operation.errorCode === 'HOST_PRIVILEGE_CONFIRM_REQUIRED' &&
          (operation.kind === 'compose_up' || operation.kind === 'compose_engine_install')
        ) {
          const fallbackKind =
            operation.kind === 'compose_engine_install' ? 'compose_engine_install' : 'compose_up';
          const confirmPayload = parseHostPrivilegeConfirmPayload(res.data, fallbackKind);
          if (
            confirmPayload && (!pendingCtx?.confirmHostPrivilege ||
              needsNewComposeDigestConfirmation(confirmPayload, pendingCtx.confirmedSha256)) &&
            (operation.kind === 'compose_engine_install' || pendingCtx?.yaml)
          ) {
            setHostPrivConfirm({
              payload: confirmPayload,
              stackName: pendingCtx?.stackName,
              yaml: pendingCtx?.yaml,
              customUrl: pendingCtx?.customUrl,
              customSha256: pendingCtx?.customSha256,
            });
            setStatusNotice(
              operation.kind === 'compose_engine_install'
                ? '自定义 Compose 二进制不属于官方可信摘要，请核对弹窗详情并确认后继续'
                : '检测到高权限 Compose 能力，请核对风险弹窗并确认后执行',
            );
          } else {
            setStatusNotice(operation.error || '后台操作需要宿主级权限二次确认');
          }
        } else {
          if (operation.kind === 'pull_image') {
            refreshScope = mergeRefreshScope(refreshScope, 'images');
          } else if (operation.kind === 'compose_engine_install') {
            refreshScope = mergeRefreshScope(refreshScope, 'compose_engine');
          } else {
            refreshScope = mergeRefreshScope(refreshScope, 'overview');
          }
          setStatusNotice(operation.error || '后台任务未完成');
        }
      }
      if (updates.size > 0) {
        setOperations((prev) => mergeOperationDetails(prev, updates));
      }
      if (terminalNotifRefreshNeeded) {
        scheduleNotificationRefresh();
      } else if (notifRefreshNeeded) {
        void refreshNotifications();
      }
      if (refreshScope === 'images') {
        await fetchLiveImages({ clearNoticeOnSuccess: false, signal: controller.signal });
      } else if (refreshScope === 'compose_engine') {
        await fetchLiveComposeEngine({ clearNoticeOnSuccess: false, signal: controller.signal });
      } else if (refreshScope === 'overview') {
        await fetchLiveOverview({ clearNoticeOnSuccess: false, signal: controller.signal });
      }
      if (cancelled) {
        return;
      }
      if (trackedOpIdsRef.current.size > 0) {
        timerId = window.setTimeout(() => {
          void pollOnce();
        }, OPERATION_POLL_INTERVAL_MS);
      } else {
        setHasTrackedOperations(false);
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
  }, [fetchLiveComposeEngine, fetchLiveImages, fetchLiveOverview, hasTrackedOperations, refreshNotifications, scheduleNotificationRefresh]);

  const activePullOrComposeOp = useMemo(
    () => findConflictingOperation(operations, { kinds: ['pull_image', 'compose_up', 'container_upgrade'] }),
    [operations],
  );
  const activeComposeEngineOp = useMemo(
    () => findConflictingOperation(operations, { kinds: ['compose_engine_install'] }),
    [operations],
  );

  recordIncomingOperationRef.current = recordIncomingOperation;
  const handleRestartPolicyChange = async (id: string, nextPolicy: DockerRestartPolicy) => {
    const target = containers.find((c) => c.id === id);
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(
        formatBackendUnavailableMessage(`更新容器「${target?.name ?? id}」重启策略`),
      );
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{ ok?: boolean }>(ctx, '/api/containers/restart-policy', {
        id: target?.id ?? id,
        restartPolicy: nextPolicy,
      });
      if (!res.ok) {
        setStatusNotice(res.error || '更新容器重启策略失败');
        return;
      }
      const updatedId = target?.id ?? id;
      containersRevisionRef.current += 1;
      setContainers((prev) =>
        prev.map((item) => (item.id === updatedId ? { ...item, restartPolicy: nextPolicy } : item)),
      );
      setStatusNotice(`已更新容器「${target?.name ?? id}」重启策略为 ${nextPolicy}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleToggleContainerState = async (container: DockerContainerItem) => {
    if (isProtectedDockerContainer(container.name) || container.protectedSystem) {
      setStatusNotice('miot_central 为小米 NAS 系统核心容器，禁止停止或删除');
      return;
    }
    if (container.state === 'paused') return;
    const action = container.state === 'running' || container.state === 'restarting' ? 'stop' : 'start';
    const actionVerb = action === 'start' ? '启动' : '停止';
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(`${actionVerb}容器「${container.name}」`));
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{ ok?: boolean; containers?: unknown[] }>(
        ctx,
        '/api/containers/action',
        { id: container.id, action },
      );
      if (!res.ok) {
        setStatusNotice(res.error || `${actionVerb}容器失败`);
        return;
      }
      const nextContainers = normalizeDockerContainersList(res.data?.containers);
      if (nextContainers) {
        containersRevisionRef.current += 1;
        setContainers(nextContainers);
        const validIds = new Set(nextContainers.map((c) => c.id));
        setSelectedIds((prev) => prev.filter((id) => validIds.has(id)));
      } else {
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
      }
      setStatusNotice(`已${actionVerb}容器「${container.name}」`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleRecoverPendingUpgrade = async (
    tx: DockerPendingContainerUpgradeItem,
    action: 'rollback' | 'finalize',
  ) => {
    const label = action === 'rollback' ? '回滚到旧容器' : '确认保留新容器并清理备份';
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(`${label}（${tx.containerName}）`));
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{
        ok?: boolean;
        pendingContainerUpgrades?: unknown[];
      }>(ctx, '/api/containers/upgrade/recover', {
        transactionId: tx.transactionId,
        action,
        ...(action === 'finalize' && unexpectedRecoveryState(tx) ? { confirmedState: tx.newContainerState } : {}),
      });
      if (!res.ok || !res.data) {
        setStatusNotice(res.error || `${label}失败`);
        return;
      }
      if (Array.isArray(res.data.pendingContainerUpgrades)) {
        setPendingContainerUpgrades(
          normalizeDockerPendingContainerUpgrades(res.data.pendingContainerUpgrades),
        );
      } else {
        setPendingContainerUpgrades(previous => previous.filter(item => item.transactionId !== tx.transactionId));
      }
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(
        action === 'rollback'
          ? `已将容器「${tx.containerName}」恢复为升级前备份容器并清理中断记录（旧镜像与卷数据均保留）`
          : `已确认保留容器「${tx.containerName}」新版本并清理旧备份容器（旧镜像仍保留）`,
      );
    } finally {
      setMutationBusy(false);
    }
  };

  const displayedContainers = useMemo(
    () =>
      containerStackFilter
        ? containers.filter((c) => c.composeProject === containerStackFilter)
        : containers,
    [containers, containerStackFilter],
  );

  const visibleSelectedIds = useMemo(
    () => filterSelectedContainerIds(selectedIds, containers, containerStackFilter),
    [selectedIds, containers, containerStackFilter],
  );

  useEffect(() => {
    setSelectedIds((prev) => {
      const next = filterSelectedContainerIds(prev, containers, containerStackFilter);
      return next.length === prev.length ? prev : next;
    });
  }, [containers, containerStackFilter]);

  const applyComposeStackNameFill = useCallback((stackName: string) => {
    setComposeStackName(stackName);
    setStatusNotice(`已仅填入编排栈名「${stackName}」（当前 YAML 内容未变动，不会自动读取已有配置）`);
    if (typeof document !== 'undefined') {
      const inputEl = document.getElementById('docker-compose-stack-name-input');
      if (inputEl instanceof HTMLInputElement) {
        inputEl.focus();
        inputEl.scrollIntoView({ behavior: 'smooth', block: 'center' });
      }
    }
  }, [setStatusNotice]);

  const handleRequestComposeStackNameFill = useCallback(
    (stackName: string) => {
      if (shouldConfirmComposeStackNameSwitch(composeStackName, stackName, composeYaml)) {
        setPendingStackNameFill(stackName);
        return;
      }
      applyComposeStackNameFill(stackName);
    },
    [applyComposeStackNameFill, composeStackName, composeYaml],
  );

  const handleBatchContainerAction = async (action: 'start' | 'stop' | 'restart') => {
    const targetIds = visibleSelectedIds;
    if (targetIds.length === 0) {
      return;
    }
    if (displayedContainers.some((c) => targetIds.includes(c.id) && c.state === 'paused')) {
      setStatusNotice('所选容器已暂停，请在 Docker 中恢复后再操作');
      return;
    }
    const label = action === 'start' ? '批量启动' : action === 'stop' ? '批量停止' : '批量重启';
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(`${label}容器`));
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{ ok?: boolean; containers?: unknown[] }>(
        ctx,
        '/api/containers/action',
        {
          ids: targetIds,
          action,
        },
      );
      if (!res.ok) {
        if (action === 'restart' && res.errorCode === 'PROTECTED_CONTAINER_CONFIRM_REQUIRED') {
          const protectedItem = displayedContainers.find(
            (c) =>
              targetIds.includes(c.id) &&
              (Boolean(c.protectedSystem) || isProtectedDockerContainer(c.name)),
          );
          if (protectedItem) {
            handleOpenProtectedRestartModal(protectedItem);
            return;
          }
        }
        setStatusNotice(res.error || `${label}失败`);
        return;
      }
      setSelectedIds([]);
      const nextContainers = normalizeDockerContainersList(res.data?.containers);
      if (nextContainers) {
        containersRevisionRef.current += 1;
        setContainers(nextContainers);
      } else {
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
      }
      setStatusNotice(`已完成${label}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handlePullImage = async (imageRef: string): Promise<boolean> => {
    const trimmed = imageRef.trim();
    if (!trimmed) {
      return false;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(`拉取镜像 ${trimmed}`));
      return false;
    }
    setMutationBusy(true);
    setStatusNotice(`正在拉取镜像 ${trimmed}…`);
    try {
      const res = await workbenchApiPost<
        Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          operationId?: string;
          operationStatus?: string;
          pulledImage?: string;
        }
      >(ctx, '/api/images/pull', { image: trimmed, waitTimeoutSec: 0.4 });
      if (!res.ok || !res.data) {
        const conflictOp = extractActiveOperationFromPayload(res.data);
        if (conflictOp) {
          recordIncomingOperation(conflictOp);
        } else {
          scheduleNotificationRefresh();
        }
        setStatusNotice(res.error || '拉取镜像失败');
        return false;
      }
      if (res.data.accepted || (res.data.operationId && res.data.operationStatus !== 'succeeded')) {
        const acceptedOp = extractActiveOperationFromPayload(res.data);
        if (acceptedOp) {
          recordIncomingOperation(acceptedOp);
        }
        setStatusNotice(`已转入后台拉取镜像：${trimmed}`);
        return true;
      }
      scheduleNotificationRefresh();
      await fetchLiveImages({ clearNoticeOnSuccess: false });
      setStatusNotice(`已完成镜像拉取：${res.data.pulledImage || trimmed}`);
      return true;
    } finally {
      setMutationBusy(false);
    }
  };
  const handleRemoveImage = async (img: DockerImageItem): Promise<string | null> => {
    const ref = img.tag && img.tag !== '<none>' ? `${img.repository}:${img.tag}` : img.id;
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      const errMsg = formatBackendUnavailableMessage(`删除镜像 ${ref}`);
      setStatusNotice(errMsg);
      return errMsg;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{
        ok?: boolean;
        removedImage?: string;
        images?: unknown[];
      }>(ctx, '/api/images/remove', {
        image: ref,
      });
      if (!res.ok) {
        const errMsg = res.error || '删除镜像失败';
        setStatusNotice(errMsg);
        return errMsg;
      }
      const nextImages = normalizeDockerImagesList(res.data?.images);
      if (nextImages) {
        imagesRevisionRef.current += 1;
        setImages(nextImages);
      } else {
        await fetchLiveImages({ clearNoticeOnSuccess: false });
      }
      setStatusNotice(`已删除镜像：${ref}`);
      return null;
    } finally {
      setMutationBusy(false);
    }
  };

  const formatHostPrivExpiry = (status: DockerHostPrivilegeStatus): string => {
    if (!status.expiresAtMs) {
      return '长期有效（直至手动撤销或清理 state/）';
    }
    try {
      const formatted = new Date(status.expiresAtMs).toLocaleString('zh-CN', { hour12: false });
      return `临时有效期至 ${formatted}`;
    } catch {
      return '临时有效';
    }
  };

  const handleDeployCompose = async (
    opts?: { confirmHostPrivilege?: boolean; stackNameOverride?: string; yamlOverride?: string },
  ) => {
    const resolvedStack = (opts?.stackNameOverride ?? inferStackName()).trim().toLowerCase();
    const targetYaml = opts?.yamlOverride ?? composeYaml;
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(
        formatBackendUnavailableMessage(`验证并部署 Compose 编排栈 ${resolvedStack || ''}`),
      );
      return;
    }
    if (!resolvedStack || !targetYaml.trim()) {
      setStatusNotice('请填写 Compose 编排栈名称（小写字母/数字/连字符）与 YAML 内容');
      return;
    }
    setMutationBusy(true);
    setStatusNotice(`正在校验并部署 Compose 栈 ${resolvedStack}…`);
    try {
      const res = await workbenchApiPost<
        Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          operationId?: string;
          operationStatus?: string;
        }
      >(ctx, '/api/compose/up', {
        stackName: resolvedStack,
        yaml: targetYaml,
        confirmHostPrivilege: Boolean(opts?.confirmHostPrivilege),
        waitTimeoutSec: 0.4,
      });
      if (!res.ok || !res.data) {
        const conflictOp = extractActiveOperationFromPayload(res.data);
        if (conflictOp) {
          recordIncomingOperation(conflictOp);
        } else {
          scheduleNotificationRefresh();
        }
        const confirmPayload = parseHostPrivilegeConfirmPayload(res.data, 'compose_up');
        if (confirmPayload && !opts?.confirmHostPrivilege) {
          setHostPrivConfirm({
            payload: confirmPayload,
            stackName: resolvedStack,
            yaml: targetYaml,
          });
          setStatusNotice('检测到高权限 Compose 能力，请核对风险弹窗并确认后执行');
          return;
        }
        setStatusNotice(res.error || 'Compose 校验或部署失败');
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
        return;
      }
      if (res.data.accepted || (res.data.operationId && res.data.operationStatus !== 'succeeded')) {
        const acceptedOp = extractActiveOperationFromPayload(res.data);
        if (acceptedOp) {
          pendingOpContextRef.current.set(acceptedOp.operationId, {
            kind: 'compose_up',
            stackName: resolvedStack,
            yaml: targetYaml,
            confirmHostPrivilege: Boolean(opts?.confirmHostPrivilege),
          });
          recordIncomingOperation(acceptedOp);
        }
        setStatusNotice(`已转入后台部署 Compose 栈：${resolvedStack}`);
        return;
      }
      scheduleNotificationRefresh();
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(`已验证并部署 Compose 编排栈：${resolvedStack}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleInstallComposeEngine = async (
    sourceMode: 'official' | 'custom',
    opts?: {
      confirmHostPrivilege?: boolean;
      urlOverride?: string;
      shaOverride?: string;
      confirmedShaOverride?: string;
    },
  ) => {
    const defaultVer = composeEngine?.defaultRelease.version || 'v2.40.3';
    const actionLabel =
      sourceMode === 'official'
        ? `安装官方受管 Compose 引擎 (${defaultVer})`
        : '从自定义 HTTPS 镜像源安装受管 Compose 引擎';
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(actionLabel));
      return;
    }
    const trimmedUrl = (opts?.urlOverride ?? composeCustomUrl).trim();
    const trimmedSha = (opts?.shaOverride ?? composeCustomSha256).trim();
    const trimmedConfirmedSha = (opts?.confirmedShaOverride ?? '').trim();
    if (sourceMode === 'custom' && !trimmedUrl.toLowerCase().startsWith('https://')) {
      setStatusNotice('自定义下载源必须以 https:// 开头');
      return;
    }
    const maybeOpenConfirmModal = (rawPayload: unknown): boolean => {
      const confirmPayload = parseHostPrivilegeConfirmPayload(rawPayload, 'compose_engine_install');
      if (!confirmPayload || sourceMode !== 'custom') {
        return false;
      }
      setHostPrivConfirm({
        payload: confirmPayload,
        customUrl: trimmedUrl,
        customSha256: trimmedSha,
      });
      setStatusNotice(
        opts?.confirmHostPrivilege
          ? '重新下载的自定义 Compose 二进制摘要与此前确认值不一致，请核对最新摘要后重新确认'
          : '自定义 Compose 二进制不属于官方可信摘要，请核对弹窗详情并确认后继续',
      );
      return true;
    };
    setMutationBusy(true);
    setStatusNotice(
      sourceMode === 'official'
        ? `正在请求自动选源安装 Compose ${defaultVer}…`
        : '正在请求从指定 HTTPS 地址安装 Compose…',
    );
    try {
      const res = await workbenchApiPost<
        Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          operationId?: string;
          operationStatus?: string;
          composeEngine?: unknown;
        }
      >(ctx, '/api/compose/engine/install', {
        sourceMode,
        url: sourceMode === 'custom' ? trimmedUrl : '',
        sha256: sourceMode === 'custom' ? trimmedSha : '',
        confirmedSha256: sourceMode === 'custom' ? trimmedConfirmedSha : '',
        confirmHostPrivilege: Boolean(opts?.confirmHostPrivilege),
        waitTimeoutSec: 0.4,
      });
      if (!res.ok || !res.data) {
        const conflictOp = extractActiveOperationFromPayload(res.data);
        if (conflictOp) {
          recordIncomingOperation(conflictOp);
        } else {
          scheduleNotificationRefresh();
        }
        if (maybeOpenConfirmModal(res.data)) {
          return;
        }
        setStatusNotice(res.error || '受管 Compose 引擎安装失败');
        return;
      }
      if (res.data.accepted || (res.data.operationId && res.data.operationStatus !== 'succeeded')) {
        const acceptedOp = extractActiveOperationFromPayload(res.data);
        if (acceptedOp) {
          pendingOpContextRef.current.set(acceptedOp.operationId, {
            kind: 'compose_engine_install',
            customUrl: trimmedUrl,
            customSha256: trimmedSha,
            confirmedSha256: trimmedConfirmedSha,
            confirmHostPrivilege: Boolean(opts?.confirmHostPrivilege),
          });
          recordIncomingOperation(acceptedOp);
        }
        setStatusNotice(
          sourceMode === 'official'
            ? `受管 Compose (${defaultVer}) 安装已转入后台执行，可随时查看进度`
            : '自定义 Compose 引擎安装已转入后台执行，可随时查看进度',
        );
        return;
      } else {
        const nextEng = res.data.composeEngine
          ? normalizeDockerComposeEnginePayload(res.data.composeEngine)
          : null;
        if (nextEng) {
          composeEngineRevisionRef.current += 1;
          setComposeEngine(nextEng);
        } else {
          await fetchLiveComposeEngine({ clearNoticeOnSuccess: false });
        }
      }
      scheduleNotificationRefresh();
      setComposeCustomOpen(false);
      setStatusNotice(
        sourceMode === 'official'
          ? `已完成受管 Compose 引擎 (${defaultVer}) 在线安装与校验`
          : '已从自定义 HTTPS 镜像源完成受管 Compose 引擎安装与摘要核验',
      );
    } finally {
      setMutationBusy(false);
    }
  };

  const handleConfirmHostPrivilegeSubmit = async () => {
    const current = hostPrivConfirm;
    if (!current) {
      return;
    }
    setHostPrivConfirm(null);
    if (current.payload.actionKind === 'compose_engine_install') {
      const isRecorded = current.payload.digestTrustSource === 'host_privileged_recorded_sha256';
      await handleInstallComposeEngine('custom', {
        confirmHostPrivilege: true,
        urlOverride: current.customUrl || current.payload.url,
        shaOverride: isRecorded ? '' : (current.customSha256 || current.payload.requestedSha256 || ''),
        confirmedShaOverride: isRecorded ? (current.payload.actualSha256 || '') : '',
      });
      return;
    }
    await handleDeployCompose({
      confirmHostPrivilege: true,
      stackNameOverride: current.stackName ?? current.payload.stackName,
      yamlOverride: current.yaml,
    });
  };

  const handleUninstallComposeEngine = async (): Promise<string | null> => {
    const actionLabel = '卸载受管 Compose 引擎';
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      const errMsg = formatBackendUnavailableMessage(actionLabel);
      setStatusNotice(errMsg);
      return errMsg;
    }
    setMutationBusy(true);
    setStatusNotice('正在卸载受管 Compose 引擎二进制（既有编排栈与 YAML 将完整保留）…');
    try {
      const res = await workbenchApiPost<{ ok?: boolean; composeEngine?: unknown }>(
        ctx,
        '/api/compose/engine/uninstall',
        {},
      );
      if (!res.ok || !res.data) {
        const errMsg = res.error || '卸载受管 Compose 引擎失败';
        setStatusNotice(errMsg);
        return errMsg;
      }
      const nextEng = res.data.composeEngine
        ? normalizeDockerComposeEnginePayload(res.data.composeEngine)
        : null;
      if (nextEng) {
        composeEngineRevisionRef.current += 1;
        setComposeEngine(nextEng);
      } else {
        await fetchLiveComposeEngine({ clearNoticeOnSuccess: false });
      }
      setStatusNotice(`已卸载受管 Compose 引擎（所有 Compose 编排栈与 YAML 定义均已保留）`);
      return null;
    } finally {
      setMutationBusy(false);
    }
  };

  return (
    <div className="hg-workbench-stack" data-testid="docker-workbench">
      {/* Top Summary Bento */}
      <section className="hg-dm-bento-grid" data-testid="docker-bento-summary">
        <article className="hg-dm-metric-card">
          <div className="hg-dm-card-head">
            <span className="hg-dm-card-label">运行中容器</span>
            <span className="hg-dm-card-icon">
              <HyperGlassIcon name="docker-box" size={17} />
            </span>
          </div>
          <div className="hg-dm-card-value hg-tabular-nums" data-testid="docker-bento-containers-val">
            {liveSnapshotLoaded
              ? `${containers.filter((c) => c.state === 'running').length} / ${containers.length}`
              : '未获取'}
          </div>
          <div className="hg-dm-card-sub">
            {liveSnapshotLoaded
              ? '受保护核心容器 miot_central 禁停保护已启用'
              : '尚未获取守护进程容器快照'}
          </div>
        </article>

        <article className="hg-dm-metric-card">
          <div className="hg-dm-card-head">
            <span className="hg-dm-card-label">本地镜像层</span>
            <span className="hg-dm-card-icon">
              <HyperGlassIcon name="image-layers" size={17} />
            </span>
          </div>
          <div className="hg-dm-card-value hg-tabular-nums" data-testid="docker-bento-images-val">
            {liveSnapshotLoaded ? `${images.length} 个` : '未获取'}
          </div>
          <div className="hg-dm-card-sub">
            {liveSnapshotLoaded
              ? `已同步真实镜像快照 · ${images.filter((i) => i.inUse).length} 个使用中`
              : '尚未获取本地镜像层快照'}
          </div>
        </article>

        <article className="hg-dm-metric-card">
          <div className="hg-dm-card-head">
            <span className="hg-dm-card-label">Compose 编排与网络</span>
            <span className="hg-dm-card-icon">
              <HyperGlassIcon name="compose-topology" size={17} />
            </span>
          </div>
          <div className="hg-dm-card-value hg-tabular-nums" data-testid="docker-bento-compose-val">
            {liveSnapshotLoaded
              ? `${composeStacks.length} 栈 · ${networks.length} 网络${
                  unconfirmedComposeDeployments.length > 0
                    ? ` · ${unconfirmedComposeDeployments.length} 待确认`
                    : ''
                }`
              : '未获取'}
          </div>
          <div className="hg-dm-card-sub">
            {liveSnapshotLoaded
              ? (() => {
                  const stackSummary =
                    composeStacks.length > 0
                      ? `已部署栈：${composeStacks
                          .map((s) => `${s.name}${s.pendingUpdate ? '（有待确认更新）' : ''}`)
                          .join('、')}`
                      : '当前尚未通过本面板部署 Compose 栈';
                  if (unconfirmedComposeDeployments.length === 0) {
                    return stackSummary;
                  }
                  const unconfirmedText = unconfirmedComposeDeployments
                    .map((u) => `${u.name}（${u.kind === 'update' ? '更新待确认' : '新建待确认'}）`)
                    .join('、');
                  return `${stackSummary} · 待核对部署：${unconfirmedText}`;
                })()
              : '尚未连接 Docker 守护进程接口'}
          </div>
        </article>
      </section>

      {hostPrivilege &&
      (hostPrivilege.state === 'PENDING' || hostPrivilege.state === 'ENABLED') ? (
        <div
          ref={hostPrivBannerRef}
          tabIndex={-1}
          className={
            hostPrivilege.state === 'ENABLED'
              ? 'hg-modal-danger-box'
              : `hg-modal-warn-box${hostPrivBannerHighlighted ? ' is-attention-highlight' : ''}`
          }
          role="status"
          data-testid="docker-host-privilege-banner"
        >
          <div className="hg-wb-toolbar">
            <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
              <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8 }}>
                <span
                  className={`hg-dm-status-pill ${
                    hostPrivilege.state === 'ENABLED' ? 'hg-pill-danger' : 'hg-pill-warn'
                  }`}
                >
                  {hostPrivilege.state === 'ENABLED'
                    ? '宿主级权限模式已开启'
                    : '等待 root SSH 带外授权'}
                </span>
                {hostPrivilege.state === 'PENDING' ? (
                  <span>
                    授权验证码：
                    <code
                      className="hg-tabular-nums hg-host-priv-code-chip"
                      data-testid="docker-host-privilege-pending-code"
                    >
                      {hostPrivilege.pendingCode}
                    </code>
                    <span
                      className="hg-tabular-nums"
                      data-testid="docker-host-privilege-pending-countdown"
                    >
                      {hostPrivPendingRemainingSec > 0
                        ? ` · 剩余有效期 ${hostPrivPendingRemainingSec} 秒`
                        : hostPrivSyncUiMode === 'expiry' || hostPrivSyncUiMode === 'manual'
                          ? ' · 授权码已到期，正在同步状态…'
                          : ' · 授权码可能已过期，请刷新状态或重新申请'}
                    </span>
                  </span>
                ) : (
                  <span>
                    已通过 root SSH 批准开启
                    {` · ${formatHostPrivExpiry(hostPrivilege)}`}
                  </span>
                )}
              </div>
              {hostPrivilege.state === 'PENDING' ? (
                <div style={{ fontSize: 12.5 }}>
                  请在 NAS 的 root SSH 终端执行：
                  <code className="hg-tabular-nums hg-host-priv-cmd-code">
                    {hostPrivilege.sshApproveCommand}
                  </code>
                </div>
              ) : (
                <div style={{ fontSize: 12.5 }}>
                  关闭宿主级权限仅阻止后续高权限编排与非官方 Compose 引擎运行，不会自动停止或移除既有容器；/data/docker、/nas/pool0/*/bak 与 miot_central 始终受系统保护。
                </div>
              )}
            </div>
            <div className="hg-wb-actions">
              {hostPrivilege.state === 'PENDING' ? (
                <>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    disabled={mutationBusy}
                    onClick={() =>
                      void handleCopySshCommand(hostPrivilege.sshApproveCommand, 'root SSH 授权命令')
                    }
                    data-testid="docker-host-privilege-copy-cmd-btn"
                  >
                    <span>复制 SSH 命令</span>
                  </button>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    disabled={hostPrivSyncUiMode === 'manual' || refreshingOverview || mutationBusy}
                    onClick={() => void fetchHostPrivilegeStatus({ reason: 'manual' })}
                    data-testid="docker-host-privilege-refresh-btn"
                  >
                    <span>{hostPrivSyncUiMode === 'manual' ? '刷新中…' : '刷新状态'}</span>
                  </button>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    disabled={mutationBusy}
                    onClick={() => void handleCancelPendingHostPrivilege()}
                    data-testid="docker-host-privilege-cancel-btn"
                  >
                    <span>取消申请</span>
                  </button>
                </>
              ) : (
                <button
                  id="docker-host-privilege-revoke-btn"
                  type="button"
                  className="hg-btn hg-btn-sm hg-btn-danger"
                  disabled={mutationBusy}
                  onClick={() =>
                    void handleOpenHostPrivilegeRevokeModal('docker-host-privilege-revoke-btn')
                  }
                  data-testid="docker-host-privilege-revoke-btn"
                >
                  <span>关闭并恢复普通模式</span>
                </button>
              )}
            </div>
          </div>
        </div>
      ) : null}

      {pendingContainerUpgrades.length > 0 ? (
        <div
          className="hg-modal-danger-box hg-workbench-stack"
          style={{ gap: 10 }}
          role="status"
          data-testid="docker-pending-upgrades-banner"
        >
          <div>
            <strong>检测到未完成的容器升级事务（服务中断遗留，未擅自自动回滚）：</strong>
          </div>
          {pendingContainerUpgrades.map((tx) => (
            <div key={tx.transactionId} className="hg-wb-toolbar" style={{ gap: 8 }}>
              <div className="hg-tabular-nums" style={{ flex: '1 1 260px', fontSize: 12.5 }}>
                <div>
                  <strong>{tx.containerName}</strong>（阶段：{tx.stage}）
                </div>
                <div>
                  镜像变更：{tx.originalImage || '--'} → {tx.targetImage || '--'}
                </div>
                <div>
                  {tx.inspectUnknown ? '暂时无法确认容器状态，请刷新后重试。' : <>
                    备份旧容器 {tx.backupContainerName || '--'}：
                    {tx.backupExists ? '存在' : '缺失'} · 新容器：
                    {tx.newContainerExists ? RECOVERY_STATE_LABELS[tx.newContainerState] || '状态不明' : '不存在'}
                  </>}
                </div>
                {tx.lastError ? <div>上次记录：{tx.lastError}</div> : null}
              </div>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm hg-btn-danger"
                  disabled={mutationBusy || !tx.canRollback}
                  onClick={() => void handleRecoverPendingUpgrade(tx, 'rollback')}
                  data-testid={`docker-recover-rollback-${tx.transactionId}`}
                >
                  <span>回滚到旧容器</span>
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={mutationBusy || !tx.canFinalize}
                  onClick={() => void handleRecoverPendingUpgrade(tx, 'finalize')}
                  data-testid={`docker-recover-finalize-${tx.transactionId}`}
                >
                  <span>{tx.canFinalize && unexpectedRecoveryState(tx)
                    ? `仍保留${RECOVERY_STATE_LABELS[tx.newContainerState]}的新容器，删除旧备份`
                    : '确认保留新容器并清理备份'}</span>
                </button>
              </div>
            </div>
          ))}
        </div>
      ) : null}

      {unconfirmedComposeDeployments.length > 0 ? (
        <div
          className="hg-modal-info-box"
          role="status"
          data-testid="docker-unconfirmed-compose-banner"
        >
          检测到未确认提交的 Compose 编排记录：
          {unconfirmedComposeDeployments
            .map((u) => `${u.name}（${u.kind === 'update' ? '更新待确认' : '新建待确认'}）`)
            .join('、')}
          。请在「Compose 编排」中核对并重新验证提交。
        </div>
      ) : null}

      {/* Main Workbench Panel */}
      <section className="hg-dm-panel">
        <div className="hg-wb-toolbar">
          <SegmentedControl
            role="tablist"
            idPrefix="docker-workbench"
            ariaLabel="Docker 控制台视图切换"
            value={activeTab}
            onChange={(nextId) => {
              const nextTab = nextId as 'containers' | 'images' | 'compose' | 'volumes';
              if (nextTab !== 'containers') {
                setContainerStackFilter(null);
              }
              setActiveTab(nextTab);
            }}
            options={[
              { id: 'containers', label: '容器管理', testId: 'docker-tab-containers' },
              { id: 'images', label: '镜像仓库', testId: 'docker-tab-images' },
              { id: 'compose', label: 'Compose 编排', testId: 'docker-tab-compose' },
              { id: 'volumes', label: '存储卷与网络', testId: 'docker-tab-volumes' },
            ]}
          />

          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, alignItems: 'center' }}>
            <button
              type="button"
              className="hg-btn"
              disabled={refreshingOverview || mutationBusy}
              onClick={() => {
                const scope = resolveDockerTabRefreshScope(activeTab, liveSnapshotLoaded);
                if (scope === 'images') {
                  void fetchLiveImages({ showRefreshSpinner: true });
                } else if (scope === 'topology') {
                  void fetchLiveTopology({ showRefreshSpinner: true, targets: 'both' });
                } else {
                  void fetchLiveOverview();
                }
              }}
              data-testid="docker-refresh-btn"
            >
              <HyperGlassIcon name="refresh" size={14} className={refreshingOverview ? 'hg-spin' : ''} />
              <span>{refreshingOverview ? '正在刷新…' : '刷新状态'}</span>
            </button>

            {activeTab === 'containers' && visibleSelectedIds.length > 0 ? (
              <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={mutationBusy}
                  onClick={() => void handleBatchContainerAction('start')}
                >
                  启动所选 ({visibleSelectedIds.length})
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={mutationBusy}
                  onClick={() => void handleBatchContainerAction('stop')}
                >
                  停止所选
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={mutationBusy}
                  onClick={() => void handleBatchContainerAction('restart')}
                >
                  重启所选
                </button>
              </div>
            ) : null}

            {activeTab === 'images' ? (
              <AdaptivePicker
                label="镜像排序方式"
                sheetTitle="选择镜像排序方式"
                variant="wheel"
                options={DOCKER_IMAGE_SORT_OPTIONS}
                value={imageSort}
                onChange={setImageSort}
                testId="docker-image-sort-picker"
              />
            ) : null}
          </div>
        </div>

        {/* Tab 1: Containers */}
        <div
          className="hg-dm-docker-list"
          role="tabpanel"
          id={segmentedPanelId('docker-workbench', 'containers')}
          aria-labelledby={segmentedTabId('docker-workbench', 'containers')}
          hidden={activeTab !== 'containers'}
          data-testid={activeTab === 'containers' ? 'docker-containers-list' : undefined}
        >
          {activeTab === 'containers' ? (
            <ContainersTab
              containers={displayedContainers}
              containerStackFilter={containerStackFilter}
              onClearStackFilter={() => setContainerStackFilter(null)}
              liveSnapshotLoaded={liveSnapshotLoaded}
              selectedIds={selectedIds}
              mutationBusy={mutationBusy}
              hasActivePullOrComposeOp={Boolean(activePullOrComposeOp)}
              onToggleSelectContainer={toggleSelectContainer}
              onOpenLogs={handleOpenLogsModal}
              onToggleContainerState={(container) => void handleToggleContainerState(container)}
              onOpenProtectedRestart={handleOpenProtectedRestartModal}
              onOpenUpgrade={handleOpenUpgradeModal}
              onOpenRemoveContainer={handleOpenRemoveContainerModal}
              onRestartPolicyChange={(id, next) => void handleRestartPolicyChange(id, next)}
            />
          ) : null}
        </div>

        {/* Tab 2: Images */}
        <div
          className="hg-workbench-stack"
          role="tabpanel"
          id={segmentedPanelId('docker-workbench', 'images')}
          aria-labelledby={segmentedTabId('docker-workbench', 'images')}
          hidden={activeTab !== 'images'}
          data-testid={activeTab === 'images' ? 'docker-images-view' : undefined}
        >
          {activeTab === 'images' ? (
            <ImagesTab
              sortedImages={sortedImages}
              liveSnapshotLoaded={liveSnapshotLoaded}
              mutationBusy={mutationBusy}
              activePullOrComposeKind={activePullOrComposeOp?.kind ?? null}
              onPullImage={handlePullImage}
              onRequestRemoveImage={(img, imageRowKey) => {
                const ref =
                  img.tag && img.tag !== '<none>' ? `${img.repository}:${img.tag}` : img.id;
                confirmAction.requestConfirm({
                  modalId: 'docker-confirm-remove-image-modal',
                  title: '删除 Docker 镜像',
                  subtitle: `${ref} · ${img.sizeText}`,
                  warning:
                    '删除后将从本机 Docker 镜像库移除该未使用镜像，后续如需再次创建容器需要重新拉取；既有容器与持久化数据卷不受影响。',
                  confirmLabel: '确认删除镜像',
                  busyLabel: '正在删除镜像…',
                  triggerElementId: `docker-image-remove-btn-${imageRowKey}`,
                  onConfirm: () => handleRemoveImage(img),
                });
              }}
            />
          ) : null}
        </div>

        {/* Tab 3: Compose */}
        <div
          className="hg-workbench-stack"
          role="tabpanel"
          id={segmentedPanelId('docker-workbench', 'compose')}
          aria-labelledby={segmentedTabId('docker-workbench', 'compose')}
          hidden={activeTab !== 'compose'}
          data-testid={activeTab === 'compose' ? 'docker-compose-view' : undefined}
        >
          {activeTab === 'compose' ? (
            <ComposeTab
              hostPrivilege={hostPrivilege}
              hostPrivPanelOpen={hostPrivPanelOpen}
              onToggleHostPrivPanel={() => setHostPrivPanelOpen((prev) => !prev)}
              onOpenHostPrivilegeRevokeModal={(triggerId) =>
                void handleOpenHostPrivilegeRevokeModal(triggerId)
              }
              onCopySshCommand={(cmd, label) => void handleCopySshCommand(cmd, label)}
              onCancelPendingHostPrivilege={() => void handleCancelPendingHostPrivilege()}
              onOpenHostPrivilegeRequestModal={() => void handleOpenHostPrivilegeRequestModal()}
              liveSnapshotLoaded={liveSnapshotLoaded}
              composeEngine={composeEngine}
              composeEnginePanelExpanded={composeEnginePanelExpanded}
              onToggleComposeEnginePanelExpanded={() =>
                setComposeEnginePanelExpanded((prev) => !prev)
              }
              refreshingComposeEngine={refreshingComposeEngine}
              hasActiveComposeEngineOp={Boolean(activeComposeEngineOp)}
              activePullOrComposeKind={activePullOrComposeOp?.kind ?? null}
              mutationBusy={mutationBusy}
              composeCustomOpen={composeCustomOpen}
              onToggleComposeCustomOpen={() => setComposeCustomOpen((prev) => !prev)}
              composeCustomUrl={composeCustomUrl}
              onChangeComposeCustomUrl={setComposeCustomUrl}
              composeCustomSha256={composeCustomSha256}
              onChangeComposeCustomSha256={setComposeCustomSha256}
              onRefreshComposeEngine={() =>
                void fetchLiveComposeEngine({ showSpinner: true, forceRefresh: true })
              }
              onInstallComposeEngine={(mode) => void handleInstallComposeEngine(mode)}
              onRequestUninstallComposeEngine={() => {
                confirmAction.requestConfirm({
                  modalId: 'docker-confirm-uninstall-compose-modal',
                  title: '卸载受管 Compose 引擎',
                  subtitle: composeEngine?.version
                    ? `Docker Compose ${composeEngine.version}`
                    : '受管 Docker Compose 引擎',
                  warning:
                    '卸载后将移除插件托管的 Docker Compose 引擎二进制，未安装系统级引擎前将无法执行编排栈部署与重建；既有编排栈配置、YAML 文件与运行中的容器会完整保留。',
                  confirmLabel: '确认卸载引擎',
                  busyLabel: '正在卸载引擎…',
                  triggerElementId: 'docker-compose-engine-uninstall-btn',
                  onConfirm: () => handleUninstallComposeEngine(),
                });
              }}
              composeStackName={composeStackName}
              onChangeComposeStackName={setComposeStackName}
              composeYaml={composeYaml}
              onChangeComposeYaml={setComposeYaml}
              composeStacks={composeStacks}
              unconfirmedComposeDeployments={unconfirmedComposeDeployments}
              containers={containers}
              onRequestComposeStackNameFill={handleRequestComposeStackNameFill}
              onInspectComposeStackContainers={(stackName) => {
                setContainerStackFilter(stackName);
                setSelectedIds((prev) =>
                  filterSelectedContainerIds(prev, containers, stackName),
                );
                setActiveTab('containers');
              }}
              onDeployCompose={() => void handleDeployCompose()}
            />
          ) : null}
        </div>

        {/* Tab 4: Volumes & Networks */}
        <div
          className="hg-wb-grid-2"
          role="tabpanel"
          id={segmentedPanelId('docker-workbench', 'volumes')}
          aria-labelledby={segmentedTabId('docker-workbench', 'volumes')}
          hidden={activeTab !== 'volumes'}
          data-testid={activeTab === 'volumes' ? 'docker-volumes-view' : undefined}
        >
          {activeTab === 'volumes' ? (
            <VolumesTab
              volumes={volumes}
              networks={networks}
              liveSnapshotLoaded={liveSnapshotLoaded}
              mutationBusy={mutationBusy}
              onOpenCreateVolume={handleOpenCreateVolumeModal}
              onOpenCreateNetwork={handleOpenCreateNetworkModal}
              onOpenRemoveTopology={handleOpenRemoveTopologyModal}
            />
          ) : null}
        </div>
      </section>

      <ContainerLogsModal controller={logsModal} />

      <ContainerActionModals
        containers={containers}
        mutationBusy={mutationBusy}
        removeContainerTarget={containerModals.removeContainerTarget}
        removeContainerError={containerModals.removeContainerError}
        onCloseRemoveContainerModal={containerModals.handleCloseRemoveContainerModal}
        onConfirmRemoveContainer={() => void containerModals.handleConfirmRemoveContainer()}
        protectedRestartTarget={containerModals.protectedRestartTarget}
        protectedRestartChecked={containerModals.protectedRestartChecked}
        protectedRestartError={containerModals.protectedRestartError}
        onChangeProtectedRestartChecked={(checked) => {
          containerModals.setProtectedRestartChecked(checked);
          if (checked) {
            containerModals.setProtectedRestartError(null);
          }
        }}
        onCloseProtectedRestartModal={containerModals.handleCloseProtectedRestartModal}
        onConfirmProtectedRestart={() => void containerModals.handleConfirmProtectedRestart()}
        upgradeTarget={containerModals.upgradeTarget}
        upgradeImageInput={containerModals.upgradeImageInput}
        upgradeForceRecreate={containerModals.upgradeForceRecreate}
        upgradeModalError={containerModals.upgradeModalError}
        upgradeHighRiskConfirm={containerModals.upgradeHighRiskConfirm}
        upgradeHighRiskChecked={containerModals.upgradeHighRiskChecked}
        onChangeUpgradeImageInput={(value) => {
          containerModals.setUpgradeImageInput(value);
          if (containerModals.upgradeModalError) {
            containerModals.setUpgradeModalError(null);
          }
        }}
        onChangeUpgradeForceRecreate={containerModals.setUpgradeForceRecreate}
        onChangeUpgradeHighRiskChecked={containerModals.setUpgradeHighRiskChecked}
        onCloseUpgradeModal={containerModals.handleCloseUpgradeModal}
        onSubmitContainerUpgrade={() => void containerModals.handleSubmitContainerUpgrade()}
      />

      <HostPrivilegeModals
        requestModal={hostPriv.hostPrivRequestModal}
        revokeModal={hostPriv.hostPrivRevokeModal}
        confirmState={hostPriv.hostPrivConfirm}
        composeCustomUrl={composeCustomUrl}
        mutationBusy={mutationBusy}
        onCloseRequestModal={hostPriv.handleCloseHostPrivRequestModal}
        onRequestCheckboxChange={(checked) => void hostPriv.handleHostPrivRequestCheckboxChange(checked)}
        onSubmitRequest={() => void hostPriv.handleSubmitHostPrivilegeRequest()}
        onCloseRevokeModal={hostPriv.handleCloseHostPrivRevokeModal}
        onSubmitRevoke={() => void hostPriv.handleSubmitHostPrivilegeRevoke()}
        onCloseConfirmModal={hostPriv.handleCloseHostPrivConfirmModal}
        onConfirmHostPrivilegeSubmit={() => void handleConfirmHostPrivilegeSubmit()}
      />

      <TopologyModals
        mutationBusy={mutationBusy}
        createVolumeModalOpen={topologyModals.createVolumeModalOpen}
        newVolumeName={topologyModals.newVolumeName}
        onChangeNewVolumeName={(value) => {
          topologyModals.setNewVolumeName(value);
          if (topologyModals.volumeModalError) {
            topologyModals.setVolumeModalError(null);
          }
        }}
        volumeModalError={topologyModals.volumeModalError}
        onCloseCreateVolumeModal={topologyModals.handleCloseCreateVolumeModal}
        onCreateVolume={() => void topologyModals.handleCreateVolume()}
        createNetworkModalOpen={topologyModals.createNetworkModalOpen}
        newNetworkName={topologyModals.newNetworkName}
        onChangeNewNetworkName={(value) => {
          topologyModals.setNewNetworkName(value);
          if (topologyModals.networkModalError) {
            topologyModals.setNetworkModalError(null);
          }
        }}
        newNetworkSubnet={topologyModals.newNetworkSubnet}
        onChangeNewNetworkSubnet={(value) => {
          topologyModals.setNewNetworkSubnet(value);
          if (topologyModals.networkModalError) {
            topologyModals.setNetworkModalError(null);
          }
        }}
        newNetworkGateway={topologyModals.newNetworkGateway}
        onChangeNewNetworkGateway={(value) => {
          topologyModals.setNewNetworkGateway(value);
          if (topologyModals.networkModalError) {
            topologyModals.setNetworkModalError(null);
          }
        }}
        newNetworkInternal={topologyModals.newNetworkInternal}
        onChangeNewNetworkInternal={topologyModals.setNewNetworkInternal}
        networkModalError={topologyModals.networkModalError}
        onCloseCreateNetworkModal={topologyModals.handleCloseCreateNetworkModal}
        onCreateNetwork={() => void topologyModals.handleCreateNetwork()}
        removeTopologyTarget={topologyModals.removeTopologyTarget}
        removeTopologyError={topologyModals.removeTopologyError}
        onCloseRemoveTopologyModal={topologyModals.handleCloseRemoveTopologyModal}
        onConfirmRemoveTopology={() => void topologyModals.handleConfirmRemoveTopology()}
      />

      <ConfirmActionModal {...confirmAction.modalProps} />

      {/* Compose Stack Name Switch Confirmation Modal */}
      <HyperGlassModal
        isOpen={pendingStackNameFill !== null}
        modalId="docker-compose-stack-name-switch-modal"
        title="确认仅切换编排栈名称"
        subtitle="该操作只会修改栈名输入框，不会读取已有栈的 YAML 配置"
        backdropTestId="docker-compose-stack-name-switch-modal"
        dialogTestId="docker-compose-stack-name-switch-dialog"
        closeAriaLabel="关闭切换编排栈名称确认弹窗"
        onClose={() => setPendingStackNameFill(null)}
        footer={({ onRequestClose }) => (
          <>
            <button type="button" className="hg-btn" onClick={onRequestClose}>
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              onClick={() => {
                if (pendingStackNameFill) {
                  applyComposeStackNameFill(pendingStackNameFill);
                }
                setPendingStackNameFill(null);
              }}
              data-testid="docker-compose-stack-name-switch-confirm-btn"
            >
              确认仅填入栈名
            </button>
          </>
        )}
      >
        {pendingStackNameFill ? (
          <div className="hg-workbench-stack" style={{ gap: 12 }}>
            <div className="hg-modal-info-box">
              <div>
                编辑器中当前存在未提交的 YAML 草稿
                {composeStackName.trim()
                  ? `（原目标栈名：「${composeStackName.trim()}」）`
                  : '（尚未指定目标栈名）'}
                。
              </div>
              <div style={{ marginTop: 6 }}>
                继续后仅会将栈名改为「<strong>{pendingStackNameFill}</strong>」，
                <strong>不会</strong>载入该栈现有的 <code>docker-compose.yml</code>，当前 YAML 草稿会原样保留。请确认是否继续，避免误将当前草稿部署到新目标栈。
              </div>
            </div>
          </div>
        ) : null}
      </HyperGlassModal>
    </div>
  );
};
