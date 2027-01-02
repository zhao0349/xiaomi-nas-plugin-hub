import React from 'react';
import { HyperGlassIcon } from '../../../frontend/src/components/HyperGlassIcon';
import type {
  DockerNetworkItem,
  DockerTopologyRemoveTarget,
  DockerVolumeItem,
} from './topologyModel';

export interface VolumesTabProps {
  volumes: DockerVolumeItem[];
  networks: DockerNetworkItem[];
  liveSnapshotLoaded: boolean;
  mutationBusy: boolean;
  onOpenCreateVolume: () => void;
  onOpenCreateNetwork: () => void;
  onOpenRemoveTopology: (target: DockerTopologyRemoveTarget) => void;
}

export const VolumesTab: React.FC<VolumesTabProps> = ({
  volumes,
  networks,
  liveSnapshotLoaded,
  mutationBusy,
  onOpenCreateVolume,
  onOpenCreateNetwork,
  onOpenRemoveTopology,
}) => (
  <>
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
            {!liveSnapshotLoaded ? '未获取' : `${volumes.length} 个`}
          </span>
        </div>
        <button
          id="docker-open-create-volume-btn"
          type="button"
          className="hg-btn hg-btn-sm hg-btn-primary"
          disabled={mutationBusy || !liveSnapshotLoaded}
          onClick={onOpenCreateVolume}
          data-testid="docker-open-create-volume-btn"
        >
          <HyperGlassIcon name="plus" size={14} />
          <span>新建存储卷</span>
        </button>
      </div>

      {volumes.length === 0 ? (
        !liveSnapshotLoaded ? (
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
                    onClick={() => onOpenRemoveTopology({ kind: 'volume', volume: vol })}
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
            {!liveSnapshotLoaded ? '未获取' : `${networks.length} 个`}
          </span>
        </div>
        <button
          id="docker-open-create-network-btn"
          type="button"
          className="hg-btn hg-btn-sm hg-btn-primary"
          disabled={mutationBusy || !liveSnapshotLoaded}
          onClick={onOpenCreateNetwork}
          data-testid="docker-open-create-network-btn"
        >
          <HyperGlassIcon name="plus" size={14} />
          <span>新建网络</span>
        </button>
      </div>

      {networks.length === 0 ? (
        !liveSnapshotLoaded ? (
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
                    onClick={() => onOpenRemoveTopology({ kind: 'network', network: net })}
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
  </>
);
