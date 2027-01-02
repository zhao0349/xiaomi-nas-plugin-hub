import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AdaptivePicker } from '../../../frontend/src/components/AdaptivePicker';
import { ConfirmActionModal, useConfirmAction } from '../../../frontend/src/components/ConfirmActionModal';
import { HyperGlassIcon } from '../../../frontend/src/components/HyperGlassIcon';
import { useNotificationCenter } from '../../../frontend/src/components/NotificationCenterProvider';
import {
  SegmentedControl,
  segmentedPanelId,
  segmentedTabId,
} from '../../../frontend/src/components/SegmentedControl';
import {
  WorkbenchErrorState,
  type WorkbenchLoadStatus,
} from '../../../frontend/src/components/WorkbenchErrorState';
import type { OperationSnapshot } from '../../../frontend/src/lib/operationState';
import type { DockerHostPrivilegeStatus } from '../../../frontend/src/lib/pluginWorkbenches';
import {
  createEmptyComposeDraft,
  updateComposeDraftStackName,
  updateComposeDraftYaml,
  type ComposeDraftState,
} from './composeDraftState';
import { ComposeModals } from './ComposeModals';
import { ComposeTab } from './ComposeTab';
import { ContainerActionModals, useContainerActionModals } from './ContainerActionModals';
import { ContainerLogsModal, useContainerLogsModal } from './ContainerLogsModal';
import { ContainersTab } from './ContainersTab';
import { DockerStatusBanners } from './DockerStatusBanners';
import { HostPrivilegeModals } from './HostPrivilegeModals';
import { ImagesTab } from './ImagesTab';
import {
  DOCKER_IMAGE_SORT_OPTIONS,
  filterSelectedContainerIds,
  resolveDockerTabRefreshScope,
  sortDockerImages,
  type DockerComposeEngineStatus,
  type DockerComposeStackItem,
  type DockerContainerItem,
  type DockerImageItem,
  type DockerImageSortOrder,
  type DockerLiveSnapshotSeed,
  type DockerPendingContainerUpgradeItem,
  type DockerUnconfirmedComposeDeploymentItem,
} from './model';
import { TopologyModals, useTopologyModals } from './TopologyModals';
import type { DockerNetworkItem, DockerVolumeItem } from './topologyModel';
import { useComposeWorkflow } from './useComposeWorkflow';
import { useContainerImageActions } from './useContainerImageActions';
import { useDockerOverview } from './useDockerOverview';
import { useHostPrivilegeWorkflow } from './useHostPrivilegeWorkflow';
import { VolumesTab } from './VolumesTab';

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
  const [composeDraft, setComposeDraft] = useState<ComposeDraftState>(() =>
    createEmptyComposeDraft(),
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
  const [containerStackFilter, setContainerStackFilter] = useState<string | null>(null);
  const [liveSnapshotLoaded, setLiveSnapshotLoaded] = useState<boolean>(
    () => initialLiveSnapshot !== null,
  );
  const [loadStatus, setLoadStatus] = useState<WorkbenchLoadStatus>(() =>
    initialLiveSnapshot !== null ? 'ready' : 'loading',
  );
  const [overviewError, setOverviewError] = useState<string | null>(null);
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

  const {
    pendingOpContextRef,
    resetOperationsState,
    fetchLiveOverview,
    fetchLiveImages,
    fetchLiveTopology,
    fetchLiveComposeEngine,
    recordIncomingOperation,
    activePullOrComposeOp,
    activeComposeEngineOp,
  } = useDockerOverview({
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
  });

  const {
    composeStackLoading,
    pendingComposeSwitch,
    setPendingComposeSwitch,
    composeDownTarget,
    setComposeDownTarget,
    composeDownRemoveConfig,
    setComposeDownRemoveConfig,
    selectedComposeStack,
    composeStackName,
    composeYaml,
    composeEnvRows,
    composeEnvRevealed,
    composeStackHasSourceYaml,
    composeStackPendingCandidate,
    composeDraftDirty,
    composeEnginePanelExpanded,
    setComposeEnginePanelExpanded,
    pendingStackNameFill,
    setPendingStackNameFill,
    composeCustomUrl,
    setComposeCustomUrl,
    composeCustomSha256,
    setComposeCustomSha256,
    composeStackError,
    setComposeStackError,
    composeYamlError,
    setComposeYamlError,
    resetComposeWorkflowState,
    loadComposeStackDetail,
    handleNewComposeStack,
    handleConfirmPendingComposeSwitch,
    applyComposeStackNameFill,
    handleRequestComposeStackNameFill,
    handleAddComposeEnvRow,
    handleUpdateComposeEnvRow,
    handleRemoveComposeEnvRow,
    handleToggleComposeEnvReveal,
    handleComposeStackAction,
    handleRedeployComposeStack,
    handlePullComposeStack,
    handleConfirmComposeDown,
    handleDeployCompose,
    handleInstallComposeEngine,
    handleConfirmHostPrivilegeSubmit,
    handleUninstallComposeEngine,
  } = useComposeWorkflow({
    composeDraft,
    setComposeDraft,
    composeCustomOpen,
    setComposeCustomOpen,
    setActiveTab,
    composeEngine,
    setComposeEngine,
    composeEngineRevisionRef,
    pendingOpContextRef,
    hostPrivConfirm,
    setHostPrivConfirm,
    setMutationBusy,
    setStatusNotice,
    scheduleNotificationRefresh,
    fetchLiveOverview,
    fetchLiveComposeEngine,
    recordIncomingOperation,
  });

  const imageActions = useContainerImageActions({
    containers,
    setContainers,
    containerStackFilter,
    selectedIds,
    setSelectedIds,
    setImages,
    setPendingContainerUpgrades,
    containersRevisionRef,
    imagesRevisionRef,
    setMutationBusy,
    setStatusNotice,
    scheduleNotificationRefresh,
    fetchLiveOverview,
    fetchLiveImages,
    recordIncomingOperation,
    handleOpenProtectedRestartModal,
  });
  const { displayedContainers, visibleSelectedIds, resetPullImageDraft } = imageActions;

  const prevInitialLiveSnapshotRef = useRef(initialLiveSnapshot);
  useEffect(() => {
    if (prevInitialLiveSnapshotRef.current === initialLiveSnapshot) {
      return;
    }
    prevInitialLiveSnapshotRef.current = initialLiveSnapshot;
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
    resetComposeWorkflowState();
    setContainerStackFilter(null);
    setLiveSnapshotLoaded(initialLiveSnapshot !== null);
    setLoadStatus(initialLiveSnapshot !== null ? 'ready' : 'loading');
    setOverviewError(null);
    setSelectedIds([]);
    resetPullImageDraft();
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
    resetOperationsState();
  }, [
    initialLiveSnapshot,
    resetAllLogsState,
    resetComposeWorkflowState,
    resetContainerActionModals,
    resetHostPrivilegeState,
    resetOperationsState,
    resetPullImageDraft,
    resetTopologyModals,
    setStatusNotice,
  ]);

  const sortedImages = useMemo(
    () => sortDockerImages(images, imageSort),
    [images, imageSort],
  );

  const toggleSelectContainer = (id: string) => {
    setSelectedIds((prev) =>
      prev.includes(id) ? prev.filter((item) => item !== id) : [...prev, id],
    );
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

  return (
    <div
      className="hg-workbench-stack"
      data-testid="docker-workbench"
      data-load-status={loadStatus}
    >
      {overviewError ? (
        <WorkbenchErrorState
          variant="inline"
          message={overviewError}
          onRetry={() => void fetchLiveOverview()}
          retrying={refreshingOverview}
          testId="docker-overview-error-banner"
          retryTestId="docker-overview-error-retry-btn"
        />
      ) : null}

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

      <DockerStatusBanners
        hostPrivilege={hostPrivilege}
        hostPrivBannerRef={hostPrivBannerRef}
        hostPrivBannerHighlighted={hostPrivBannerHighlighted}
        hostPrivPendingRemainingSec={hostPrivPendingRemainingSec}
        hostPrivSyncUiMode={hostPrivSyncUiMode}
        formatHostPrivExpiry={formatHostPrivExpiry}
        mutationBusy={mutationBusy}
        refreshingOverview={refreshingOverview}
        onCopySshCommand={(cmd, label) => void handleCopySshCommand(cmd, label)}
        onRefreshHostPrivilege={() => void fetchHostPrivilegeStatus({ reason: 'manual' })}
        onCancelPendingHostPrivilege={() => void handleCancelPendingHostPrivilege()}
        onOpenHostPrivilegeRevokeModal={(triggerId) =>
          void handleOpenHostPrivilegeRevokeModal(triggerId)
        }
        pendingContainerUpgrades={pendingContainerUpgrades}
        onRecoverPendingUpgrade={(tx, action) => void imageActions.handleRecoverPendingUpgrade(tx, action)}
        unconfirmedComposeDeployments={unconfirmedComposeDeployments}
      />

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
                  onClick={() => void imageActions.handleBatchContainerAction('start')}
                >
                  启动所选 ({visibleSelectedIds.length})
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={mutationBusy}
                  onClick={() => void imageActions.handleBatchContainerAction('stop')}
                >
                  停止所选
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={mutationBusy}
                  onClick={() => void imageActions.handleBatchContainerAction('restart')}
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
              composeStackLoading={composeStackLoading}
              hasActivePullOrComposeOp={Boolean(activePullOrComposeOp)}
              onToggleSelectContainer={toggleSelectContainer}
              onOpenLogs={handleOpenLogsModal}
              onManageComposeStack={(stackName) =>
                void loadComposeStackDetail(stackName, { switchTab: true })
              }
              onToggleContainerState={(container) => void imageActions.handleToggleContainerState(container)}
              onOpenProtectedRestart={handleOpenProtectedRestartModal}
              onOpenUpgrade={handleOpenUpgradeModal}
              onOpenRemoveContainer={handleOpenRemoveContainerModal}
              onRestartPolicyChange={(id, next) => void imageActions.handleRestartPolicyChange(id, next)}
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
              pullInput={imageActions.pullInput}
              pullImageError={imageActions.pullImageError}
              onChangePullInput={imageActions.handleChangePullInput}
              onPullImage={() => void imageActions.handlePullImage()}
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
                  onConfirm: () => imageActions.handleRemoveImage(img),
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
              composeStackError={composeStackError}
              onChangeComposeStackName={(nextName) => {
                setComposeDraft((prev) => updateComposeDraftStackName(prev, nextName));
                if (composeStackError) {
                  setComposeStackError(null);
                }
              }}
              composeYaml={composeYaml}
              composeYamlError={composeYamlError}
              onChangeComposeYaml={(nextYaml) => {
                setComposeDraft((prev) => updateComposeDraftYaml(prev, nextYaml));
                if (composeYamlError) {
                  setComposeYamlError(null);
                }
                if (!composeStackName.trim() && composeStackError) {
                  setComposeStackError(null);
                }
              }}
              selectedComposeStack={selectedComposeStack}
              composeStackLoading={composeStackLoading}
              composeDraftDirty={composeDraftDirty}
              composeStackHasSourceYaml={composeStackHasSourceYaml}
              composeStackPendingCandidate={composeStackPendingCandidate}
              composeEnvRows={composeEnvRows}
              composeEnvRevealed={composeEnvRevealed}
              composeStacks={composeStacks}
              unconfirmedComposeDeployments={unconfirmedComposeDeployments}
              containers={containers}
              onNewComposeStack={() => handleNewComposeStack()}
              onLoadComposeStackDetail={(stackName) => void loadComposeStackDetail(stackName)}
              onLoadCandidateYaml={(candidateYaml) =>
                setComposeDraft((prev) => updateComposeDraftYaml(prev, candidateYaml))
              }
              onRequestComposeStackNameFill={handleRequestComposeStackNameFill}
              onInspectComposeStackContainers={(stackName) => {
                setContainerStackFilter(stackName);
                setSelectedIds((prev) =>
                  filterSelectedContainerIds(prev, containers, stackName),
                );
                setActiveTab('containers');
              }}
              onRedeployComposeStack={(stackName) => void handleRedeployComposeStack(stackName)}
              onComposeStackAction={(stackName, action) =>
                void handleComposeStackAction(stackName, action)
              }
              onPullComposeStack={(stackName) => void handlePullComposeStack(stackName)}
              onRequestComposeDown={(stack) => {
                setComposeDownRemoveConfig(false);
                setComposeDownTarget(stack);
              }}
              onToggleComposeEnvReveal={() => void handleToggleComposeEnvReveal()}
              onAddComposeEnvRow={handleAddComposeEnvRow}
              onUpdateComposeEnvRow={handleUpdateComposeEnvRow}
              onRemoveComposeEnvRow={handleRemoveComposeEnvRow}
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
        onChangeNewVolumeName={topologyModals.handleChangeNewVolumeName}
        volumeModalError={topologyModals.volumeModalError}
        volumeFormRef={topologyModals.volumeFormRef}
        volumeValidation={topologyModals.volumeValidation}
        onCloseCreateVolumeModal={topologyModals.handleCloseCreateVolumeModal}
        onCreateVolume={() => void topologyModals.handleCreateVolume()}
        createNetworkModalOpen={topologyModals.createNetworkModalOpen}
        newNetworkName={topologyModals.newNetworkName}
        onChangeNewNetworkName={topologyModals.handleChangeNewNetworkName}
        newNetworkSubnet={topologyModals.newNetworkSubnet}
        onChangeNewNetworkSubnet={topologyModals.handleChangeNewNetworkSubnet}
        newNetworkGateway={topologyModals.newNetworkGateway}
        onChangeNewNetworkGateway={topologyModals.handleChangeNewNetworkGateway}
        newNetworkInternal={topologyModals.newNetworkInternal}
        onChangeNewNetworkInternal={topologyModals.setNewNetworkInternal}
        networkFormRef={topologyModals.networkFormRef}
        networkValidation={topologyModals.networkValidation}
        onCloseCreateNetworkModal={topologyModals.handleCloseCreateNetworkModal}
        onCreateNetwork={() => void topologyModals.handleCreateNetwork()}
        removeTopologyTarget={topologyModals.removeTopologyTarget}
        removeTopologyError={topologyModals.removeTopologyError}
        onCloseRemoveTopologyModal={topologyModals.handleCloseRemoveTopologyModal}
        onConfirmRemoveTopology={() => void topologyModals.handleConfirmRemoveTopology()}
      />

      <ConfirmActionModal {...confirmAction.modalProps} />
      <ComposeModals
        mutationBusy={mutationBusy}
        activePullOrComposeOp={activePullOrComposeOp}
        composeStackLoading={composeStackLoading}
        composeStackName={composeStackName}
        selectedComposeStack={selectedComposeStack}
        composeDownTarget={composeDownTarget}
        composeDownRemoveConfig={composeDownRemoveConfig}
        onChangeComposeDownRemoveConfig={setComposeDownRemoveConfig}
        onCloseComposeDownModal={() => {
          if (!mutationBusy) {
            setComposeDownTarget(null);
            setComposeDownRemoveConfig(false);
          }
        }}
        onConfirmComposeDown={() => void handleConfirmComposeDown()}
        pendingComposeSwitch={pendingComposeSwitch}
        onClosePendingComposeSwitch={() => setPendingComposeSwitch(null)}
        onConfirmPendingComposeSwitch={handleConfirmPendingComposeSwitch}
        pendingStackNameFill={pendingStackNameFill}
        onClosePendingStackNameFill={() => setPendingStackNameFill(null)}
        onConfirmPendingStackNameFill={applyComposeStackNameFill}
      />
    </div>
  );
};
