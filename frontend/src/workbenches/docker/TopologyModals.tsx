import React, { useCallback, useState } from 'react';
import { HyperGlassCheckbox } from '../../components/HyperGlassCheckbox';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import { formatBackendUnavailableMessage } from '../../lib/pluginWorkbenches';
import {
  resolveWorkbenchRuntimeContext,
  workbenchApiPost,
} from '../../lib/workbenchClient';
import {
  buildDockerNetworkRemovePayload,
  normalizeDockerNetworksPayload,
  normalizeDockerVolumesPayload,
  validateDockerNetworkCreateInput,
  validateDockerVolumeCreateName,
  type DockerNetworkItem,
  type DockerTopologyRemoveTarget,
  type DockerVolumeItem,
} from './topologyModel';

export interface UseTopologyModalsOptions {
  mutationBusy: boolean;
  setMutationBusy: React.Dispatch<React.SetStateAction<boolean>>;
  setVolumes: React.Dispatch<React.SetStateAction<DockerVolumeItem[]>>;
  setNetworks: React.Dispatch<React.SetStateAction<DockerNetworkItem[]>>;
  topologyRevisionRef: React.MutableRefObject<number>;
  setStatusNotice: (notice: string | null) => void;
  fetchLiveTopology: (opts?: {
    clearNoticeOnSuccess?: boolean;
    targets?: 'volumes' | 'networks' | 'both';
    silentErrors?: boolean;
  }) => Promise<boolean>;
}

export function useTopologyModals({
  mutationBusy,
  setMutationBusy,
  setVolumes,
  setNetworks,
  topologyRevisionRef,
  setStatusNotice,
  fetchLiveTopology,
}: UseTopologyModalsOptions) {
  const [createVolumeModalOpen, setCreateVolumeModalOpen] = useState(false);
  const [newVolumeName, setNewVolumeName] = useState('');
  const [volumeModalError, setVolumeModalError] = useState<string | null>(null);

  const [createNetworkModalOpen, setCreateNetworkModalOpen] = useState(false);
  const [newNetworkName, setNewNetworkName] = useState('');
  const [newNetworkSubnet, setNewNetworkSubnet] = useState('');
  const [newNetworkGateway, setNewNetworkGateway] = useState('');
  const [newNetworkInternal, setNewNetworkInternal] = useState(false);
  const [networkModalError, setNetworkModalError] = useState<string | null>(null);

  const [removeTopologyTarget, setRemoveTopologyTarget] =
    useState<DockerTopologyRemoveTarget | null>(null);
  const [removeTopologyError, setRemoveTopologyError] = useState<string | null>(null);

  const syncRemoveTopologyTarget = useCallback(
    (nextVolumes: DockerVolumeItem[] | null, nextNetworks: DockerNetworkItem[] | null) => {
      setRemoveTopologyTarget((prev) => {
        if (!prev) {
          return prev;
        }
        if (prev.kind === 'volume' && nextVolumes) {
          const updated = nextVolumes.find((v) => v.name === prev.volume.name);
          return updated ? { kind: 'volume', volume: updated } : null;
        }
        if (prev.kind === 'network' && nextNetworks) {
          const updated = nextNetworks.find(
            (n) => (prev.network.id && n.id === prev.network.id) || n.name === prev.network.name,
          );
          return updated ? { kind: 'network', network: updated } : null;
        }
        return prev;
      });
    },
    [],
  );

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
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setVolumeModalError(formatBackendUnavailableMessage(`新建存储卷 ${trimmedName}`));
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
          await fetchLiveTopology({ clearNoticeOnSuccess: false, targets: 'volumes' });
        }
        return;
      }
      if (Array.isArray(res.data.volumes)) {
        topologyRevisionRef.current++;
        setVolumes(normalizeDockerVolumesPayload(res.data.volumes));
      } else {
        await fetchLiveTopology({ clearNoticeOnSuccess: false, targets: 'volumes' });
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
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setNetworkModalError(formatBackendUnavailableMessage(`新建 Docker 网络 ${trimmedName}`));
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
          await fetchLiveTopology({ clearNoticeOnSuccess: false, targets: 'networks' });
        }
        return;
      }
      if (Array.isArray(res.data.networks)) {
        topologyRevisionRef.current++;
        setNetworks(normalizeDockerNetworksPayload(res.data.networks));
      } else {
        await fetchLiveTopology({ clearNoticeOnSuccess: false, targets: 'networks' });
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

  const handleOpenRemoveTopologyModal = (target: DockerTopologyRemoveTarget) => {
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

    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setRemoveTopologyError(
        formatBackendUnavailableMessage(`删除${isVolume ? '存储卷' : '网络'} ${item.name}`),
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
          await fetchLiveTopology({
            clearNoticeOnSuccess: false,
            targets: isVolume ? 'volumes' : 'networks',
          });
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
      topologyRevisionRef.current++;
      if (isVolume) {
        if (Array.isArray(res.data.volumes)) {
          setVolumes(normalizeDockerVolumesPayload(res.data.volumes));
        } else {
          await fetchLiveTopology({ clearNoticeOnSuccess: false, targets: 'volumes' });
        }
      } else if (Array.isArray(res.data.networks)) {
        setNetworks(normalizeDockerNetworksPayload(res.data.networks));
      } else {
        await fetchLiveTopology({ clearNoticeOnSuccess: false, targets: 'networks' });
      }
      setRemoveTopologyTarget(null);
      setRemoveTopologyError(null);
      setStatusNotice(`已删除${isVolume ? '持久化存储卷' : ' Docker 网络'}：${item.name}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const resetTopologyModals = useCallback(() => {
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
  }, []);

  return {
    createVolumeModalOpen,
    newVolumeName,
    setNewVolumeName,
    volumeModalError,
    setVolumeModalError,
    createNetworkModalOpen,
    newNetworkName,
    setNewNetworkName,
    newNetworkSubnet,
    setNewNetworkSubnet,
    newNetworkGateway,
    setNewNetworkGateway,
    newNetworkInternal,
    setNewNetworkInternal,
    networkModalError,
    setNetworkModalError,
    removeTopologyTarget,
    removeTopologyError,
    syncRemoveTopologyTarget,
    resetTopologyModals,
    handleOpenCreateVolumeModal,
    handleCloseCreateVolumeModal,
    handleCreateVolume,
    handleOpenCreateNetworkModal,
    handleCloseCreateNetworkModal,
    handleCreateNetwork,
    handleOpenRemoveTopologyModal,
    handleCloseRemoveTopologyModal,
    handleConfirmRemoveTopology,
  };
}

export type TopologyModalsProps = {
  mutationBusy: boolean;
  createVolumeModalOpen: boolean;
  newVolumeName: string;
  onChangeNewVolumeName: (v: string) => void;
  volumeModalError: string | null;
  onCloseCreateVolumeModal: () => void;
  onCreateVolume: () => void;
  createNetworkModalOpen: boolean;
  newNetworkName: string;
  onChangeNewNetworkName: (v: string) => void;
  newNetworkSubnet: string;
  onChangeNewNetworkSubnet: (v: string) => void;
  newNetworkGateway: string;
  onChangeNewNetworkGateway: (v: string) => void;
  newNetworkInternal: boolean;
  onChangeNewNetworkInternal: (v: boolean) => void;
  networkModalError: string | null;
  onCloseCreateNetworkModal: () => void;
  onCreateNetwork: () => void;
  removeTopologyTarget: DockerTopologyRemoveTarget | null;
  removeTopologyError: string | null;
  onCloseRemoveTopologyModal: () => void;
  onConfirmRemoveTopology: () => void;
};

export const TopologyModals: React.FC<TopologyModalsProps> = ({
  mutationBusy,
  createVolumeModalOpen,
  newVolumeName,
  onChangeNewVolumeName,
  volumeModalError,
  onCloseCreateVolumeModal,
  onCreateVolume,
  createNetworkModalOpen,
  newNetworkName,
  onChangeNewNetworkName,
  newNetworkSubnet,
  onChangeNewNetworkSubnet,
  newNetworkGateway,
  onChangeNewNetworkGateway,
  newNetworkInternal,
  onChangeNewNetworkInternal,
  networkModalError,
  onCloseCreateNetworkModal,
  onCreateNetwork,
  removeTopologyTarget,
  removeTopologyError,
  onCloseRemoveTopologyModal,
  onConfirmRemoveTopology,
}) => (
  <>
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
      onClose={onCloseCreateVolumeModal}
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
            onClick={onCreateVolume}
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
            onChange={(e) => onChangeNewVolumeName(e.target.value)}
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
      onClose={onCloseCreateNetworkModal}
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
            onClick={onCreateNetwork}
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
            onChange={(e) => onChangeNewNetworkName(e.target.value)}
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
            onChange={(e) => onChangeNewNetworkSubnet(e.target.value)}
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
            onChange={(e) => onChangeNewNetworkGateway(e.target.value)}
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
          onChange={onChangeNewNetworkInternal}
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
      onClose={onCloseRemoveTopologyModal}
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
              onClick={onConfirmRemoveTopology}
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
  </>
);
