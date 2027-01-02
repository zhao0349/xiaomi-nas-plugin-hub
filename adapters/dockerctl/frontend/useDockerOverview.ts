import type React from 'react';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  OPERATION_POLL_INTERVAL_MS,
  findConflictingOperation,
  isOperationActive,
  mergeOperationSnapshot,
  normalizeOperationList,
  normalizeOperationSnapshot,
  type OperationSnapshot,
} from '../../../frontend/src/lib/operationState';
import {
  needsNewComposeDigestConfirmation,
  parseHostPrivilegeConfirmPayload,
  type DockerHostPrivilegeStatus,
} from '../../../frontend/src/lib/pluginWorkbenches';
import {
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
} from '../../../frontend/src/lib/workbenchClient';
import type { WorkbenchLoadStatus } from '../../../frontend/src/components/WorkbenchErrorState';
import {
  reconcileComposeDraftAfterDeploy,
  type ComposeDraftState,
  type ComposeSubmittedDraftSnapshot,
} from './composeDraftState';
import { mergeOperationDetails, mergeOverviewOperations } from './dockerOperationState';
import type { HostPrivConfirmState } from './hostPrivilegeModalState';
import {
  normalizeDockerComposeEnginePayload,
  normalizeDockerImagesList,
  normalizeDockerOverviewPayload,
  type DockerComposeEngineStatus,
  type DockerComposeStackItem,
  type DockerContainerItem,
  type DockerImageItem,
  type DockerImageSortOrder,
  type DockerPendingContainerUpgradeItem,
  type DockerUnconfirmedComposeDeploymentItem,
} from './model';
import {
  normalizeDockerNetworksPayload,
  normalizeDockerVolumesPayload,
  type DockerNetworkItem,
  type DockerVolumeItem,
} from './topologyModel';

export interface PendingDockerOpContext {
  kind: 'compose_up' | 'compose_pull' | 'compose_down' | 'compose_engine_install';
  stackName?: string;
  yaml?: string;
  envPayload?: Array<{ key: string; value: string; keepExisting?: boolean }>;
  submittedDraft?: ComposeSubmittedDraftSnapshot;
  customUrl?: string;
  customSha256?: string;
  confirmedSha256?: string;
  confirmHostPrivilege?: boolean;
}

export interface UseDockerOverviewOptions {
  mountedRef: React.MutableRefObject<boolean>;
  overviewControllerRef: React.MutableRefObject<AbortController | null>;
  imagesControllerRef: React.MutableRefObject<AbortController | null>;
  topologyControllerRef: React.MutableRefObject<AbortController | null>;
  composeEngineControllerRef: React.MutableRefObject<AbortController | null>;
  toolbarRefreshSeqRef: React.MutableRefObject<number>;
  overviewSeqRef: React.MutableRefObject<number>;
  imagesSeqRef: React.MutableRefObject<number>;
  topologySeqRef: React.MutableRefObject<number>;
  composeEngineSeqRef: React.MutableRefObject<number>;
  containersRevisionRef: React.MutableRefObject<number>;
  imagesRevisionRef: React.MutableRefObject<number>;
  topologyRevision: React.MutableRefObject<number>;
  composeEngineRevisionRef: React.MutableRefObject<number>;
  hostPrivilegeRevisionRef: React.MutableRefObject<number>;
  imageSortRef: React.MutableRefObject<DockerImageSortOrder>;
  fetchLiveOverviewRef: React.MutableRefObject<(opts?: { clearNoticeOnSuccess?: boolean }) => Promise<boolean>>;
  fetchLiveTopologyRef: React.MutableRefObject<
    (opts?: {
      clearNoticeOnSuccess?: boolean;
      targets?: 'volumes' | 'networks' | 'both';
      silentErrors?: boolean;
    }) => Promise<boolean>
  >;
  recordIncomingOperationRef: React.MutableRefObject<(op: OperationSnapshot) => void>;
  notifActiveCountRef: React.MutableRefObject<number>;
  refreshNotifications: () => Promise<void>;
  scheduleNotificationRefresh: () => void;
  setStatusNotice: (msg: string | null) => void;
  setOverviewError: React.Dispatch<React.SetStateAction<string | null>>;
  setLoadStatus: React.Dispatch<React.SetStateAction<WorkbenchLoadStatus>>;
  setLiveSnapshotLoaded: React.Dispatch<React.SetStateAction<boolean>>;
  setRefreshingOverview: React.Dispatch<React.SetStateAction<boolean>>;
  setRefreshingComposeEngine: React.Dispatch<React.SetStateAction<boolean>>;
  setContainers: React.Dispatch<React.SetStateAction<DockerContainerItem[]>>;
  setImages: React.Dispatch<React.SetStateAction<DockerImageItem[]>>;
  setVolumes: React.Dispatch<React.SetStateAction<DockerVolumeItem[]>>;
  setNetworks: React.Dispatch<React.SetStateAction<DockerNetworkItem[]>>;
  setComposeStacks: React.Dispatch<React.SetStateAction<DockerComposeStackItem[]>>;
  setUnconfirmedComposeDeployments: React.Dispatch<
    React.SetStateAction<DockerUnconfirmedComposeDeploymentItem[]>
  >;
  setPendingContainerUpgrades: React.Dispatch<
    React.SetStateAction<DockerPendingContainerUpgradeItem[]>
  >;
  setComposeEngine: React.Dispatch<React.SetStateAction<DockerComposeEngineStatus | null>>;
  setComposeDraft: React.Dispatch<React.SetStateAction<ComposeDraftState>>;
  setComposeCustomOpen: React.Dispatch<React.SetStateAction<boolean>>;
  setHostPrivConfirm: React.Dispatch<React.SetStateAction<HostPrivConfirmState | null>>;
  applyHostPrivilegeSnapshot: (next: DockerHostPrivilegeStatus | null) => void;
  syncRemoveTopologyTarget: (
    nextVolumes: DockerVolumeItem[] | null,
    nextNetworks: DockerNetworkItem[] | null,
  ) => void;
}

export function useDockerOverview(options: UseDockerOverviewOptions) {
  const {
    mountedRef,
    overviewControllerRef,
    imagesControllerRef,
    topologyControllerRef,
    composeEngineControllerRef,
    toolbarRefreshSeqRef,
    overviewSeqRef,
    imagesSeqRef,
    topologySeqRef,
    composeEngineSeqRef,
    containersRevisionRef,
    imagesRevisionRef,
    topologyRevision,
    composeEngineRevisionRef,
    hostPrivilegeRevisionRef,
    imageSortRef,
    fetchLiveOverviewRef,
    fetchLiveTopologyRef,
    recordIncomingOperationRef,
    notifActiveCountRef,
    refreshNotifications,
    scheduleNotificationRefresh,
    setStatusNotice,
    setOverviewError,
    setLoadStatus,
    setLiveSnapshotLoaded,
    setRefreshingOverview,
    setRefreshingComposeEngine,
    setContainers,
    setImages,
    setVolumes,
    setNetworks,
    setComposeStacks,
    setUnconfirmedComposeDeployments,
    setPendingContainerUpgrades,
    setComposeEngine,
    setComposeDraft,
    setComposeCustomOpen,
    setHostPrivConfirm,
    applyHostPrivilegeSnapshot,
    syncRemoveTopologyTarget,
  } = options;

  const [operations, setOperations] = useState<OperationSnapshot[]>([]);
  const sessionOpIdsRef = useRef<Set<string>>(new Set());
  const trackedOpIdsRef = useRef(new Set<string>());
  const [hasTrackedOperations, setHasTrackedOperations] = useState(false);
  const pendingOpContextRef = useRef<Map<string, PendingDockerOpContext>>(new Map());

  const resetOperationsState = useCallback(() => {
    setOperations([]);
    sessionOpIdsRef.current.clear();
    trackedOpIdsRef.current.clear();
    setHasTrackedOperations(false);
    pendingOpContextRef.current.clear();
  }, []);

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
          const errMsg = res.timedOut
            ? '读取 Docker 实时状态超时，当前保持原状态等待重试'
            : res.error || `读取 Docker 实时状态失败 (${res.status || '异常'})`;
          setOverviewError(errMsg);
          setLoadStatus('error');
          setStatusNotice(errMsg);
          return false;
        }
        const normalized = normalizeDockerOverviewPayload(res.data);
        if (!normalized) {
          const errMsg = '读取 Docker 实时状态返回格式异常';
          setOverviewError(errMsg);
          setLoadStatus('error');
          setStatusNotice(errMsg);
          return false;
        }
        setOverviewError(null);
        setLoadStatus('ready');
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
    [
      applyHostPrivilegeSnapshot,
      composeEngineRevisionRef,
      containersRevisionRef,
      hostPrivilegeRevisionRef,
      imagesRevisionRef,
      mountedRef,
      overviewControllerRef,
      overviewSeqRef,
      setComposeEngine,
      setComposeStacks,
      setContainers,
      setImages,
      setLiveSnapshotLoaded,
      setLoadStatus,
      setNetworks,
      setOverviewError,
      setPendingContainerUpgrades,
      setRefreshingOverview,
      setStatusNotice,
      setUnconfirmedComposeDeployments,
      setVolumes,
      syncRemoveTopologyTarget,
      toolbarRefreshSeqRef,
      topologyRevision,
      trackActiveOperation,
    ],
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
    [
      imageSortRef,
      imagesControllerRef,
      imagesRevisionRef,
      imagesSeqRef,
      mountedRef,
      setImages,
      setRefreshingOverview,
      setStatusNotice,
      toolbarRefreshSeqRef,
    ],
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
    [
      mountedRef,
      setNetworks,
      setRefreshingOverview,
      setStatusNotice,
      setVolumes,
      syncRemoveTopologyTarget,
      toolbarRefreshSeqRef,
      topologyControllerRef,
      topologyRevision,
      topologySeqRef,
    ],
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
    [
      composeEngineControllerRef,
      composeEngineRevisionRef,
      composeEngineSeqRef,
      mountedRef,
      setComposeEngine,
      setRefreshingComposeEngine,
      setStatusNotice,
    ],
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
            if (pendingCtx?.submittedDraft) {
              const submitted = pendingCtx.submittedDraft;
              setComposeDraft((prev) => reconcileComposeDraftAfterDeploy(prev, submitted));
            }
            refreshScope = mergeRefreshScope(refreshScope, 'overview');
            setStatusNotice(`已验证并部署 Compose 编排栈：${operation.target}`);
          } else if (operation.kind === 'compose_pull') {
            refreshScope = mergeRefreshScope(refreshScope, 'overview');
            setStatusNotice(`已完成 Compose 编排栈拉取与更新：${operation.target}`);
          } else if (operation.kind === 'compose_down') {
            refreshScope = mergeRefreshScope(refreshScope, 'overview');
            setStatusNotice(`已停止并清理 Compose 编排栈：${operation.target}（数据卷已保留）`);
          } else if (operation.kind === 'compose_engine_install') {
            refreshScope = mergeRefreshScope(refreshScope, 'compose_engine');
            setComposeCustomOpen(false);
            setStatusNotice('已完成受管 Compose 引擎在线安装与校验');
          } else {
            refreshScope = mergeRefreshScope(refreshScope, 'overview');
          }
        } else if (
          operation.errorCode === 'HOST_PRIVILEGE_CONFIRM_REQUIRED' &&
          (operation.kind === 'compose_up' ||
            operation.kind === 'compose_pull' ||
            operation.kind === 'compose_engine_install')
        ) {
          const fallbackKind =
            operation.kind === 'compose_engine_install'
              ? 'compose_engine_install'
              : operation.kind === 'compose_pull'
                ? 'compose_pull'
                : 'compose_up';
          const confirmPayload = parseHostPrivilegeConfirmPayload(res.data, fallbackKind);
          if (
            confirmPayload && (!pendingCtx?.confirmHostPrivilege ||
              needsNewComposeDigestConfirmation(confirmPayload, pendingCtx.confirmedSha256)) &&
            (operation.kind === 'compose_engine_install' ||
              operation.kind === 'compose_pull' ||
              pendingCtx?.yaml)
          ) {
            setHostPrivConfirm({
              payload: confirmPayload,
              stackName: pendingCtx?.stackName ?? operation.target,
              yaml: pendingCtx?.yaml,
              envPayload: pendingCtx?.envPayload,
              submittedDraft: pendingCtx?.submittedDraft,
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
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing DockerWorkbench operation polling effect deps; defer semantic review to dedicated follow-up.
  }, [fetchLiveComposeEngine, fetchLiveImages, fetchLiveOverview, hasTrackedOperations, refreshNotifications, scheduleNotificationRefresh]);

  const activePullOrComposeOp = useMemo(
    () =>
      findConflictingOperation(operations, {
        kinds: ['pull_image', 'compose_up', 'compose_pull', 'compose_down', 'container_upgrade'],
      }),
    [operations],
  );
  const activeComposeEngineOp = useMemo(
    () => findConflictingOperation(operations, { kinds: ['compose_engine_install'] }),
    [operations],
  );

  recordIncomingOperationRef.current = recordIncomingOperation;

  return {
    operations,
    pendingOpContextRef,
    resetOperationsState,
    fetchLiveOverview,
    fetchLiveImages,
    fetchLiveTopology,
    fetchLiveComposeEngine,
    recordIncomingOperation,
    activePullOrComposeOp,
    activeComposeEngineOp,
  };
}
