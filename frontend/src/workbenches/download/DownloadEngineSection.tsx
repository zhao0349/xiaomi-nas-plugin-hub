import React from 'react';
import { HyperGlassCheckbox } from '../../components/HyperGlassCheckbox';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import type { OperationSnapshot } from '../../lib/operationState';
import {
  type DownloadManagedEngineSnapshot,
  isDownloadEngineHealthy,
  resolveDownloadEngineBarPresentation,
} from './model';
import type { DownloadProviderId } from './types';

export interface DownloadEngineSectionProps {
  providerId: DownloadProviderId;
  isQb: boolean;
  engineSnapshot: DownloadManagedEngineSnapshot | null;
  engineLoadError: string | null;
  loadingStatus: boolean;
  mutationBusy: boolean;
  activeEngineOp: OperationSnapshot | null;
  enginePanelExpanded: boolean;
  setEnginePanelExpanded: React.Dispatch<React.SetStateAction<boolean>>;
  engineConfigExpanded: boolean;
  setEngineConfigExpanded: React.Dispatch<React.SetStateAction<boolean>>;
  engineImageInput: string;
  setEngineImageInput: React.Dispatch<React.SetStateAction<string>>;
  engineMirrorPrefix: string;
  setEngineMirrorPrefix: React.Dispatch<React.SetStateAction<string>>;
  natModalAction: 'enable' | 'disable' | null;
  setNatModalAction: React.Dispatch<React.SetStateAction<'enable' | 'disable' | null>>;
  natAckChecked: boolean;
  setNatAckChecked: React.Dispatch<React.SetStateAction<boolean>>;
  natModalError: string | null;
  setNatModalError: React.Dispatch<React.SetStateAction<string | null>>;
  onDeploy: () => void;
  onEngineAction: (action: 'start' | 'stop') => void;
  onRequestUninstall: () => void;
  onRetryStatus: () => void;
  onCloseNatModal: () => void;
  onConfirmBridgeNat: () => void;
}

export const DownloadEngineSection: React.FC<DownloadEngineSectionProps> = ({
  providerId,
  isQb,
  engineSnapshot,
  engineLoadError,
  loadingStatus,
  mutationBusy,
  activeEngineOp,
  enginePanelExpanded,
  setEnginePanelExpanded,
  engineConfigExpanded,
  setEngineConfigExpanded,
  engineImageInput,
  setEngineImageInput,
  engineMirrorPrefix,
  setEngineMirrorPrefix,
  natModalAction,
  setNatModalAction,
  natAckChecked,
  setNatAckChecked,
  natModalError,
  setNatModalError,
  onDeploy,
  onEngineAction,
  onRequestUninstall,
  onRetryStatus,
  onCloseNatModal,
  onConfirmBridgeNat,
}) => {
  const downloadEngineHealthy = isDownloadEngineHealthy(
    engineSnapshot,
    Boolean(activeEngineOp),
  );
  const isEnginePanelOpen = engineSnapshot
    ? !downloadEngineHealthy || Boolean(engineLoadError) || enginePanelExpanded
    : Boolean(activeEngineOp) || Boolean(engineLoadError) || enginePanelExpanded;
  const {
    badge: engineStatusBadge,
    title: engineBarTitle,
    meta: engineBarMeta,
  } = resolveDownloadEngineBarPresentation(
    engineSnapshot,
    engineLoadError,
    loadingStatus,
  );
  const deployIsPrimary = Boolean(engineSnapshot && !engineSnapshot.managedEngine.exists);

  return (
    <>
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
                  id="download-engine-deploy-btn"
                  type="button"
                  className={deployIsPrimary ? 'hg-btn hg-btn-primary' : 'hg-btn'}
                  disabled={
                    Boolean(activeEngineOp) ||
                    mutationBusy ||
                    (engineSnapshot !== null && !engineSnapshot.diskSpace.sufficient)
                  }
                  onClick={onDeploy}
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
                    onClick={() => onEngineAction('start')}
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
                    onClick={() => onEngineAction('stop')}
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
                    onClick={onRequestUninstall}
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
                  onClick={onRetryStatus}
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
              <div
                id={`download-engine-image-form-${providerId}`}
                className="hg-workbench-stack"
                style={{ marginTop: 10 }}
                data-testid="download-engine-image-form"
              >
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
        onClose={onCloseNatModal}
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
              onClick={onConfirmBridgeNat}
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
    </>
  );
};
