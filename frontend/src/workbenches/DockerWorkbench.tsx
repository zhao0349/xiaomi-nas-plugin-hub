import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AdaptivePicker } from '../components/AdaptivePicker';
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
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../lib/workbenchClient';
import {
  DOCKER_IMAGE_SORT_OPTIONS,
  DOCKER_RESTART_POLICY_OPTIONS,
  HOST_PRIVILEGE_REVOKE_COUNTDOWN_SEC,
  HOST_PRIVILEGE_REQUEST_COUNTDOWN_SEC,
  buildDockerNetworkRemovePayload,
  buildHostPrivilegeChallengeTriplet,
  canSubmitHostPrivilegeRequest,
  canSubmitHostPrivilegeRevoke,
  computeChallengeRemainingSec,
  type DockerContainerItem,
  type DockerImageItem,
  type DockerImageSortOrder,
  type DockerNetworkItem,
  type DockerRestartPolicy,
  type DockerVolumeItem,
  formatWorkbenchMutationFeedback,
  isHostPrivilegeChallengeInvalidatedError,
  isHostPrivilegeStateConflict,
  isProtectedDockerContainer,
  normalizeDockerComposeEnginePayload,
  normalizeDockerHostPrivilegeChallenge,
  normalizeDockerHostPrivilegePayload,
  normalizeDockerNetworksPayload,
  normalizeDockerOverviewPayload,
  normalizeDockerVolumesPayload,
  parseHostPrivilegeConfirmPayload,
  resolveDockerContainersEmptyState,
  sortDockerImages,
  validateDockerNetworkCreateInput,
  validateDockerVolumeCreateName,
  type DockerComposeDigestTrustSource,
  type DockerComposeEngineStatus,
  type DockerComposeStackItem,
  type DockerHostPrivilegeChallenge,
  type DockerHostPrivilegeConfirmPayload,
  type DockerHostPrivilegeStatus,
  type DockerUnconfirmedComposeDeploymentItem,
  type WorkbenchExecutionMode,
} from '../lib/m5cWorkbenches';

interface HostPrivChallengeModalState {
  open: boolean;
  loading: boolean;
  challenge: DockerHostPrivilegeChallenge | null;
  countdownEndMs: number;
  expireAtMs: number;
  countdownRemainingSec: number;
  expired: boolean;
  invalidated: boolean;
  submitting: boolean;
  error: string | null;
}

interface HostPrivRequestModalState extends HostPrivChallengeModalState {
  checkboxChecked: boolean;
  confirmSending: boolean;
  confirmAcked: boolean;
}

interface HostPrivRevokeModalState extends HostPrivChallengeModalState {
  triggerElementId?: string;
}

function createClosedChallengeModalBase(): HostPrivChallengeModalState {
  return {
    open: false,
    loading: false,
    challenge: null,
    countdownEndMs: 0,
    expireAtMs: 0,
    countdownRemainingSec: 0,
    expired: false,
    invalidated: false,
    submitting: false,
    error: null,
  };
}

function createClosedRequestModalState(): HostPrivRequestModalState {
  return {
    ...createClosedChallengeModalBase(),
    checkboxChecked: false,
    confirmSending: false,
    confirmAcked: false,
  };
}

function createClosedRevokeModalState(): HostPrivRevokeModalState {
  return {
    ...createClosedChallengeModalBase(),
    triggerElementId: undefined,
  };
}

export interface DockerLiveSnapshotSeed {
  containers: DockerContainerItem[];
  images?: DockerImageItem[];
  volumes?: DockerVolumeItem[];
  networks?: DockerNetworkItem[];
  composeStacks?: DockerComposeStackItem[];
  unconfirmedComposeDeployments?: DockerUnconfirmedComposeDeploymentItem[];
  composeEngine?: DockerComposeEngineStatus | null;
  hostPrivilege?: DockerHostPrivilegeStatus | null;
}

export interface DockerWorkbenchProps {
  executionMode?: WorkbenchExecutionMode;
  initialLiveSnapshot?: DockerLiveSnapshotSeed | null;
}

const SEED_CONTAINERS: DockerContainerItem[] = [
  {
    id: 'c-miot-central',
    name: 'miot_central',
    image: 'registry.mi.com/nas/miot-central:2.4.1',
    state: 'running',
    statusText: '运行中 · 已持续 18 天',
    ports: '127.0.0.1:8123->8123/tcp',
    cpuPercent: 1.8,
    memoryText: '148 MB',
    restartPolicy: 'always',
    protectedSystem: true,
  },
  {
    id: 'c-jellyfin',
    name: 'jellyfin-hw',
    image: 'jellyfin/jellyfin:10.9.11',
    state: 'running',
    statusText: '运行中 · 已持续 6 天',
    ports: '0.0.0.0:8096->8096/tcp',
    cpuPercent: 14.2,
    memoryText: '920 MB',
    restartPolicy: 'unless-stopped',
  },
  {
    id: 'c-immich',
    name: 'immich-server',
    image: 'ghcr.io/immich-app/immich-server:release',
    state: 'running',
    statusText: '运行中 · 已持续 4 天',
    ports: '0.0.0.0:2283->3001/tcp',
    cpuPercent: 6.4,
    memoryText: '1.24 GB',
    restartPolicy: 'unless-stopped',
  },
  {
    id: 'c-watchtower',
    name: 'watchtower-once',
    image: 'containrrr/watchtower:latest',
    state: 'exited',
    statusText: '已停止 (Exit 0) · 9 小时前',
    ports: '无端口映射',
    cpuPercent: 0,
    memoryText: '0 MB',
    restartPolicy: 'no',
  },
];

const SEED_IMAGES: DockerImageItem[] = [
  {
    id: 'sha256:9f82a1',
    repository: 'ghcr.io/immich-app/immich-server',
    tag: 'release',
    sizeText: '1.38 GB',
    pulledAtMs: 1762600000000,
    createdAtMs: 1762100000000,
    pulledAtLabel: '2 小时前拉取',
    createdAtLabel: '2026-11-02 创建',
    inUse: true,
  },
  {
    id: 'sha256:7d31b8',
    repository: 'jellyfin/jellyfin',
    tag: '10.9.11',
    sizeText: '1.06 GB',
    pulledAtMs: 1762200000000,
    createdAtMs: 1762400000000,
    pulledAtLabel: '5 天前拉取',
    createdAtLabel: '2026-11-05 创建',
    inUse: true,
  },
  {
    id: 'sha256:3c09e4',
    repository: 'containrrr/watchtower',
    tag: 'latest',
    sizeText: '28.4 MB',
    pulledAtMs: 1761500000000,
    createdAtMs: 1761800000000,
    pulledAtLabel: '14 天前拉取',
    createdAtLabel: '2026-10-28 创建',
    inUse: false,
  },
];

const SEED_VOLUMES: DockerVolumeItem[] = [
  {
    name: 'miot_data',
    driver: 'local',
    mountpoint: '/var/lib/docker/volumes/miot_data/_data',
    scope: 'local',
    createdAt: '2026-10-01T08:00:00Z',
    labels: {},
    inUse: true,
    containers: ['miot_central'],
    protected: true,
    protectedReason: '原厂容器 miot_central 使用此卷',
  },
  {
    name: 'jellyfin_config',
    driver: 'local',
    mountpoint: '/var/lib/docker/volumes/jellyfin_config/_data',
    scope: 'local',
    createdAt: '2026-10-18T12:30:00Z',
    labels: {},
    inUse: true,
    containers: ['jellyfin-hw'],
    protected: false,
    protectedReason: '',
  },
  {
    name: 'immich_pgdata',
    driver: 'local',
    mountpoint: '/var/lib/docker/volumes/immich_pgdata/_data',
    scope: 'local',
    createdAt: '2026-10-20T09:15:00Z',
    labels: {},
    inUse: false,
    containers: [],
    protected: false,
    protectedReason: '',
  },
];

const SEED_NETWORKS: DockerNetworkItem[] = [
  {
    id: 'a'.repeat(64),
    name: 'bridge',
    driver: 'bridge',
    scope: 'local',
    subnet: '172.17.0.0/16',
    gateway: '172.17.0.1',
    internal: false,
    containers: ['jellyfin-hw'],
    inUse: true,
    protected: true,
    protectedReason: 'Docker 或 NAS 系统网络',
  },
  {
    id: 'b'.repeat(64),
    name: 'miot_internal',
    driver: 'bridge',
    scope: 'local',
    subnet: '172.18.0.0/24',
    gateway: '172.18.0.1',
    internal: true,
    containers: ['miot_central'],
    inUse: true,
    protected: true,
    protectedReason: 'Docker 或 NAS 系统网络',
  },
  {
    id: 'c'.repeat(64),
    name: 'media_net',
    driver: 'bridge',
    scope: 'local',
    subnet: '172.28.0.0/16',
    gateway: '172.28.0.1',
    internal: false,
    containers: [],
    inUse: false,
    protected: false,
    protectedReason: '',
  },
];

const DEFAULT_COMPOSE_YAML = `name: media-stack
services:
  jellyfin:
    image: jellyfin/jellyfin:10.9.11
    container_name: jellyfin-hw
    restart: unless-stopped
    ports:
      - "8096:8096"
    volumes:
      - /nas/pool0/u10001/data/docker/jellyfin/config:/config
      - /nas/pool0/u10001/data/media:/media:ro
`;

export const DockerWorkbench: React.FC<DockerWorkbenchProps> = ({
  executionMode = 'live',
  initialLiveSnapshot = null,
}) => {
  const [activeTab, setActiveTab] = useState<'containers' | 'images' | 'compose' | 'volumes'>(
    'containers',
  );
  const [containers, setContainers] = useState<DockerContainerItem[]>(() => {
    if (executionMode === 'demo') {
      return SEED_CONTAINERS;
    }
    return initialLiveSnapshot ? initialLiveSnapshot.containers : [];
  });
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [imageSort, setImageSort] = useState<DockerImageSortOrder>('pulled_desc');
  const [images, setImages] = useState<DockerImageItem[]>(() => {
    if (executionMode === 'demo') {
      return SEED_IMAGES;
    }
    return initialLiveSnapshot?.images ?? [];
  });
  const [volumes, setVolumes] = useState<DockerVolumeItem[]>(() => {
    if (executionMode === 'demo') {
      return SEED_VOLUMES;
    }
    return initialLiveSnapshot?.volumes ?? [];
  });
  const [networks, setNetworks] = useState<DockerNetworkItem[]>(() => {
    if (executionMode === 'demo') {
      return SEED_NETWORKS;
    }
    return initialLiveSnapshot?.networks ?? [];
  });
  const [createVolumeModalOpen, setCreateVolumeModalOpen] = useState(false);
  const [newVolumeName, setNewVolumeName] = useState('');
  const [volumeModalError, setVolumeModalError] = useState<string | null>(null);
  const [createNetworkModalOpen, setCreateNetworkModalOpen] = useState(false);
  const [newNetworkName, setNewNetworkName] = useState('');
  const [newNetworkSubnet, setNewNetworkSubnet] = useState('');
  const [newNetworkGateway, setNewNetworkGateway] = useState('');
  const [newNetworkInternal, setNewNetworkInternal] = useState(false);
  const [networkModalError, setNetworkModalError] = useState<string | null>(null);
  const [removeTopologyTarget, setRemoveTopologyTarget] = useState<
    | { kind: 'volume'; volume: DockerVolumeItem }
    | { kind: 'network'; network: DockerNetworkItem }
    | null
  >(null);
  const [removeTopologyError, setRemoveTopologyError] = useState<string | null>(null);
  const [composeStacks, setComposeStacks] = useState<DockerComposeStackItem[]>(() => {
    if (executionMode === 'demo') {
      return [
        { name: 'media-stack', updatedAt: 0 },
        { name: 'home-automation', updatedAt: 0 },
      ];
    }
    return initialLiveSnapshot?.composeStacks ?? [];
  });
  const [unconfirmedComposeDeployments, setUnconfirmedComposeDeployments] = useState<
    DockerUnconfirmedComposeDeploymentItem[]
  >(() =>
    executionMode === 'demo' ? [] : (initialLiveSnapshot?.unconfirmedComposeDeployments ?? []),
  );
  const [composeEngine, setComposeEngine] = useState<DockerComposeEngineStatus | null>(() =>
    executionMode === 'demo' ? null : (initialLiveSnapshot?.composeEngine ?? null),
  );
  const [hostPrivilege, setHostPrivilege] = useState<DockerHostPrivilegeStatus | null>(() =>
    executionMode === 'demo' ? null : (initialLiveSnapshot?.hostPrivilege ?? null),
  );
  const [hostPrivPanelOpen, setHostPrivPanelOpen] = useState(false);
  const [hostPrivRequestModal, setHostPrivRequestModal] = useState<HostPrivRequestModalState>(() =>
    createClosedRequestModalState(),
  );
  const [hostPrivRevokeModal, setHostPrivRevokeModal] = useState<HostPrivRevokeModalState>(() =>
    createClosedRevokeModalState(),
  );
  const hpRequestSeqRef = useRef(0);
  const hpRevokeSeqRef = useRef(0);
  const requestConfirmSentRef = useRef(false);
  const [hostPrivConfirm, setHostPrivConfirm] = useState<{
    payload: DockerHostPrivilegeConfirmPayload;
    stackName?: string;
    yaml?: string;
    customUrl?: string;
    customSha256?: string;
  } | null>(null);
  const [composeCustomOpen, setComposeCustomOpen] = useState(false);
  const [composeCustomUrl, setComposeCustomUrl] = useState('');
  const [composeCustomSha256, setComposeCustomSha256] = useState('');
  const [liveSnapshotLoaded, setLiveSnapshotLoaded] = useState<boolean>(() =>
    executionMode === 'live' && initialLiveSnapshot !== null,
  );
  const [pullInput, setPullInput] = useState('');
  const [composeStackName, setComposeStackName] = useState(() =>
    executionMode === 'demo' ? 'media-stack' : '',
  );
  const [composeYaml, setComposeYaml] = useState(() =>
    executionMode === 'demo' ? DEFAULT_COMPOSE_YAML : '',
  );
  const [logContainer, setLogContainer] = useState<DockerContainerItem | null>(null);
  const [liveLogsText, setLiveLogsText] = useState<string | null>(null);
  const [liveLogsLoading, setLiveLogsLoading] = useState<boolean>(false);
  const [statusNotice, setStatusNotice] = useState<string | null>(null);
  const [mutationBusy, setMutationBusy] = useState<boolean>(false);
  const [refreshingOverview, setRefreshingOverview] = useState<boolean>(false);
  const topologyRevision = useRef(0);
  const [operations, setOperations] = useState<OperationSnapshot[]>([]);
  const [dismissedOpIds, setDismissedOpIds] = useState<string[]>([]);
  const sessionOpIdsRef = useRef<Set<string>>(new Set());
  const prevActiveOpsRef = useRef<Map<string, OperationSnapshot>>(new Map());
  const pendingOpContextRef = useRef<
    Map<
      string,
      {
        kind: 'compose_up' | 'compose_engine_install';
        stackName?: string;
        yaml?: string;
        customUrl?: string;
        customSha256?: string;
        confirmHostPrivilege?: boolean;
      }
    >
  >(new Map());

  const handleCloseLogsModal = () => {
    setLogContainer(null);
  };

  const handleCloseHostPrivConfirmModal = () => {
    setHostPrivConfirm(null);
  };

  useEffect(() => {
    setContainers(
      executionMode === 'demo'
        ? SEED_CONTAINERS
        : initialLiveSnapshot
          ? initialLiveSnapshot.containers
          : [],
    );
    setImages(
      executionMode === 'demo'
        ? SEED_IMAGES
        : (initialLiveSnapshot?.images ?? []),
    );
    setVolumes(
      executionMode === 'demo'
        ? SEED_VOLUMES
        : (initialLiveSnapshot?.volumes ?? []),
    );
    setNetworks(
      executionMode === 'demo'
        ? SEED_NETWORKS
        : (initialLiveSnapshot?.networks ?? []),
    );
    setCreateVolumeModalOpen(false);
    setNewVolumeName('');
    setVolumeModalError(null);
    setCreateNetworkModalOpen(false);
    setNewNetworkName('');
    setNewNetworkSubnet('');
    setNewNetworkGateway('');
    setNewNetworkInternal(false);
    setNetworkModalError(null);
    setRemoveTopologyTarget(null);
    setRemoveTopologyError(null);
    setComposeStacks(
      executionMode === 'demo'
        ? [
            { name: 'media-stack', updatedAt: 0 },
            { name: 'home-automation', updatedAt: 0 },
          ]
        : (initialLiveSnapshot?.composeStacks ?? []),
    );
    setUnconfirmedComposeDeployments(
      executionMode === 'demo' ? [] : (initialLiveSnapshot?.unconfirmedComposeDeployments ?? []),
    );
    setComposeEngine(
      executionMode === 'demo' ? null : (initialLiveSnapshot?.composeEngine ?? null),
    );
    setHostPrivilege(
      executionMode === 'demo' ? null : (initialLiveSnapshot?.hostPrivilege ?? null),
    );
    setHostPrivPanelOpen(false);
    setHostPrivConfirm(null);
    setComposeCustomOpen(false);
    setComposeCustomUrl('');
    setComposeCustomSha256('');
    setLiveSnapshotLoaded(executionMode === 'live' && initialLiveSnapshot !== null);
    setSelectedIds([]);
    setPullInput('');
    setComposeStackName(executionMode === 'demo' ? 'media-stack' : '');
    setComposeYaml(executionMode === 'demo' ? DEFAULT_COMPOSE_YAML : '');
    setLogContainer(null);
    setLiveLogsText(null);
    setLiveLogsLoading(false);
    setStatusNotice(null);
    setMutationBusy(false);
    setOperations([]);
    setDismissedOpIds([]);
    sessionOpIdsRef.current.clear();
    prevActiveOpsRef.current.clear();
    pendingOpContextRef.current.clear();
  }, [executionMode, initialLiveSnapshot]);

  const fetchLiveOverview = useCallback(
    async (opts?: { sortOrder?: DockerImageSortOrder; signal?: AbortSignal; clearNoticeOnSuccess?: boolean }) => {
      if (executionMode !== 'live' || typeof window === 'undefined') {
        return false;
      }
      const ctx = resolveWorkbenchRuntimeContext('dockerctl');
      if (!ctx) {
        return false;
      }
      const revision = ++topologyRevision.current;
      setRefreshingOverview(true);
      try {
        const sort = opts?.sortOrder ?? imageSort;
        const res = await workbenchApiGet<Record<string, unknown>>(
          ctx,
          `/api/overview?sort=${encodeURIComponent(sort)}`,
          { timeoutMs: 8000, signal: opts?.signal },
        );
        if (opts?.signal?.aborted) {
          return false;
        }
        const currentTopology = revision === topologyRevision.current;
        if (!res.ok || !res.data) {
          if (currentTopology) {
            setStatusNotice(
              res.timedOut
                ? '读取 Docker 实时状态超时，当前保持原状态等待重试'
                : res.error || `读取 Docker 实时状态失败 (${res.status || '异常'})`,
            );
          }
          return false;
        }
        const normalized = normalizeDockerOverviewPayload(res.data);
        if (!normalized) {
          setStatusNotice('读取 Docker 实时状态返回格式异常');
          return false;
        }
        setLiveSnapshotLoaded(true);
        setContainers(normalized.containers);
        setImages(normalized.images);
        if (currentTopology) {
          setVolumes(normalized.volumes);
          setNetworks(normalized.networks);
          setRemoveTopologyTarget((target) => {
            if (target?.kind === 'volume') {
              const volume = normalized.volumes.find((v) => v.name === target.volume.name);
              return volume ? { kind: 'volume', volume } : null;
            }
            if (target?.kind === 'network') {
              const network = normalized.networks.find((n) => target.network.id
                ? n.id === target.network.id : n.name === target.network.name);
              return network ? { kind: 'network', network } : null;
            }
            return null;
          });
        }
        setComposeStacks(normalized.composeStacks);
        setUnconfirmedComposeDeployments(normalized.unconfirmedComposeDeployments);
        setComposeEngine(normalized.composeEngine);
        setHostPrivilege(normalized.hostPrivilege);
        if (Array.isArray(res.data.operations)) {
          const nextOps = normalizeOperationList(res.data.operations);
          for (const op of nextOps) {
            if (isOperationActive(op)) {
              sessionOpIdsRef.current.add(op.operationId);
            }
          }
          setOperations(nextOps);
        }
        if (currentTopology && opts?.clearNoticeOnSuccess !== false) {
          setStatusNotice(null);
        }
        return true;
      } finally {
        if (!opts?.signal?.aborted) {
          setRefreshingOverview(false);
        }
      }
    },
    [executionMode, imageSort],
  );

  useEffect(() => {
    if (!logContainer || executionMode !== 'live') {
      setLiveLogsText(null);
      setLiveLogsLoading(false);
      return;
    }
    if (typeof window === 'undefined') {
      setLiveLogsText('尚未连接到容器实时日志接口，暂无法读取容器日志。');
      setLiveLogsLoading(false);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setLiveLogsLoading(false);
      setLiveLogsText('尚未连接到容器实时日志接口，暂无法读取容器日志。');
      return;
    }
    const controller = new AbortController();
    setLiveLogsLoading(true);
    setLiveLogsText(null);
    const logsPath = `/api/containers/logs?id=${encodeURIComponent(logContainer.id)}&tail=200`;
    void workbenchApiGet<{ ok?: boolean; logs?: string; error?: string }>(ctx, logsPath, {
      timeoutMs: 6000,
      signal: controller.signal,
    }).then((res) => {
      if (controller.signal.aborted) {
        return;
      }
      setLiveLogsLoading(false);
      if (!res.ok || !res.data) {
        setLiveLogsText(
          res.timedOut
            ? '读取容器实时日志超时，请稍后重试。'
            : res.error || '读取容器实时日志失败，请稍后重试。',
        );
        return;
      }
      setLiveLogsText(
        typeof res.data.logs === 'string' && res.data.logs.trim()
          ? res.data.logs
          : '(容器暂无日志输出)',
      );
    });
    return () => {
      controller.abort();
    };
  }, [executionMode, logContainer]);

  // Probe live backend /api/overview in live mode when mounted under valid standalone/gateway route
  useEffect(() => {
    if (executionMode !== 'live' || typeof window === 'undefined') {
      return;
    }
    const controller = new AbortController();
    void fetchLiveOverview({ signal: controller.signal });
    return () => {
      controller.abort();
    };
  }, [executionMode, fetchLiveOverview]);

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
      const res = await workbenchApiGet<{ ok?: boolean; operations?: unknown[] }>(
        ctx,
        '/api/operations',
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
        const finishedOps: OperationSnapshot[] = [];
        for (const op of nextList) {
          if (!isOperationActive(op) && prevActiveOpsRef.current.has(op.operationId)) {
            prevActiveOpsRef.current.delete(op.operationId);
            finishedOps.push(op);
          }
        }

        let overviewRefreshed = false;
        if (finishedOps.length > 0) {
          let refreshNeeded = false;
          for (const doneOp of finishedOps) {
            const pendingCtx = pendingOpContextRef.current.get(doneOp.operationId);
            pendingOpContextRef.current.delete(doneOp.operationId);
            if (doneOp.operationStatus === 'succeeded') {
              refreshNeeded = true;
              if (doneOp.kind === 'pull_image') {
                setStatusNotice(`已完成镜像拉取：${doneOp.target}`);
              } else if (doneOp.kind === 'compose_up') {
                setStatusNotice(`已验证并部署 Compose 编排栈：${doneOp.target}`);
              } else if (doneOp.kind === 'compose_engine_install') {
                setComposeCustomOpen(false);
                setStatusNotice('已完成受管 Compose 引擎在线安装与校验');
              }
            } else if (
              doneOp.errorCode === 'HOST_PRIVILEGE_CONFIRM_REQUIRED' &&
              (doneOp.kind === 'compose_up' || doneOp.kind === 'compose_engine_install')
            ) {
              const detailRes = await workbenchApiGet<Record<string, unknown>>(
                ctx,
                `/api/operations?id=${encodeURIComponent(doneOp.operationId)}`,
                { timeoutMs: 8000, signal: controller.signal },
              );
              if (cancelled) {
                return;
              }
              const rawConfirm = detailRes.ok ? detailRes.data : null;
              const fallbackKind =
                doneOp.kind === 'compose_engine_install' ? 'compose_engine_install' : 'compose_up';
              const confirmPayload = parseHostPrivilegeConfirmPayload(rawConfirm, fallbackKind);
              if (
                confirmPayload && !pendingCtx?.confirmHostPrivilege &&
                (doneOp.kind === 'compose_engine_install' || pendingCtx?.yaml)
              ) {
                setHostPrivConfirm({
                  payload: confirmPayload,
                  stackName: pendingCtx?.stackName,
                  yaml: pendingCtx?.yaml,
                  customUrl: pendingCtx?.customUrl,
                  customSha256: pendingCtx?.customSha256,
                });
                setStatusNotice(
                  doneOp.kind === 'compose_engine_install'
                    ? '自定义 Compose 二进制不属于官方可信摘要，请核对弹窗详情并确认后继续'
                    : '检测到高权限 Compose 能力，请核对风险弹窗并确认后执行',
                );
              } else {
                setStatusNotice(doneOp.error || '后台操作需要宿主级权限二次确认');
              }
            } else {
              refreshNeeded = true;
              setStatusNotice(doneOp.error || '后台任务未完成');
            }
          }
          if (refreshNeeded && !cancelled) {
            overviewRefreshed = await fetchLiveOverview({ clearNoticeOnSuccess: false, signal: controller.signal });
          }
        }

        // Publishing the last terminal operation stops this effect and aborts its requests.
        // A successful overview already includes the latest operation list.
        if (!cancelled && !overviewRefreshed) {
          setOperations(nextList);
        }
        if (!cancelled) {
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
  }, [executionMode, fetchLiveOverview, hasActiveOperations]);

  const activePullOrComposeOp = useMemo(
    () => findConflictingOperation(operations, { kinds: ['pull_image', 'compose_up'] }),
    [operations],
  );
  const activeComposeEngineOp = useMemo(
    () => findConflictingOperation(operations, { kinds: ['compose_engine_install'] }),
    [operations],
  );
  const visiblePullOps = useMemo(
    () =>
      selectVisibleOperations(operations, {
        dismissedIds: dismissedOpIds,
        sessionOpIds: sessionOpIdsRef.current,
        kinds: ['pull_image'],
      }),
    [dismissedOpIds, operations],
  );
  const visibleComposeEngineOps = useMemo(
    () =>
      selectVisibleOperations(operations, {
        dismissedIds: dismissedOpIds,
        sessionOpIds: sessionOpIdsRef.current,
        kinds: ['compose_engine_install'],
      }),
    [dismissedOpIds, operations],
  );
  const visibleComposeUpOps = useMemo(
    () =>
      selectVisibleOperations(operations, {
        dismissedIds: dismissedOpIds,
        sessionOpIds: sessionOpIdsRef.current,
        kinds: ['compose_up'],
      }),
    [dismissedOpIds, operations],
  );
  const backgroundActiveOpsOutsideTab = useMemo(
    () =>
      operations.filter((op) => {
        if (!isOperationActive(op) && op.operationStatus !== 'interrupted') {
          return false;
        }
        if (op.operationStatus === 'interrupted' && dismissedOpIds.includes(op.operationId)) {
          return false;
        }
        if (op.kind === 'pull_image') {
          return activeTab !== 'images';
        }
        if (op.kind === 'compose_engine_install' || op.kind === 'compose_up') {
          return activeTab !== 'compose';
        }
        return false;
      }),
    [activeTab, dismissedOpIds, operations],
  );

  const handleCopySshCommand = async (cmdText: string, label: string) => {
    try {
      if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(cmdText);
        setStatusNotice(`已复制${label}到剪贴板，请在 root SSH 终端执行`);
        return;
      }
    } catch {
      // Fallback notice below
    }
    setStatusNotice(`请手动复制${label}：${cmdText}`);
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
      void fetchLiveOverview({ clearNoticeOnSuccess: false });
    }
  };

  const handleOpenHostPrivilegeRequestModal = async () => {
    if (executionMode !== 'live') {
      setStatusNotice(
        formatWorkbenchMutationFeedback(
          executionMode,
          '申请开启宿主级权限模式',
          '演示模式下不会写入宿主机授权文件。',
        ).message,
      );
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatWorkbenchMutationFeedback('live', '申请开启宿主级权限模式', '').message);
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
      '/api/host-privilege/request/init',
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
          '/api/host-privilege/request/cancel',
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
          '/api/host-privilege/request/cancel',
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
      '/api/host-privilege/request/confirm',
      {
        ...buildHostPrivilegeChallengeTriplet(activeChallenge),
        confirmed: true,
      },
    );
    if (hpRequestSeqRef.current !== activeSeq) {
      return;
    }
    if (!res.ok) {
      const invalidated = isHostPrivilegeChallengeInvalidatedError(res.errorCode);
      setHostPrivRequestModal((prev) => ({
        ...prev,
        confirmSending: false,
        confirmAcked: false,
        invalidated: prev.invalidated || invalidated,
        error:
          res.error ||
          '确认知情记录未能同步到服务端，当前申请已无法继续，请关闭弹窗后重新发起申请。',
      }));
      return;
    }
    setHostPrivRequestModal((prev) => ({
      ...prev,
      confirmSending: false,
      confirmAcked: res.data?.confirmed !== false,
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
      setHostPrivilege(nextHp);
      setHostPrivPanelOpen(true);
      setStatusNotice(
        `已提交宿主级权限申请并生成一次性授权码 ${nextHp.pendingCode}（10 分钟内有效）。请在 NAS 的 root SSH 终端执行页面展示的命令，完成后点击「刷新状态」。`,
      );
    }
  };

  const handleOpenHostPrivilegeRevokeModal = async (triggerElementId?: string) => {
    if (executionMode !== 'live') {
      setStatusNotice(
        formatWorkbenchMutationFeedback(
          executionMode,
          '关闭宿主级权限模式',
          '演示模式下已模拟恢复普通编排模式。',
        ).message,
      );
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatWorkbenchMutationFeedback('live', '关闭宿主级权限模式', '').message);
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
      '/api/host-privilege/revoke/init',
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
          '/api/host-privilege/revoke/cancel',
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
          '/api/host-privilege/revoke/cancel',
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
      setHostPrivilege(nextHp);
    }
    setHostPrivConfirm(null);
    await fetchLiveOverview({ clearNoticeOnSuccess: false });
    setStatusNotice(
      '已关闭宿主级权限并恢复普通编排模式；后续高权限编排与非官方 Compose 引擎将立即被阻止，正在运行中的容器不受影响。',
    );
  };

  const handleCancelPendingHostPrivilege = async () => {
    if (executionMode !== 'live') {
      setStatusNotice(
        formatWorkbenchMutationFeedback(
          executionMode,
          '取消宿主级权限申请',
          '演示模式下已恢复普通编排模式。',
        ).message,
      );
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatWorkbenchMutationFeedback('live', '取消宿主级权限申请', '').message);
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{ ok?: boolean; hostPrivilege?: unknown }>(
        ctx,
        '/api/host-privilege/pending/cancel',
        {},
      );
      if (!res.ok || !res.data) {
        refreshHostPrivilegeOnConflict(res.errorCode);
        setStatusNotice(res.error || '取消宿主级权限申请失败');
        return;
      }
      const nextHp = normalizeDockerHostPrivilegePayload(res.data.hostPrivilege);
      if (nextHp) {
        setHostPrivilege(nextHp);
      }
      setStatusNotice('已取消本次宿主级权限申请，当前维持普通编排模式。');
    } finally {
      setMutationBusy(false);
    }
  };

  const handleRestartPolicyChange = async (id: string, nextPolicy: DockerRestartPolicy) => {
    const target = containers.find((c) => c.id === id);
    if (executionMode !== 'live') {
      const feedback = formatWorkbenchMutationFeedback(
        executionMode,
        `更新容器「${target?.name ?? id}」重启策略`,
        `已更新容器「${target?.name ?? id}」重启策略为 ${nextPolicy}`,
      );
      setContainers((prev) =>
        prev.map((item) => (item.id === id ? { ...item, restartPolicy: nextPolicy } : item)),
      );
      setStatusNotice(feedback.message);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(
        formatWorkbenchMutationFeedback(
          'live',
          `更新容器「${target?.name ?? id}」重启策略`,
          '',
        ).message,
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
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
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
    const action = container.state === 'running' || container.state === 'restarting' ? 'stop' : 'start';
    const nextState = action === 'start' ? 'running' : 'exited';
    const actionVerb = action === 'start' ? '启动' : '停止';
    if (executionMode !== 'live') {
      const feedback = formatWorkbenchMutationFeedback(
        executionMode,
        `${actionVerb}容器「${container.name}」`,
        `已${actionVerb}容器「${container.name}」`,
      );
      setContainers((prev) =>
        prev.map((item) =>
          item.id === container.id
            ? {
                ...item,
                state: nextState,
                statusText: nextState === 'running' ? '运行中 · 刚刚启动' : '已停止 · 刚刚操作',
                cpuPercent: nextState === 'running' ? 2.4 : 0,
              }
            : item,
        ),
      );
      setStatusNotice(feedback.message);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(
        formatWorkbenchMutationFeedback('live', `${actionVerb}容器「${container.name}」`, '').message,
      );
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
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(`已${actionVerb}容器「${container.name}」`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleBatchContainerAction = async (action: 'start' | 'stop' | 'restart') => {
    if (selectedIds.length === 0) {
      return;
    }
    const label = action === 'start' ? '批量启动' : action === 'stop' ? '批量停止' : '批量重启';
    if (executionMode !== 'live') {
      const feedback = formatWorkbenchMutationFeedback(
        executionMode,
        `${label} ${selectedIds.length} 个容器`,
        `已${label} ${selectedIds.length} 个选中容器`,
      );
      setStatusNotice(feedback.message);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatWorkbenchMutationFeedback('live', `${label}容器`, '').message);
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{ ok?: boolean }>(ctx, '/api/containers/action', {
        ids: selectedIds,
        action,
      });
      if (!res.ok) {
        setStatusNotice(res.error || `${label}失败`);
        return;
      }
      setSelectedIds([]);
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(`已完成${label}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handlePullImage = async () => {
    const trimmed = pullInput.trim();
    if (!trimmed) {
      return;
    }
    if (executionMode !== 'live') {
      const [repo, tag = 'latest'] = trimmed.split(':');
      const feedback = formatWorkbenchMutationFeedback(
        executionMode,
        `拉取镜像 ${repo}:${tag}`,
        `已加入镜像拉取队列并就绪：${repo}:${tag}`,
      );
      const now = Date.now();
      const newImg: DockerImageItem = {
        id: `sha256:${now.toString(16).slice(-6)}`,
        repository: repo,
        tag,
        sizeText: '312 MB',
        pulledAtMs: now,
        createdAtMs: now - 3600_000,
        pulledAtLabel: '刚刚拉取',
        createdAtLabel: '今日创建',
        inUse: false,
      };
      setImages((prev) => [newImg, ...prev]);
      setPullInput('');
      setStatusNotice(feedback.message);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(
        formatWorkbenchMutationFeedback('live', `拉取镜像 ${trimmed}`, '').message,
      );
      return;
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
        }
        setStatusNotice(res.error || '拉取镜像失败');
        return;
      }
      if (res.data.accepted || (res.data.operationId && res.data.operationStatus !== 'succeeded')) {
        const acceptedOp = extractActiveOperationFromPayload(res.data);
        if (acceptedOp) {
          recordIncomingOperation(acceptedOp);
        }
        setPullInput('');
        setStatusNotice(`已转入后台拉取镜像：${trimmed}`);
        return;
      }
      setPullInput('');
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(`已完成镜像拉取：${res.data.pulledImage || trimmed}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleRemoveImage = async (img: DockerImageItem) => {
    const ref = img.tag && img.tag !== '<none>' ? `${img.repository}:${img.tag}` : img.id;
    if (executionMode !== 'live') {
      const feedback = formatWorkbenchMutationFeedback(
        executionMode,
        `删除镜像 ${ref}`,
        `已删除镜像 ${ref}`,
      );
      setImages((prev) => prev.filter((item) => item.id !== img.id));
      setStatusNotice(feedback.message);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatWorkbenchMutationFeedback('live', `删除镜像 ${ref}`, '').message);
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{ ok?: boolean }>(ctx, '/api/images/remove', {
        image: ref,
      });
      if (!res.ok) {
        setStatusNotice(res.error || '删除镜像失败');
        return;
      }
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(`已删除镜像：${ref}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const formatDigestTrustLabel = (trustSource?: DockerComposeDigestTrustSource | null): string => {
    switch (trustSource) {
      case 'official_trusted':
        return '官方可信 SHA-256';
      case 'host_privileged_user_sha256':
        return '宿主级用户提供 SHA-256（仅校验一致性）';
      case 'host_privileged_recorded_sha256':
        return '宿主级自动记录 SHA-256（未独立验证发布者）';
      case 'untrusted':
        return '未通过可信校验';
      default:
        return '';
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
    if (executionMode !== 'live') {
      const feedback = formatWorkbenchMutationFeedback(
        executionMode,
        `验证并部署 Compose 编排栈 ${resolvedStack || 'media-stack'}`,
        `已验证 Compose 语法并下发 docker compose up -d (${resolvedStack || 'media-stack'})`,
      );
      setStatusNotice(feedback.message);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(
        formatWorkbenchMutationFeedback('live', `验证并部署 Compose 编排栈 ${resolvedStack || ''}`, '')
          .message,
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
    if (executionMode === 'demo') {
      setStatusNotice(
        formatWorkbenchMutationFeedback(
          'demo',
          actionLabel,
          '演示模式下不执行真实网络下载；真实设备将在后台异步拉取、校验 SHA-256 与 ELF64 ARM64 头并原子落盘至受管目录。',
        ).message,
      );
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatWorkbenchMutationFeedback('live', actionLabel, '').message);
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
        ? `正在后台下载并校验官方 Compose ${defaultVer}（ELF64 AArch64 + SHA-256）…`
        : '正在后台从自定义 HTTPS 镜像源下载并核验 Compose 二进制摘要…',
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
      } else if (res.data.composeEngine) {
        const nextEng = normalizeDockerComposeEnginePayload(res.data.composeEngine);
        if (nextEng) {
          setComposeEngine(nextEng);
        }
      }
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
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

  const handleUninstallComposeEngine = async () => {
    const actionLabel = '卸载受管 Compose 引擎';
    if (executionMode === 'demo') {
      setStatusNotice(
        formatWorkbenchMutationFeedback(
          'demo',
          actionLabel,
          '演示模式下未安装真实二进制；真实设备仅移除受管二进制并保留全部 Compose 栈与 YAML。',
        ).message,
      );
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatWorkbenchMutationFeedback('live', actionLabel, '').message);
      return;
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
        setStatusNotice(res.error || '卸载受管 Compose 引擎失败');
        return;
      }
      if (res.data.composeEngine) {
        setComposeEngine(normalizeDockerComposeEnginePayload(res.data.composeEngine));
      }
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(`已卸载受管 Compose 引擎（所有 Compose 编排栈与 YAML 定义均已保留）`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleOpenCreateVolumeModal = () => {
    setNewVolumeName('');
    setVolumeModalError(null);
    setCreateVolumeModalOpen(true);
  };

  const handleCloseCreateVolumeModal = () => {
    if (mutationBusy) {
      return;
    }
    setCreateVolumeModalOpen(false);
    setVolumeModalError(null);
  };

  const handleCreateVolume = async () => {
    const validationError = validateDockerVolumeCreateName(newVolumeName);
    if (validationError) {
      setVolumeModalError(validationError);
      return;
    }
    const trimmedName = newVolumeName.trim();
    if (executionMode !== 'live') {
      if (volumes.some((v) => v.name === trimmedName)) {
        setVolumeModalError('同名存储卷已存在');
        return;
      }
      const created: DockerVolumeItem = {
        name: trimmedName,
        driver: 'local',
        mountpoint: `/var/lib/docker/volumes/${trimmedName}/_data`,
        scope: 'local',
        createdAt: new Date().toISOString(),
        labels: {},
        inUse: false,
        containers: [],
        protected: false,
        protectedReason: '',
      };
      setVolumes((prev) => [...prev, created]);
      setCreateVolumeModalOpen(false);
      setNewVolumeName('');
      setVolumeModalError(null);
      setStatusNotice(
        formatWorkbenchMutationFeedback(
          executionMode,
          `新建存储卷 ${trimmedName}`,
          `已创建持久化存储卷：${trimmedName}`,
        ).message,
      );
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setVolumeModalError(
        formatWorkbenchMutationFeedback('live', `新建存储卷 ${trimmedName}`, '').message,
      );
      return;
    }
    setMutationBusy(true);
    setVolumeModalError(null);
    try {
      const res = await workbenchApiPost<{
        ok?: boolean;
        volume?: unknown;
        volumes?: unknown[];
      }>(ctx, '/api/volumes/create', { name: trimmedName });
      if (!res.ok || !res.data) {
        setVolumeModalError(res.error || '新建存储卷失败');
        if (res.errorCode === 'VOLUME_ALREADY_EXISTS') {
          await fetchLiveOverview({ clearNoticeOnSuccess: false });
        }
        return;
      }
      if (Array.isArray(res.data.volumes)) {
        topologyRevision.current++;
        setVolumes(normalizeDockerVolumesPayload(res.data.volumes));
      } else {
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
      }
      setCreateVolumeModalOpen(false);
      setNewVolumeName('');
      setVolumeModalError(null);
      setStatusNotice(`已新建持久化存储卷：${trimmedName}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleOpenCreateNetworkModal = () => {
    setNewNetworkName('');
    setNewNetworkSubnet('');
    setNewNetworkGateway('');
    setNewNetworkInternal(false);
    setNetworkModalError(null);
    setCreateNetworkModalOpen(true);
  };

  const handleCloseCreateNetworkModal = () => {
    if (mutationBusy) {
      return;
    }
    setCreateNetworkModalOpen(false);
    setNetworkModalError(null);
  };

  const handleCreateNetwork = async () => {
    const validationError = validateDockerNetworkCreateInput({
      name: newNetworkName,
      subnet: newNetworkSubnet,
      gateway: newNetworkGateway,
    });
    if (validationError) {
      setNetworkModalError(validationError);
      return;
    }
    const trimmedName = newNetworkName.trim();
    const trimmedSubnet = newNetworkSubnet.trim();
    const trimmedGateway = newNetworkGateway.trim();
    if (executionMode !== 'live') {
      if (networks.some((n) => n.name === trimmedName)) {
        setNetworkModalError('同名网络已存在');
        return;
      }
      const created: DockerNetworkItem = {
        id: Date.now().toString(16).padStart(64, '0').slice(-64),
        name: trimmedName,
        driver: 'bridge',
        scope: 'local',
        subnet: trimmedSubnet || '172.29.0.0/16',
        gateway: trimmedGateway || (trimmedSubnet ? '' : '172.29.0.1'),
        internal: newNetworkInternal,
        containers: [],
        inUse: false,
        protected: false,
        protectedReason: '',
      };
      setNetworks((prev) => [...prev, created]);
      setCreateNetworkModalOpen(false);
      setNewNetworkName('');
      setNewNetworkSubnet('');
      setNewNetworkGateway('');
      setNewNetworkInternal(false);
      setNetworkModalError(null);
      setStatusNotice(
        formatWorkbenchMutationFeedback(
          executionMode,
          `新建 Docker 网络 ${trimmedName}`,
          `已创建 Docker bridge 网络：${trimmedName}`,
        ).message,
      );
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setNetworkModalError(
        formatWorkbenchMutationFeedback('live', `新建 Docker 网络 ${trimmedName}`, '').message,
      );
      return;
    }
    setMutationBusy(true);
    setNetworkModalError(null);
    try {
      const res = await workbenchApiPost<{
        ok?: boolean;
        network?: unknown;
        networks?: unknown[];
      }>(ctx, '/api/networks/create', {
        name: trimmedName,
        driver: 'bridge',
        subnet: trimmedSubnet,
        gateway: trimmedGateway,
        internal: newNetworkInternal,
      });
      if (!res.ok || !res.data) {
        setNetworkModalError(res.error || '新建网络失败');
        if (res.errorCode === 'NETWORK_ALREADY_EXISTS') {
          await fetchLiveOverview({ clearNoticeOnSuccess: false });
        }
        return;
      }
      if (Array.isArray(res.data.networks)) {
        topologyRevision.current++;
        setNetworks(normalizeDockerNetworksPayload(res.data.networks));
      } else {
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
      }
      setCreateNetworkModalOpen(false);
      setNewNetworkName('');
      setNewNetworkSubnet('');
      setNewNetworkGateway('');
      setNewNetworkInternal(false);
      setNetworkModalError(null);
      setStatusNotice(`已新建 Docker bridge 网络：${trimmedName}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleOpenRemoveTopologyModal = (
    target:
      | { kind: 'volume'; volume: DockerVolumeItem }
      | { kind: 'network'; network: DockerNetworkItem },
  ) => {
    setRemoveTopologyError(null);
    setRemoveTopologyTarget(target);
  };

  const handleCloseRemoveTopologyModal = () => {
    if (mutationBusy) {
      return;
    }
    setRemoveTopologyTarget(null);
    setRemoveTopologyError(null);
  };

  const handleConfirmRemoveTopology = async () => {
    const target = removeTopologyTarget;
    if (!target) {
      return;
    }
    const isVolume = target.kind === 'volume';
    const item = isVolume ? target.volume : target.network;
    if (item.protected) {
      setRemoveTopologyError(item.protectedReason || '受保护资源禁止删除');
      return;
    }
    if (item.inUse) {
      setRemoveTopologyError(
        item.containers.length > 0
          ? `仍有容器占用此资源：${item.containers.join('、')}`
          : '该资源仍被容器占用，请先停止并移除关联容器后再删除',
      );
      return;
    }

    if (executionMode !== 'live') {
      if (isVolume) {
        setVolumes((prev) => prev.filter((v) => v.name !== target.volume.name));
      } else {
        setNetworks((prev) =>
          prev.filter((n) => (n.id ? n.id !== target.network.id : n.name !== target.network.name)),
        );
      }
      setRemoveTopologyTarget(null);
      setRemoveTopologyError(null);
      setStatusNotice(
        formatWorkbenchMutationFeedback(
          executionMode,
          `删除${isVolume ? '存储卷' : '网络'} ${item.name}`,
          `已移除${isVolume ? '存储卷' : '网络'}：${item.name}`,
        ).message,
      );
      return;
    }

    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setRemoveTopologyError(
        formatWorkbenchMutationFeedback(
          'live',
          `删除${isVolume ? '存储卷' : '网络'} ${item.name}`,
          '',
        ).message,
      );
      return;
    }
    setMutationBusy(true);
    setRemoveTopologyError(null);
    try {
      const endpoint = isVolume ? '/api/volumes/remove' : '/api/networks/remove';
      const payload = isVolume
        ? { name: target.volume.name }
        : buildDockerNetworkRemovePayload(target.network);
      const res = await workbenchApiPost<{
        ok?: boolean;
        removed?: string;
        volumes?: unknown[];
        networks?: unknown[];
      }>(ctx, endpoint, payload);
      if (!res.ok || !res.data) {
        if (res.status === 403 || res.status === 404 || res.status === 409) {
          await fetchLiveOverview({ clearNoticeOnSuccess: false });
        }
        if (res.status === 404) {
          setRemoveTopologyTarget(null);
          setRemoveTopologyError(null);
          setStatusNotice(res.error || '目标资源已不存在，清单已刷新');
          return;
        }
        setRemoveTopologyError(res.error || `删除${isVolume ? '存储卷' : '网络'}失败`);
        return;
      }
      topologyRevision.current++;
      if (isVolume) {
        if (Array.isArray(res.data.volumes)) {
          setVolumes(normalizeDockerVolumesPayload(res.data.volumes));
        } else {
          await fetchLiveOverview({ clearNoticeOnSuccess: false });
        }
      } else if (Array.isArray(res.data.networks)) {
        setNetworks(normalizeDockerNetworksPayload(res.data.networks));
      } else {
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
      }
      setRemoveTopologyTarget(null);
      setRemoveTopologyError(null);
      setStatusNotice(`已删除${isVolume ? '存储卷' : '网络'}：${item.name}`);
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
            {executionMode === 'demo' || liveSnapshotLoaded
              ? `${containers.filter((c) => c.state === 'running').length} / ${containers.length}`
              : '未获取'}
          </div>
          <div className="hg-dm-card-sub">
            {executionMode === 'demo' || liveSnapshotLoaded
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
            {executionMode === 'demo' || liveSnapshotLoaded ? `${images.length} 个` : '未获取'}
          </div>
          <div className="hg-dm-card-sub">
            {executionMode === 'demo'
              ? '演示占用空间 2.47 GB · 支持增量复用'
              : liveSnapshotLoaded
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
            {executionMode === 'demo' || liveSnapshotLoaded
              ? `${composeStacks.length} 栈 · ${networks.length} 网络${
                  unconfirmedComposeDeployments.length > 0
                    ? ` · ${unconfirmedComposeDeployments.length} 待确认`
                    : ''
                }`
              : '未获取'}
          </div>
          <div className="hg-dm-card-sub">
            {executionMode === 'demo'
              ? '演示沙箱拓扑状态'
              : liveSnapshotLoaded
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

      {executionMode === 'live' &&
      hostPrivilege &&
      (hostPrivilege.state === 'PENDING' || hostPrivilege.state === 'ENABLED') ? (
        <div
          className={
            hostPrivilege.state === 'ENABLED' ? 'hg-modal-danger-box' : 'hg-modal-info-box'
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
                      className="hg-tabular-nums"
                      data-testid="docker-host-privilege-pending-code"
                      style={{ fontWeight: 700, marginLeft: 4 }}
                    >
                      {hostPrivilege.pendingCode}
                    </code>
                    {` · 剩余有效期 ${hostPrivilege.pendingRemainingSec} 秒`}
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
                  <code className="hg-tabular-nums" style={{ marginLeft: 6, wordBreak: 'break-all' }}>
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
                    disabled={refreshingOverview || mutationBusy}
                    onClick={() => void fetchLiveOverview()}
                  >
                    <span>刷新状态</span>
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

      {executionMode === 'live' && unconfirmedComposeDeployments.length > 0 ? (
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

      {statusNotice ? (
        <div className="hg-modal-info-box" role="status" data-testid="docker-status-notice">
          {statusNotice}
        </div>
      ) : null}

      {executionMode === 'live' && backgroundActiveOpsOutsideTab.length > 0 ? (
        <div className="hg-workbench-stack" data-testid="docker-background-ops-banner">
          {backgroundActiveOpsOutsideTab.map((op) => (
            <OperationProgressCard
              key={op.operationId}
              operation={op}
              onDismiss={handleDismissOperation}
              testId={`docker-bg-op-${op.kind}`}
            />
          ))}
        </div>
      ) : null}

      {/* Main Workbench Panel */}
      <section className="hg-dm-panel">
        <div className="hg-wb-toolbar">
          <SegmentedControl
            ariaLabel="Docker 控制台视图切换"
            value={activeTab}
            onChange={(nextId) =>
              setActiveTab(nextId as 'containers' | 'images' | 'compose' | 'volumes')
            }
            options={[
              { id: 'containers', label: '容器管理', testId: 'docker-tab-containers' },
              { id: 'images', label: '镜像仓库', testId: 'docker-tab-images' },
              { id: 'compose', label: 'Compose 编排', testId: 'docker-tab-compose' },
              { id: 'volumes', label: '存储卷与网络', testId: 'docker-tab-volumes' },
            ]}
          />

          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, alignItems: 'center' }}>
            {executionMode === 'live' ? (
              <button
                type="button"
                className="hg-btn"
                disabled={refreshingOverview || mutationBusy}
                onClick={() => void fetchLiveOverview()}
                data-testid="docker-refresh-btn"
              >
                <HyperGlassIcon name="refresh" size={14} className={refreshingOverview ? 'hg-spin' : ''} />
                <span>{refreshingOverview ? '正在刷新…' : '刷新状态'}</span>
              </button>
            ) : null}

            {activeTab === 'containers' && selectedIds.length > 0 ? (
              <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={mutationBusy}
                  onClick={() => void handleBatchContainerAction('start')}
                >
                  启动所选 ({selectedIds.length})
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
        {activeTab === 'containers' ? (
          <div className="hg-dm-docker-list" data-testid="docker-containers-list">
            {containers.length === 0 ? (() => {
              const emptyPresentation = resolveDockerContainersEmptyState(
                executionMode,
                liveSnapshotLoaded,
              );
              return (
                <div className="hg-modal-info-box" data-testid={emptyPresentation.testId}>
                  {emptyPresentation.message}
                </div>
              );
            })() : null}
            {containers.map((container) => {
              const isProtected =
                Boolean(container.protectedSystem) ||
                isProtectedDockerContainer(container.name);
              const isChecked = selectedIds.includes(container.id);
              return (
                <div
                  key={container.id}
                  className={`hg-dm-docker-row hg-docker-container-row ${isProtected ? 'is-system' : ''}`}
                  data-testid={`docker-container-row-${container.name}`}
                >
                  <div className="hg-docker-container-col-main">
                    <div className="hg-dm-docker-main">
                      <div className="hg-dm-docker-title-row">
                        <label className="hg-check-label">
                          <input
                            type="checkbox"
                            className="hg-check-input"
                            checked={isChecked}
                            disabled={isProtected}
                            onChange={() => toggleSelectContainer(container.id)}
                            aria-label={`选择容器 ${container.name}`}
                          />
                          <span className="hg-check-box" aria-hidden="true">
                            {isChecked ? '✓' : ''}
                          </span>
                        </label>
                        <span className="hg-dm-docker-name">{container.name}</span>
                        <span
                          className={`hg-dm-status-pill ${
                            container.state === 'running'
                              ? 'hg-pill-ok'
                              : container.state === 'restarting'
                                ? 'hg-pill-warn'
                                : 'hg-pill-neutral'
                          }`}
                        >
                          {container.state === 'running'
                            ? '● 运行中'
                            : container.state === 'restarting'
                              ? '◌ 重启中'
                              : '○ 已停止'}
                        </span>
                        {isProtected ? (
                          <span
                            className="hg-dm-status-pill hg-pill-system"
                            title="小米 NAS 系统核心容器，禁止停止或删除"
                            data-testid="docker-miot-protected-badge"
                          >
                            系统核心
                          </span>
                        ) : null}
                      </div>
                      <div className="hg-dm-docker-meta hg-tabular-nums">
                        <span>镜像：{container.image}</span>
                        <span>·</span>
                        <span>端口：{container.ports}</span>
                        <span>·</span>
                        <span>{container.statusText}</span>
                      </div>
                    </div>

                    <div className="hg-card-btn-pair">
                      <button
                        id={`docker-logs-btn-${container.name}`}
                        type="button"
                        className="hg-btn"
                        onClick={() => setLogContainer(container)}
                        data-testid={`docker-logs-btn-${container.name}`}
                      >
                        <HyperGlassIcon name="terminal-log" size={15} />
                        <span>日志</span>
                      </button>
                      <button
                        type="button"
                        className="hg-btn"
                        disabled={isProtected || mutationBusy}
                        onClick={() => void handleToggleContainerState(container)}
                        data-testid={`docker-toggle-btn-${container.name}`}
                      >
                        <HyperGlassIcon
                          name={
                            container.state === 'running' || container.state === 'restarting'
                              ? 'pause'
                              : 'play'
                          }
                          size={15}
                        />
                        <span>
                          {container.state === 'running' || container.state === 'restarting'
                            ? '停止'
                            : '启动'}
                        </span>
                      </button>
                    </div>
                  </div>

                  <div className="hg-docker-container-col-stats hg-tabular-nums">
                    <div className="hg-dm-docker-stat-cell">
                      <span>CPU 占用</span>
                      <strong>
                        {(Number.isFinite(container.cpuPercent) ? container.cpuPercent : 0).toFixed(1)}%
                      </strong>
                    </div>
                    <div className="hg-dm-docker-stat-cell">
                      <span>内存占用</span>
                      <strong>{container.memoryText}</strong>
                    </div>
                  </div>

                  {/* Category III Dual-Line Restart Policy Picker */}
                  <div className="hg-docker-container-col-policy">
                    <AdaptivePicker
                      label="重启策略"
                      sheetTitle="设置重启策略"
                      variant="dual-line"
                      options={DOCKER_RESTART_POLICY_OPTIONS}
                      value={container.restartPolicy}
                      disabled={isProtected || mutationBusy}
                      onChange={(next) => void handleRestartPolicyChange(container.id, next)}
                      testId={`docker-restart-picker-${container.name}`}
                    />
                  </div>
                </div>
              );
            })}
          </div>
        ) : null}

        {/* Tab 2: Images */}
        {activeTab === 'images' ? (
          <div className="hg-workbench-stack" data-testid="docker-images-view">
            <div className="hg-folder-new-row">
              <input
                type="text"
                className="hg-input"
                aria-label="镜像名称与标签"
                placeholder="输入镜像名称与标签（如 linuxserver/transmission:latest）"
                value={pullInput}
                disabled={Boolean(activePullOrComposeOp) || mutationBusy}
                onChange={(e) => setPullInput(e.target.value)}
              />
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                disabled={!pullInput.trim() || Boolean(activePullOrComposeOp) || mutationBusy}
                onClick={() => void handlePullImage()}
                data-testid="docker-pull-image-btn"
              >
                <HyperGlassIcon name="download-install" size={15} />
                <span>{activePullOrComposeOp?.kind === 'pull_image' ? '正在拉取镜像…' : '拉取镜像'}</span>
              </button>
            </div>

            {visiblePullOps.length > 0 ? (
              <div className="hg-workbench-stack" data-testid="docker-pull-operation-list">
                {visiblePullOps.map((op) => (
                  <OperationProgressCard
                    key={op.operationId}
                    operation={op}
                    onDismiss={handleDismissOperation}
                    testId="docker-pull-operation-card"
                  />
                ))}
              </div>
            ) : null}

            <div className="hg-dm-docker-list">
              {sortedImages.length === 0 ? (
                <div className="hg-modal-info-box" data-testid="docker-images-live-empty-state">
                  {executionMode === 'live' && !liveSnapshotLoaded
                    ? '尚未获取到 Docker 本地镜像列表，请刷新重试。'
                    : '当前暂无本地 Docker 镜像。'}
                </div>
              ) : null}
              {sortedImages.map((img) => (
                <div
                  key={img.id}
                  className="hg-dm-docker-row"
                  data-testid={`docker-image-row-${img.repository}`}
                >
                  <div className="hg-dm-docker-main">
                    <div className="hg-dm-docker-title-row">
                      <span className="hg-dm-docker-name">
                        {img.repository}:{img.tag}
                      </span>
                      <span
                        className={`hg-dm-status-pill ${
                          img.inUse ? 'hg-pill-ok' : 'hg-pill-neutral'
                        }`}
                      >
                        {img.inUse ? '使用中' : '未挂载'}
                      </span>
                    </div>
                    <div className="hg-dm-docker-meta hg-tabular-nums">
                      <span>镜像 ID：{img.id}</span>
                      <span>·</span>
                      <span>{img.pulledAtLabel}</span>
                      <span>·</span>
                      <span>{img.createdAtLabel}</span>
                    </div>
                  </div>
                  <div className="hg-dm-docker-stat-cell hg-tabular-nums">
                    <span>体积</span>
                    <strong>{img.sizeText}</strong>
                  </div>
                  {!img.inUse ? (
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm hg-btn-danger"
                      disabled={mutationBusy}
                      onClick={() => void handleRemoveImage(img)}
                      data-testid={`docker-image-remove-${img.repository}`}
                    >
                      删除镜像
                    </button>
                  ) : null}
                </div>
              ))}
            </div>
          </div>
        ) : null}

        {/* Tab 3: Compose */}
        {activeTab === 'compose' ? (
          <div className="hg-workbench-stack" data-testid="docker-compose-view">
            {/* Collapsible Host-Level Privilege Control Panel (Collapsed by default when DISABLED) */}
            <div className="hg-modal-info-box" data-testid="docker-host-privilege-panel">
              <div className="hg-wb-toolbar">
                <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8 }}>
                  <span style={{ fontWeight: 600 }}>宿主级权限模式（需 root SSH 审批）</span>
                  <span
                    className={`hg-dm-status-pill ${
                      hostPrivilege?.state === 'ENABLED'
                        ? 'hg-pill-danger'
                        : hostPrivilege?.state === 'PENDING'
                          ? 'hg-pill-warn'
                          : 'hg-pill-neutral'
                    }`}
                  >
                    {hostPrivilege?.state === 'ENABLED'
                      ? '当前：已开启'
                      : hostPrivilege?.state === 'PENDING'
                        ? '当前：等待 SSH 批准'
                        : '当前：普通编排模式（默认）'}
                  </span>
                </div>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  onClick={() => setHostPrivPanelOpen((prev) => !prev)}
                  data-testid="docker-host-privilege-panel-toggle"
                >
                  <span>{hostPrivPanelOpen ? '收起说明' : '查看说明与权限管理'}</span>
                </button>
              </div>
              {hostPrivPanelOpen ? (
                <div className="hg-workbench-stack" style={{ marginTop: 10 }}>
                  <p style={{ margin: 0, fontSize: 13, color: 'var(--text-secondary)' }}>
                    开启后将允许在 Compose 中使用特权模式（privileged）、宿主机网络与命名空间、硬件设备直通、内核能力（cap_add）、数据池外目录挂载，以及自定义来源的 Compose 引擎。每次高权限部署前仍会弹出二次风险核对；/data/docker、/nas/pool0/*/bak 与 miot_central 系统核心容器始终禁止触碰。
                  </p>
                  <p style={{ margin: 0, fontSize: 13, color: 'var(--text-secondary)' }}>
                    安全提醒：赋予容器特权模式或挂载 Docker Socket 后，容器内进程可具备接近宿主机 root 的控制能力，甚至可能以 root 身份在 NAS 上执行任意命令。关闭该模式只会阻止后续高权限操作与非官方引擎，不会自动停止运行中的容器。
                  </p>
                  <div className="hg-wb-actions">
                    {hostPrivilege?.state === 'ENABLED' ? (
                      <button
                        id="docker-host-privilege-panel-revoke-btn"
                        type="button"
                        className="hg-btn hg-btn-sm hg-btn-danger"
                        disabled={mutationBusy}
                        onClick={() =>
                          void handleOpenHostPrivilegeRevokeModal(
                            'docker-host-privilege-panel-revoke-btn',
                          )
                        }
                        data-testid="docker-host-privilege-panel-revoke-btn"
                      >
                        <span>关闭并恢复普通模式</span>
                      </button>
                    ) : hostPrivilege?.state === 'PENDING' ? (
                      <>
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          disabled={mutationBusy}
                          onClick={() =>
                            void handleCopySshCommand(
                              hostPrivilege.sshApproveCommand,
                              'root SSH 授权命令',
                            )
                          }
                        >
                          <span>复制 SSH 授权命令</span>
                        </button>
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          disabled={mutationBusy}
                          onClick={() => void handleCancelPendingHostPrivilege()}
                        >
                          <span>取消申请</span>
                        </button>
                      </>
                    ) : (
                      <button
                        id="docker-host-privilege-request-btn"
                        type="button"
                        className="hg-btn hg-btn-sm hg-btn-primary"
                        disabled={mutationBusy}
                        onClick={() => void handleOpenHostPrivilegeRequestModal()}
                        data-testid="docker-host-privilege-request-btn"
                      >
                        <span>申请开启宿主级权限</span>
                      </button>
                    )}
                  </div>
                </div>
              ) : null}
            </div>

            {/* Compose Engine Status & On-Demand Managed Installer */}
            <div className="hg-modal-info-box" data-testid="docker-compose-engine-panel">
              <div className="hg-wb-toolbar">
                <div>
                  <h4 className="hg-dm-panel-title">
                      {executionMode === 'demo'
                      ? 'Compose 引擎 · 演示预览（v2.40.3）'
                      : !liveSnapshotLoaded || !composeEngine
                        ? 'Compose 引擎 · 正在探测本地运行环境'
                        : composeEngine.source === 'native_plugin'
                          ? `Compose 引擎 · 原生插件已就绪${composeEngine.version ? ` (${composeEngine.version})` : ''}`
                          : composeEngine.source === 'managed_binary'
                            ? `Compose 引擎 · 受管引擎已就绪${composeEngine.version ? ` (${composeEngine.version})` : ''}`
                            : composeEngine.source === 'external_binary'
                              ? `Compose 引擎 · 外部二进制已就绪${composeEngine.version ? ` (${composeEngine.version})` : ''}`
                              : composeEngine.managedInstalled &&
                                  composeEngine.managedTrusted === false
                                ? 'Compose 引擎 · 受管二进制未通过可信摘要校验（已禁止执行）'
                                : `Compose 引擎 · 未安装（推荐在线安装官方 ARM64 ${composeEngine.defaultRelease.version}）`}
                  </h4>
                  {executionMode === 'live' && composeEngine ? (
                    <div
                      className="hg-status-strip"
                      style={{ marginTop: 8, marginBottom: 0, padding: '6px 10px' }}
                    >
                      {composeEngine.available ? (
                        <>
                          <span className="hg-status-chip hg-tabular-nums">
                            路径：{composeEngine.binaryPath}
                          </span>
                          {composeEngine.managedDigestTrustSource ? (
                            <span className="hg-status-chip">
                              摘要来源：{formatDigestTrustLabel(composeEngine.managedDigestTrustSource)}
                            </span>
                          ) : null}
                        </>
                      ) : composeEngine.managedInstalled && composeEngine.managedTrusted === false ? (
                        <span className="hg-status-chip" style={{ color: 'var(--status-danger-text)' }}>
                          {composeEngine.managedUntrustedReason ||
                            '当前受管 Compose 二进制未匹配官方可信 SHA-256，已禁止执行。'}
                        </span>
                      ) : (
                        <span className="hg-status-chip hg-tabular-nums">
                          目标版本：{composeEngine.defaultRelease.version}（ARM64）
                        </span>
                      )}
                    </div>
                  ) : null}
                </div>
                <div className="hg-wb-actions">
                  <button
                    type="button"
                    className="hg-btn hg-btn-primary"
                    disabled={Boolean(activeComposeEngineOp) || mutationBusy}
                    onClick={() => void handleInstallComposeEngine('official')}
                    data-testid="docker-compose-engine-install-official"
                  >
                    <HyperGlassIcon name="download-install" size={14} />
                    <span>
                      {activeComposeEngineOp
                        ? '正在安装受管引擎…'
                        : composeEngine?.managedInstalled
                          ? `重新安装官方 ${composeEngine.defaultRelease.version}`
                          : `安装官方 ${composeEngine?.defaultRelease.version ?? 'v2.40.3'}`}
                    </span>
                  </button>
                  <button
                    type="button"
                    className="hg-btn"
                    disabled={Boolean(activeComposeEngineOp) || mutationBusy}
                    onClick={() => setComposeCustomOpen((prev) => !prev)}
                    data-testid="docker-compose-engine-custom-toggle"
                  >
                    <span>{composeCustomOpen ? '收起镜像源' : '自定义 HTTPS 镜像源'}</span>
                  </button>
                  {composeEngine?.canUninstallManaged ? (
                    <button
                      type="button"
                      className="hg-btn hg-btn-danger"
                      disabled={Boolean(activeComposeEngineOp) || mutationBusy}
                      onClick={() => void handleUninstallComposeEngine()}
                      data-testid="docker-compose-engine-uninstall"
                    >
                      <HyperGlassIcon name="close" size={14} />
                      <span>卸载受管引擎</span>
                    </button>
                  ) : null}
                </div>
              </div>
              {visibleComposeEngineOps.length > 0 ? (
                <div className="hg-workbench-stack" style={{ marginTop: 10 }}>
                  {visibleComposeEngineOps.map((op) => (
                    <OperationProgressCard
                      key={op.operationId}
                      operation={op}
                      onDismiss={handleDismissOperation}
                      testId="docker-compose-engine-operation-card"
                    />
                  ))}
                </div>
              ) : null}
              {composeCustomOpen ? (
                <div
                  className="hg-workbench-stack"
                  style={{ marginTop: 12 }}
                  data-testid="docker-compose-engine-custom-form"
                >
                  <div>
                    <label className="hg-field-label" htmlFor="docker-compose-custom-url">
                      自定义 HTTPS 镜像地址（仅允许公网 https://，严禁 HTTP 或内网地址）
                    </label>
                    <input
                      id="docker-compose-custom-url"
                      type="url"
                      className="hg-input hg-tabular-nums"
                      placeholder="https://github.com/docker/compose/releases/download/v2.40.3/docker-compose-linux-aarch64"
                      value={composeCustomUrl}
                      disabled={Boolean(activeComposeEngineOp) || mutationBusy}
                      onChange={(e) => setComposeCustomUrl(e.target.value)}
                      data-testid="docker-compose-custom-url-input"
                    />
                  </div>
                  <div>
                    <label className="hg-field-label" htmlFor="docker-compose-custom-sha256">
                      预期 SHA-256 校验摘要（可选；若上游提供摘要建议优先填写）
                    </label>
                    <input
                      id="docker-compose-custom-sha256"
                      type="text"
                      className="hg-input hg-tabular-nums"
                      placeholder="普通模式仅允许官方可信 SHA-256；宿主级模式留空将计算并记录落盘 SHA-256 仅防篡改，不验证发布者真实性"
                      value={composeCustomSha256}
                      disabled={Boolean(activeComposeEngineOp) || mutationBusy}
                      onChange={(e) => setComposeCustomSha256(e.target.value)}
                      data-testid="docker-compose-custom-sha256-input"
                    />
                  </div>
                  <div className="hg-wb-actions">
                    <button
                      type="button"
                      className="hg-btn hg-btn-primary"
                      disabled={Boolean(activeComposeEngineOp) || mutationBusy || !composeCustomUrl.trim()}
                      onClick={() => void handleInstallComposeEngine('custom')}
                      data-testid="docker-compose-engine-install-custom"
                    >
                      <span>{activeComposeEngineOp ? '正在安装自定义引擎…' : '从 HTTPS 镜像源安装受管引擎'}</span>
                    </button>
                  </div>
                </div>
              ) : null}
            </div>
            <div className="hg-modal-info-box hg-compose-editor-card">
              <div className="hg-wb-toolbar">
                <div>
                  <h4 className="hg-dm-panel-title">
                    {executionMode === 'demo'
                      ? 'media-stack · docker-compose.yml'
                      : composeStackName.trim()
                        ? `${composeStackName.trim()} · docker-compose.yml`
                        : 'Compose 编排配置 · docker-compose.yml'}
                  </h4>
                </div>
                <div className="hg-wb-actions">
                  <button
                    type="button"
                    className="hg-btn hg-btn-primary"
                    disabled={(executionMode === 'live' && !composeYaml.trim()) || Boolean(activePullOrComposeOp) || mutationBusy}
                    onClick={() => void handleDeployCompose()}
                    data-testid="docker-compose-deploy-btn"
                  >
                    <HyperGlassIcon name="check-circle" size={15} />
                    <span>{activePullOrComposeOp?.kind === 'compose_up' ? '正在部署编排…' : '验证并部署 Compose'}</span>
                  </button>
                </div>
              </div>
              {visibleComposeUpOps.length > 0 ? (
                <div className="hg-workbench-stack">
                  {visibleComposeUpOps.map((op) => (
                    <OperationProgressCard
                      key={op.operationId}
                      operation={op}
                      onDismiss={handleDismissOperation}
                      testId="docker-compose-up-operation-card"
                    />
                  ))}
                </div>
              ) : null}
              <div>
                <label className="hg-field-label" htmlFor="docker-compose-stack-name-input">
                  编排栈名称（stackName，留空时将尝试从 YAML 顶层 name 字段提取）
                </label>
                <input
                  id="docker-compose-stack-name-input"
                  type="text"
                  className="hg-input hg-tabular-nums"
                  placeholder="例如 media-stack（仅允许小写字母、数字、连字符和下划线）"
                  value={composeStackName}
                  onChange={(e) => setComposeStackName(e.target.value)}
                  data-testid="docker-compose-stack-name-input"
                />
              </div>
              {executionMode === 'live' &&
              (composeStacks.some((s) => s.pendingUpdate) || unconfirmedComposeDeployments.length > 0) ? (
                <div className="hg-modal-info-box" data-testid="docker-compose-unconfirmed-list">
                  待核对 Compose 候选更新/未提交部署：
                  {unconfirmedComposeDeployments.length > 0
                    ? unconfirmedComposeDeployments
                        .map((u) => `${u.name}（${u.kind === 'update' ? '更新待确认' : '新建待确认'}）`)
                        .join('、')
                    : composeStacks
                        .filter((s) => s.pendingUpdate)
                        .map((s) => `${s.name}（更新待确认）`)
                        .join('、')}
                </div>
              ) : null}
              <textarea
                className="hg-recessed-code"
                value={composeYaml}
                onChange={(e) => setComposeYaml(e.target.value)}
                placeholder={executionMode === 'live' ? '粘贴或输入 docker-compose.yml 配置内容…' : undefined}
                aria-label="Docker Compose YAML 编辑器"
                rows={11}
              />
            </div>
          </div>
        ) : null}

        {/* Tab 4: Volumes & Networks */}
        {activeTab === 'volumes' ? (
          <div className="hg-wb-grid-2" data-testid="docker-volumes-view">
            {/* Persistent Volumes Card */}
            <div className="hg-dm-drive-card hg-docker-topology-card" data-testid="docker-volumes-card">
              <div className="hg-docker-topology-head">
                <div className="hg-dm-panel-title-wrap">
                  <span className="hg-dm-section-icon">
                    <HyperGlassIcon name="volume-disk" size={17} />
                  </span>
                  <span className="hg-dm-drive-model">持久化存储卷</span>
                  <span
                    className="hg-dm-status-pill hg-pill-system hg-tabular-nums"
                    data-testid="docker-volumes-count"
                  >
                    {executionMode === 'live' && !liveSnapshotLoaded ? '未获取' : `${volumes.length} 个`}
                  </span>
                </div>
                <button
                  id="docker-open-create-volume-btn"
                  type="button"
                  className="hg-btn hg-btn-sm hg-btn-primary"
                  disabled={mutationBusy || (executionMode === 'live' && !liveSnapshotLoaded)}
                  onClick={handleOpenCreateVolumeModal}
                  data-testid="docker-open-create-volume-btn"
                >
                  <HyperGlassIcon name="plus" size={14} />
                  <span>新建存储卷</span>
                </button>
              </div>

              {volumes.length === 0 ? (
                executionMode === 'live' && !liveSnapshotLoaded ? (
                  <div className="hg-modal-info-box" data-testid="docker-volumes-live-empty-state">
                    尚未获取到真实 Docker 存储卷快照（Docker 守护进程不可用或未加载）。
                  </div>
                ) : (
                  <div className="hg-modal-info-box" data-testid="docker-volumes-empty-state">
                    当前暂无持久化存储卷（0 个），可点击右上角「新建存储卷」创建。
                  </div>
                )
              ) : (
                <div className="hg-docker-topology-list" data-testid="docker-volumes-list">
                  {volumes.map((vol) => {
                    const deleteBlocked = vol.protected || vol.inUse;
                    const deleteTitle = vol.protected
                      ? vol.protectedReason || '受保护存储卷禁止删除'
                      : vol.inUse
                        ? `仍有容器挂载此卷（含已停止容器）：${vol.containers.join('、')}`
                        : `删除存储卷 ${vol.name}`;
                    return (
                      <div
                        key={vol.name}
                        className={`hg-docker-topology-item ${vol.protected ? 'is-system' : ''}`}
                        data-testid={`docker-volume-row-${vol.name}`}
                      >
                        <div className="hg-docker-topology-item-head">
                          <div className="hg-docker-topology-title-group">
                            <span className="hg-docker-topology-name" title={vol.name}>
                              {vol.name}
                            </span>
                            <span className="hg-dm-status-pill hg-pill-neutral">{vol.driver}</span>
                            <span
                              className={`hg-dm-status-pill hg-tabular-nums ${
                                vol.inUse ? 'hg-pill-ok' : 'hg-pill-standby'
                              }`}
                            >
                              {vol.inUse ? `使用中 (${vol.containers.length})` : '未占用'}
                            </span>
                            {vol.protected ? (
                              <span
                                className="hg-dm-status-pill hg-pill-system"
                                title={vol.protectedReason || '受保护存储卷'}
                              >
                                受保护
                              </span>
                            ) : null}
                          </div>
                          <button
                            id={`docker-remove-volume-btn-${vol.name}`}
                            type="button"
                            className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                            disabled={mutationBusy || deleteBlocked}
                            title={deleteTitle}
                            onClick={() =>
                              handleOpenRemoveTopologyModal({ kind: 'volume', volume: vol })
                            }
                            data-testid={`docker-volume-remove-${vol.name}`}
                          >
                            删除
                          </button>
                        </div>

                        <div className="hg-docker-topology-meta hg-tabular-nums">
                          <span
                            className="hg-docker-topology-path"
                            title={vol.mountpoint || '未报告挂载点路径'}
                          >
                            挂载点：{vol.mountpoint || '--'}
                          </span>
                          {vol.containers.length > 0 ? (
                            <span
                              className="hg-docker-topology-note"
                              title={vol.containers.join('、')}
                            >
                              关联容器（含已停止）：{vol.containers.join('、')}
                            </span>
                          ) : null}
                          {vol.protected && vol.protectedReason ? (
                            <span className="hg-docker-topology-note is-protected">
                              {vol.protectedReason}
                            </span>
                          ) : null}
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>

            {/* Docker Networks Card */}
            <div className="hg-dm-drive-card hg-docker-topology-card" data-testid="docker-networks-card">
              <div className="hg-docker-topology-head">
                <div className="hg-dm-panel-title-wrap">
                  <span className="hg-dm-section-icon">
                    <HyperGlassIcon name="network-virtual" size={17} />
                  </span>
                  <span className="hg-dm-drive-model">Docker 网络</span>
                  <span
                    className="hg-dm-status-pill hg-pill-system hg-tabular-nums"
                    data-testid="docker-networks-count"
                  >
                    {executionMode === 'live' && !liveSnapshotLoaded ? '未获取' : `${networks.length} 个`}
                  </span>
                </div>
                <button
                  id="docker-open-create-network-btn"
                  type="button"
                  className="hg-btn hg-btn-sm hg-btn-primary"
                  disabled={mutationBusy || (executionMode === 'live' && !liveSnapshotLoaded)}
                  onClick={handleOpenCreateNetworkModal}
                  data-testid="docker-open-create-network-btn"
                >
                  <HyperGlassIcon name="plus" size={14} />
                  <span>新建网络</span>
                </button>
              </div>

              {networks.length === 0 ? (
                executionMode === 'live' && !liveSnapshotLoaded ? (
                  <div className="hg-modal-info-box" data-testid="docker-networks-live-empty-state">
                    尚未获取到真实 Docker 网络拓扑快照（Docker 守护进程不可用或未加载）。
                  </div>
                ) : (
                  <div className="hg-modal-info-box" data-testid="docker-networks-empty-state">
                    当前暂无 Docker 网络（0 个），可点击右上角「新建网络」创建。
                  </div>
                )
              ) : (
                <div className="hg-docker-topology-list" data-testid="docker-networks-list">
                  {networks.map((net) => {
                    const deleteBlocked = net.protected || net.inUse;
                    const deleteTitle = net.protected
                      ? net.protectedReason || '系统或受保护网络禁止删除'
                      : net.inUse
                        ? `仍有容器连接此网络（含已停止容器）：${net.containers.join('、')}`
                        : `删除网络 ${net.name}`;
                    const shortNetId = net.id ? net.id.slice(0, 12) : '--';
                    return (
                      <div
                        key={net.id || net.name}
                        className={`hg-docker-topology-item ${net.protected ? 'is-system' : ''}`}
                        data-testid={`docker-network-row-${net.name}`}
                      >
                        <div className="hg-docker-topology-item-head">
                          <div className="hg-docker-topology-title-group">
                            <span className="hg-docker-topology-name" title={net.name}>
                              {net.name}
                            </span>
                            <span className="hg-dm-status-pill hg-pill-neutral">{net.driver}</span>
                            {net.internal ? (
                              <span className="hg-dm-status-pill hg-pill-warn">仅内部</span>
                            ) : null}
                            <span
                              className={`hg-dm-status-pill hg-tabular-nums ${
                                net.inUse ? 'hg-pill-ok' : 'hg-pill-standby'
                              }`}
                            >
                              {net.inUse ? `已连接 (${net.containers.length})` : '未占用'}
                            </span>
                            {net.protected ? (
                              <span
                                className="hg-dm-status-pill hg-pill-system"
                                title={net.protectedReason || '系统或受保护网络'}
                              >
                                受保护
                              </span>
                            ) : null}
                          </div>
                          <button
                            id={`docker-remove-network-btn-${net.name}-${shortNetId}`}
                            type="button"
                            className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                            disabled={mutationBusy || deleteBlocked}
                            title={deleteTitle}
                            onClick={() =>
                              handleOpenRemoveTopologyModal({ kind: 'network', network: net })
                            }
                            data-testid={`docker-network-remove-${net.name}`}
                          >
                            删除
                          </button>
                        </div>

                        <div className="hg-docker-topology-meta hg-tabular-nums">
                          <span>
                            子网：{net.subnet || '未报告'}
                            {net.gateway ? ` · 网关：${net.gateway}` : ''}
                          </span>
                          <span className="hg-docker-topology-path" title={net.id || net.name}>
                            网络 ID：{shortNetId}
                          </span>
                          {net.containers.length > 0 ? (
                            <span
                              className="hg-docker-topology-note"
                              title={net.containers.join('、')}
                            >
                              关联容器（含已停止）：{net.containers.join('、')}
                            </span>
                          ) : null}
                          {net.protected && net.protectedReason ? (
                            <span className="hg-docker-topology-note is-protected">
                              {net.protectedReason}
                            </span>
                          ) : null}
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          </div>
        ) : null}
      </section>

      {/* 3-Zone Container Logs Modal */}
      <HyperGlassModal
        isOpen={logContainer !== null}
        modalId="docker-logs-modal"
        title={logContainer ? `容器实时日志 · ${logContainer.name}` : '容器实时日志'}
        subtitle={logContainer ? `镜像：${logContainer.image}` : undefined}
        size="wide"
        triggerElementId={logContainer ? `docker-logs-btn-${logContainer.name}` : undefined}
        backdropTestId="docker-logs-modal"
        closeAriaLabel="关闭日志弹窗"
        onClose={handleCloseLogsModal}
        footer={({ onRequestClose }) => (
          <button type="button" className="hg-btn" onClick={onRequestClose}>
            关闭
          </button>
        )}
      >
        {logContainer ? (
          <pre className="hg-recessed-code hg-tabular-nums" data-testid="docker-logs-output">
            {executionMode === 'demo'
              ? `[2026-11-09 08:15:02] INFO  Starting container ${logContainer.name} (${logContainer.id})\n[2026-11-09 08:15:03] INFO  Listening on ${logContainer.ports}\n[2026-11-09 08:16:10] INFO  Healthcheck passed (restartPolicy=${logContainer.restartPolicy})\n[2026-11-09 08:20:00] INFO  Memory footprint stable at ${logContainer.memoryText}`
              : liveLogsLoading
                ? '正在读取容器实时日志…'
                : (liveLogsText ?? '尚未连接到容器实时日志接口，暂无法读取容器日志。')}
          </pre>
        ) : null}
      </HyperGlassModal>

      {/* 3-Zone Out-of-Band Host-Privilege Request Modal (3s countdown + mandatory ack checkbox) */}
      <HyperGlassModal
        isOpen={hostPrivRequestModal.open}
        modalId="docker-host-priv-request-modal"
        title="开启宿主级权限模式"
        subtitle="提交申请后将生成一次性授权码，还需在 NAS 的 root SSH 终端批准后才会生效"
        size="wide"
        triggerElementId="docker-host-privilege-request-btn"
        closeDisabled={hostPrivRequestModal.submitting}
        backdropTestId="docker-host-privilege-request-modal"
        dialogTestId="docker-host-privilege-request-dialog"
        closeAriaLabel="关闭开启宿主级权限弹窗"
        onClose={handleCloseHostPrivRequestModal}
        footer={({ onRequestClose }) => {
          const canSubmit = canSubmitHostPrivilegeRequest({
            hasChallenge: Boolean(hostPrivRequestModal.challenge),
            invalidated: hostPrivRequestModal.invalidated,
            expired: hostPrivRequestModal.expired,
            countdownRemainingSec: hostPrivRequestModal.countdownRemainingSec,
            checkboxChecked: hostPrivRequestModal.checkboxChecked,
            confirmAcked: hostPrivRequestModal.confirmAcked,
            confirmSending: hostPrivRequestModal.confirmSending,
            submitting: hostPrivRequestModal.submitting,
          });
          const submitLabel = hostPrivRequestModal.loading
            ? '正在准备申请…'
            : hostPrivRequestModal.submitting
              ? '正在提交申请…'
              : hostPrivRequestModal.countdownRemainingSec > 0
                ? `确认申请 (${hostPrivRequestModal.countdownRemainingSec}s)`
                : '确认申请';
          return (
            <>
              <button
                type="button"
                className="hg-btn"
                disabled={hostPrivRequestModal.submitting}
                onClick={onRequestClose}
                data-testid="docker-host-privilege-request-cancel-btn"
              >
                取消
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-danger"
                disabled={!canSubmit}
                onClick={() => void handleSubmitHostPrivilegeRequest()}
                data-testid="docker-host-privilege-request-submit-btn"
              >
                {submitLabel}
              </button>
            </>
          );
        }}
      >
        <div className="hg-workbench-stack" style={{ gap: 12 }}>
          <div className="hg-modal-danger-box" role="alert">
            <div style={{ fontWeight: 600, marginBottom: 4 }}>高风险操作提醒</div>
            <div>
              开启宿主级权限模式将放宽常规容器隔离。一旦在后续编排中启用特权模式（privileged）、挂载 Docker Socket 或敏感系统目录，容器内进程将可能获得等同于宿主机 root 的控制能力，
              <strong>甚至能够以 root 身份在 NAS 上执行任意命令</strong>
              ，从而绕过管理界面的安全限制。
            </div>
          </div>

          <div className="hg-modal-info-box" style={{ lineHeight: 1.6 }}>
            <div>
              <strong>开启后会发生什么：</strong>
              <span>
                允许部署包含特权模式（privileged）、宿主机网络与命名空间（host / pid / ipc）、设备节点直通、内核能力（cap_add）以及数据池外目录挂载的 Compose 配置，也允许安装并使用非官方自定义来源的 Compose 引擎。
              </span>
            </div>
            <div style={{ marginTop: 8 }}>
              <strong>仍保留的保护与生效方式：</strong>
              <span>
                每次高权限操作执行前仍会再次弹窗核对；/data/docker、/nas/pool0/*/bak 与系统核心容器 miot_central 始终禁止触碰。本次点击确认后仅进入等待批准状态，还需在 10 分钟内通过 root SSH 执行授权命令才会正式开启。
              </span>
            </div>
          </div>

          <div className="hg-modal-info-box">
            <HyperGlassCheckbox
              id="docker-host-priv-ack-checkbox"
              checked={hostPrivRequestModal.checkboxChecked}
              disabled={
                hostPrivRequestModal.loading ||
                hostPrivRequestModal.invalidated ||
                hostPrivRequestModal.expired ||
                hostPrivRequestModal.submitting
              }
              onChange={(checked) => void handleHostPrivRequestCheckboxChange(checked)}
              label="我已理解启用后会产生的权限变化，知晓该操作可能带来的风险，并自愿承担由此可能导致的不利后果"
              testId="docker-host-priv-ack-checkbox"
            />
          </div>

          {hostPrivRequestModal.error || hostPrivRequestModal.invalidated || hostPrivRequestModal.expired ? (
            <div
              className="hg-modal-danger-box"
              role="alert"
              data-testid="docker-host-privilege-request-error"
            >
              {hostPrivRequestModal.error ||
                '本次申请凭证已失效或过期，请关闭弹窗后重新发起申请。'}
            </div>
          ) : null}
        </div>
      </HyperGlassModal>

      {/* 3-Zone Host-Privilege Revoke Confirmation Modal (1s countdown, no checkbox) */}
      <HyperGlassModal
        isOpen={hostPrivRevokeModal.open}
        modalId="docker-host-priv-revoke-modal"
        title="关闭宿主级权限模式"
        subtitle="确认后将立即切回普通编排模式"
        triggerElementId={hostPrivRevokeModal.triggerElementId}
        closeDisabled={hostPrivRevokeModal.submitting}
        backdropTestId="docker-host-privilege-revoke-modal"
        dialogTestId="docker-host-privilege-revoke-dialog"
        closeAriaLabel="关闭退出宿主级权限确认弹窗"
        onClose={handleCloseHostPrivRevokeModal}
        footer={({ onRequestClose }) => {
          const canSubmit = canSubmitHostPrivilegeRevoke({
            hasChallenge: Boolean(hostPrivRevokeModal.challenge),
            invalidated: hostPrivRevokeModal.invalidated,
            expired: hostPrivRevokeModal.expired,
            countdownRemainingSec: hostPrivRevokeModal.countdownRemainingSec,
            submitting: hostPrivRevokeModal.submitting,
          });
          const submitLabel = hostPrivRevokeModal.loading
            ? '正在准备…'
            : hostPrivRevokeModal.submitting
              ? '正在关闭…'
              : hostPrivRevokeModal.countdownRemainingSec > 0
                ? `确认关闭 (${hostPrivRevokeModal.countdownRemainingSec}s)`
                : '确认关闭';
          return (
            <>
              <button
                type="button"
                className="hg-btn"
                disabled={hostPrivRevokeModal.submitting}
                onClick={onRequestClose}
                data-testid="docker-host-privilege-revoke-cancel-btn"
              >
                取消
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-danger"
                disabled={!canSubmit}
                onClick={() => void handleSubmitHostPrivilegeRevoke()}
                data-testid="docker-host-privilege-revoke-submit-btn"
              >
                {submitLabel}
              </button>
            </>
          );
        }}
      >
        <div className="hg-workbench-stack" style={{ gap: 12 }}>
          <div className="hg-modal-info-box" style={{ lineHeight: 1.6 }}>
            <div>
              <strong>关闭宿主级权限模式后：</strong>
            </div>
            <ul style={{ margin: '6px 0 0 18px', padding: 0 }}>
              <li>立即恢复普通编排隔离规则，后续无法再部署包含特权模式、宿主机网络、设备直通、内核能力或数据池外目录挂载的 Compose 配置；</li>
              <li>此前通过自定义来源安装的第三方 Compose 引擎将被立即禁止执行（磁盘文件仍会保留，重新开启后可恢复使用），官方可信引擎不受影响；</li>
              <li>
                <strong>当前正在运行中的容器不会被自动停止或删除</strong>
                ；若后续需要再次开启，需重新提交申请并通过 root SSH 批准。
              </li>
            </ul>
          </div>

          {hostPrivRevokeModal.error || hostPrivRevokeModal.invalidated || hostPrivRevokeModal.expired ? (
            <div
              className="hg-modal-danger-box"
              role="alert"
              data-testid="docker-host-privilege-revoke-error"
            >
              {hostPrivRevokeModal.error ||
                '本次确认凭证已失效或过期，请关闭弹窗后重新打开再试。'}
            </div>
          ) : null}
        </div>
      </HyperGlassModal>

      {/* 3-Zone Host-Privilege Risk Confirmation Modal */}
      <HyperGlassModal
        isOpen={hostPrivConfirm !== null}
        modalId="docker-host-priv-confirm-modal"
        title="确认宿主级高权限操作"
        subtitle={hostPrivConfirm?.payload.message}
        size="wide"
        closeDisabled={mutationBusy}
        backdropTestId="docker-host-privilege-confirm-modal"
        closeAriaLabel="关闭宿主级高风险确认弹窗"
        onClose={handleCloseHostPrivConfirmModal}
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
              onClick={() => void handleConfirmHostPrivilegeSubmit()}
              data-testid="docker-host-privilege-confirm-submit"
            >
              我已了解风险并确认执行
            </button>
          </>
        )}
      >
        {hostPrivConfirm ? (
          <>
            <div className="hg-modal-danger-box" role="alert">
              {hostPrivConfirm.payload.warning}
            </div>

            {hostPrivConfirm.payload.actionKind === 'compose_engine_install' ? (
              <div className="hg-modal-info-box">
                <div>
                  <strong>目标下载地址：</strong>
                  <span className="hg-tabular-nums" style={{ wordBreak: 'break-all' }}>
                    {hostPrivConfirm.payload.url || composeCustomUrl}
                  </span>
                </div>
                {hostPrivConfirm.payload.actualSha256 ? (
                  <div style={{ marginTop: 4 }}>
                    <strong>实测 SHA-256（将记录防篡改）：</strong>
                    <code className="hg-tabular-nums" style={{ wordBreak: 'break-all' }}>
                      {hostPrivConfirm.payload.actualSha256}
                    </code>
                  </div>
                ) : null}
                {hostPrivConfirm.payload.requestedSha256 ? (
                  <div style={{ marginTop: 4 }}>
                    <strong>用户提供 SHA-256：</strong>
                    <code className="hg-tabular-nums" style={{ wordBreak: 'break-all' }}>
                      {hostPrivConfirm.payload.requestedSha256}
                    </code>
                  </div>
                ) : null}
                {hostPrivConfirm.payload.digestTrustSource ? (
                  <div style={{ marginTop: 4 }}>
                    <strong>信任语义标签：</strong>
                    <span>{formatDigestTrustLabel(hostPrivConfirm.payload.digestTrustSource)}</span>
                  </div>
                ) : null}
              </div>
            ) : null}

            <div className="hg-workbench-stack" style={{ marginTop: 12 }}>
              {hostPrivConfirm.payload.findings.map((finding) => (
                <div key={finding.category} className="hg-modal-info-box">
                  <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8 }}>
                    <strong>{finding.title}</strong>
                    <span
                      className={`hg-dm-status-pill ${
                        finding.highRisk ? 'hg-pill-danger' : 'hg-pill-warn'
                      }`}
                    >
                      {finding.highRisk ? '高影响能力' : '扩展能力'}
                    </span>
                  </div>
                  {finding.summary ? (
                    <div style={{ marginTop: 4, fontSize: 12.5 }}>{finding.summary}</div>
                  ) : null}
                  {finding.items.length > 0 ? (
                    <ul style={{ margin: '6px 0 0 18px', padding: 0, fontSize: 12.5 }}>
                      {finding.items.map((item) => (
                        <li key={item} style={{ wordBreak: 'break-all' }}>
                          {item}
                        </li>
                      ))}
                    </ul>
                  ) : null}
                </div>
              ))}
            </div>
          </>
        ) : null}
      </HyperGlassModal>

      {/* 3-Zone Create Docker Volume Modal */}
      <HyperGlassModal
        isOpen={createVolumeModalOpen}
        modalId="docker-create-volume-modal"
        title="新建持久化存储卷"
        subtitle="创建一个新的本地命名 Docker 存储卷，供容器挂载或 Compose 编排复用"
        triggerElementId="docker-open-create-volume-btn"
        closeDisabled={mutationBusy}
        backdropTestId="docker-create-volume-modal"
        dialogTestId="docker-create-volume-dialog"
        closeAriaLabel="关闭新建存储卷弹窗"
        onClose={handleCloseCreateVolumeModal}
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
              className="hg-btn hg-btn-primary"
              disabled={mutationBusy || !newVolumeName.trim()}
              onClick={() => void handleCreateVolume()}
              data-testid="docker-create-volume-submit-btn"
            >
              {mutationBusy ? '正在创建…' : '确认创建'}
            </button>
          </>
        )}
      >
        <div className="hg-workbench-stack" style={{ gap: 12 }}>
          {volumeModalError ? (
            <div
              className="hg-modal-danger-box"
              role="alert"
              data-testid="docker-create-volume-error"
            >
              {volumeModalError}
            </div>
          ) : null}
          <div>
            <label className="hg-field-label" htmlFor="docker-create-volume-name-input">
              存储卷名称
            </label>
            <input
              id="docker-create-volume-name-input"
              type="text"
              className="hg-input hg-tabular-nums"
              placeholder="例如：media_cache_vol"
              value={newVolumeName}
              disabled={mutationBusy}
              onChange={(e) => {
                setNewVolumeName(e.target.value);
                if (volumeModalError) {
                  setVolumeModalError(null);
                }
              }}
              data-testid="docker-create-volume-name-input"
            />
            <div className="hg-field-hint">
              须以字母或数字开头，仅允许字母、数字、下划线（_）、点（.）或短横线（-），最长 128 个字符。
            </div>
          </div>
        </div>
      </HyperGlassModal>

      {/* 3-Zone Create Docker Network Modal */}
      <HyperGlassModal
        isOpen={createNetworkModalOpen}
        modalId="docker-create-network-modal"
        title="新建 Docker 网络"
        subtitle="创建隔离的 bridge 桥接网络，可按需配置自定义 IPv4 CIDR 子网、网关与内部隔离模式"
        triggerElementId="docker-open-create-network-btn"
        closeDisabled={mutationBusy}
        backdropTestId="docker-create-network-modal"
        dialogTestId="docker-create-network-dialog"
        closeAriaLabel="关闭新建网络弹窗"
        onClose={handleCloseCreateNetworkModal}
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
              className="hg-btn hg-btn-primary"
              disabled={mutationBusy || !newNetworkName.trim()}
              onClick={() => void handleCreateNetwork()}
              data-testid="docker-create-network-submit-btn"
            >
              {mutationBusy ? '正在创建…' : '确认创建'}
            </button>
          </>
        )}
      >
        <div className="hg-workbench-stack" style={{ gap: 12 }}>
          {networkModalError ? (
            <div
              className="hg-modal-danger-box"
              role="alert"
              data-testid="docker-create-network-error"
            >
              {networkModalError}
            </div>
          ) : null}
          <div>
            <label className="hg-field-label" htmlFor="docker-create-network-name-input">
              网络名称
            </label>
            <input
              id="docker-create-network-name-input"
              type="text"
              className="hg-input hg-tabular-nums"
              placeholder="例如：media_bridge"
              value={newNetworkName}
              disabled={mutationBusy}
              onChange={(e) => {
                setNewNetworkName(e.target.value);
                if (networkModalError) {
                  setNetworkModalError(null);
                }
              }}
              data-testid="docker-create-network-name-input"
            />
            <div className="hg-field-hint">
              须以字母或数字开头，仅允许字母、数字、下划线、点或短横线，不可使用系统保留名称（bridge / host / none / docker_gwbridge / miot_internal）。
            </div>
          </div>
          <div>
            <label className="hg-field-label" htmlFor="docker-create-network-driver-input">
              网络驱动（固定 bridge）
            </label>
            <input
              id="docker-create-network-driver-input"
              type="text"
              className="hg-input"
              value="bridge"
              readOnly
              data-testid="docker-create-network-driver-input"
            />
          </div>
          <div>
            <label className="hg-field-label" htmlFor="docker-create-network-subnet-input">
              IPv4 子网 CIDR（可选）
            </label>
            <input
              id="docker-create-network-subnet-input"
              type="text"
              className="hg-input hg-tabular-nums"
              placeholder="留空由 Docker 自动分配（如 172.28.0.0/16）"
              value={newNetworkSubnet}
              disabled={mutationBusy}
              onChange={(e) => {
                setNewNetworkSubnet(e.target.value);
                if (networkModalError) {
                  setNetworkModalError(null);
                }
              }}
              data-testid="docker-create-network-subnet-input"
            />
          </div>
          <div>
            <label className="hg-field-label" htmlFor="docker-create-network-gateway-input">
              IPv4 网关（可选，须先填写包含它的子网）
            </label>
            <input
              id="docker-create-network-gateway-input"
              type="text"
              className="hg-input hg-tabular-nums"
              placeholder="例如：172.28.0.1"
              value={newNetworkGateway}
              disabled={mutationBusy}
              onChange={(e) => {
                setNewNetworkGateway(e.target.value);
                if (networkModalError) {
                  setNetworkModalError(null);
                }
              }}
              data-testid="docker-create-network-gateway-input"
            />
            <div
              className={`hg-field-hint${
                newNetworkGateway.trim() && !newNetworkSubnet.trim() ? ' is-warn' : ''
              }`}
            >
              {newNetworkGateway.trim() && !newNetworkSubnet.trim()
                ? '填写网关时必须同时填写包含它的 IPv4 CIDR 子网。'
                : '仅在已填写子网网段时可指定该网段内的默认网关地址。'}
            </div>
          </div>
          <HyperGlassCheckbox
            id="docker-create-network-internal-checkbox"
            checked={newNetworkInternal}
            disabled={mutationBusy}
            onChange={setNewNetworkInternal}
            label="仅内部网络（不对外路由，对应 Docker internal=true）"
            testId="docker-create-network-internal-checkbox"
          />
        </div>
      </HyperGlassModal>

      {/* 3-Zone Remove Docker Volume / Network Confirmation Modal */}
      <HyperGlassModal
        isOpen={removeTopologyTarget !== null}
        modalId="docker-remove-topology-modal"
        title={removeTopologyTarget?.kind === 'volume' ? '确认删除 Docker 存储卷' : '确认删除 Docker 网络'}
        subtitle="删除操作将从 Docker 守护进程移除对应配置，请先核对目标详情与占用状态"
        closeDisabled={mutationBusy}
        backdropTestId="docker-remove-topology-modal"
        dialogTestId="docker-remove-topology-dialog"
        closeAriaLabel="关闭删除确认弹窗"
        onClose={handleCloseRemoveTopologyModal}
        footer={({ onRequestClose }) => {
          const item = removeTopologyTarget
            ? removeTopologyTarget.kind === 'volume'
              ? removeTopologyTarget.volume
              : removeTopologyTarget.network
            : null;
          const blocked = Boolean(item && (item.protected || item.inUse));
          return (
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
                disabled={mutationBusy || blocked}
                onClick={() => void handleConfirmRemoveTopology()}
                data-testid="docker-remove-topology-confirm-btn"
              >
                {mutationBusy ? '正在删除…' : '确认删除'}
              </button>
            </>
          );
        }}
      >
        {removeTopologyTarget ? (() => {
          const isVol = removeTopologyTarget.kind === 'volume';
          const item = isVol ? removeTopologyTarget.volume : removeTopologyTarget.network;
          return (
            <div className="hg-workbench-stack" style={{ gap: 12 }}>
              <div className="hg-modal-danger-box" role="alert">
                {isVol
                  ? '删除存储卷后，该命名卷内尚未迁出的文件将随卷一同从 Docker 存储中移除，操作不可撤销。'
                  : '删除 Docker 网络后，依赖此网络名称或自定义子网的编排配置将无法继续使用该网络。'}
              </div>

              <div className="hg-modal-info-box hg-tabular-nums" style={{ overflowWrap: 'anywhere' }}>
                <div>
                  <strong>目标名称：</strong>
                  <span>{item.name}</span>
                </div>
                <div style={{ marginTop: 4 }}>
                  <strong>资源类型：</strong>
                  <span>{isVol ? `持久化存储卷 (${item.driver})` : `Docker 网络 (${item.driver})`}</span>
                </div>
                {isVol ? (
                  <div style={{ marginTop: 4, wordBreak: 'break-all' }}>
                    <strong>挂载路径：</strong>
                    <span>{removeTopologyTarget.volume.mountpoint || '--'}</span>
                  </div>
                ) : (
                  <>
                    <div style={{ marginTop: 4, wordBreak: 'break-all' }}>
                      <strong>网络 ID：</strong>
                      <span>{removeTopologyTarget.network.id || '--'}</span>
                    </div>
                    <div style={{ marginTop: 4 }}>
                      <strong>子网 / 网关：</strong>
                      <span>
                        {removeTopologyTarget.network.subnet || '未报告'}
                        {removeTopologyTarget.network.gateway
                          ? ` · 网关 ${removeTopologyTarget.network.gateway}`
                          : ''}
                        {removeTopologyTarget.network.internal ? ' · 仅内部网络' : ''}
                      </span>
                    </div>
                  </>
                )}
                <div style={{ marginTop: 4 }}>
                  <strong>占用容器（含已停止）：</strong>
                  <span>
                    {item.containers.length > 0 ? item.containers.join('、') : '无关联容器（0 个）'}
                  </span>
                </div>
                {item.protected ? (
                  <div style={{ marginTop: 4 }}>
                    <strong>系统保护原因：</strong>
                    <span>{item.protectedReason || '受保护系统资源，禁止删除'}</span>
                  </div>
                ) : null}
              </div>

              {removeTopologyError ? (
                <div
                  className="hg-modal-danger-box"
                  role="alert"
                  data-testid="docker-remove-topology-error"
                >
                  {removeTopologyError}
                </div>
              ) : null}
            </div>
          );
        })() : null}
      </HyperGlassModal>
    </div>
  );
};
