import React from 'react';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';
import { HyperGlassTextarea } from '../../components/HyperGlassTextarea';
import {
  formatDigestTrustLabel,
  type DockerComposeEngineStatus,
  type DockerComposeStackItem,
  type DockerHostPrivilegeStatus,
  type DockerUnconfirmedComposeDeploymentItem,
} from './model';

export interface ComposeTabProps {
  hostPrivilege: DockerHostPrivilegeStatus | null;
  hostPrivPanelOpen: boolean;
  onToggleHostPrivPanel: () => void;
  onOpenHostPrivilegeRevokeModal: (triggerElementId: string) => void;
  onCopySshCommand: (cmdText: string, label: string) => void;
  onCancelPendingHostPrivilege: () => void;
  onOpenHostPrivilegeRequestModal: () => void;
  liveSnapshotLoaded: boolean;
  composeEngine: DockerComposeEngineStatus | null;
  refreshingComposeEngine: boolean;
  hasActiveComposeEngineOp: boolean;
  activePullOrComposeKind: string | null;
  mutationBusy: boolean;
  composeCustomOpen: boolean;
  onToggleComposeCustomOpen: () => void;
  composeCustomUrl: string;
  onChangeComposeCustomUrl: (value: string) => void;
  composeCustomSha256: string;
  onChangeComposeCustomSha256: (value: string) => void;
  onRefreshComposeEngine: () => void;
  onInstallComposeEngine: (mode: 'official' | 'custom') => void;
  onUninstallComposeEngine: () => void;
  composeStackName: string;
  onChangeComposeStackName: (value: string) => void;
  composeYaml: string;
  onChangeComposeYaml: (value: string) => void;
  composeStacks: DockerComposeStackItem[];
  unconfirmedComposeDeployments: DockerUnconfirmedComposeDeploymentItem[];
  onDeployCompose: () => void;
}

export const ComposeTab: React.FC<ComposeTabProps> = ({
  hostPrivilege,
  hostPrivPanelOpen,
  onToggleHostPrivPanel,
  onOpenHostPrivilegeRevokeModal,
  onCopySshCommand,
  onCancelPendingHostPrivilege,
  onOpenHostPrivilegeRequestModal,
  liveSnapshotLoaded,
  composeEngine,
  refreshingComposeEngine,
  hasActiveComposeEngineOp,
  activePullOrComposeKind,
  mutationBusy,
  composeCustomOpen,
  onToggleComposeCustomOpen,
  composeCustomUrl,
  onChangeComposeCustomUrl,
  composeCustomSha256,
  onChangeComposeCustomSha256,
  onRefreshComposeEngine,
  onInstallComposeEngine,
  onUninstallComposeEngine,
  composeStackName,
  onChangeComposeStackName,
  composeYaml,
  onChangeComposeYaml,
  composeStacks,
  unconfirmedComposeDeployments,
  onDeployCompose,
}) => {
  const hasActivePullOrComposeOp = Boolean(activePullOrComposeKind);
  return (
    <>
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
            aria-expanded={hostPrivPanelOpen}
            aria-controls="docker-host-privilege-panel-content"
            onClick={onToggleHostPrivPanel}
            data-testid="docker-host-privilege-panel-toggle"
          >
            <span>{hostPrivPanelOpen ? '收起说明' : '查看说明与权限管理'}</span>
          </button>
        </div>
        {hostPrivPanelOpen ? (
          <div id="docker-host-privilege-panel-content" className="hg-workbench-stack" style={{ marginTop: 10 }}>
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
                  onClick={() => onOpenHostPrivilegeRevokeModal('docker-host-privilege-panel-revoke-btn')}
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
                    onClick={() => onCopySshCommand(hostPrivilege.sshApproveCommand, 'root SSH 授权命令')}
                  >
                    <span>复制 SSH 授权命令</span>
                  </button>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    disabled={mutationBusy}
                    onClick={onCancelPendingHostPrivilege}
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
                  onClick={onOpenHostPrivilegeRequestModal}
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
            <h2 className="hg-dm-panel-title">
              {!liveSnapshotLoaded || !composeEngine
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
                        : 'Compose 引擎 · 未安装'}
            </h2>
            <div className="hg-field-hint">
              {composeCustomOpen
                ? '本次安装只使用下方指定的 HTTPS 地址。'
                : 'NAS 将同时测速 GitHub 官方源和 DaoCloud，自动选择下载源，下载失败时切换。'}
            </div>
            {composeEngine ? (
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
              className="hg-btn"
              disabled={refreshingComposeEngine || hasActiveComposeEngineOp || mutationBusy}
              onClick={onRefreshComposeEngine}
              data-testid="docker-compose-engine-refresh-btn"
            >
              <HyperGlassIcon
                name="refresh"
                size={14}
                className={refreshingComposeEngine ? 'hg-spin' : ''}
              />
              <span>{refreshingComposeEngine ? '探测中…' : '重新探测'}</span>
            </button>
            {!composeCustomOpen && (
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                disabled={hasActiveComposeEngineOp || mutationBusy}
                onClick={() => onInstallComposeEngine('official')}
                data-testid="docker-compose-engine-install-official"
              >
                <HyperGlassIcon name="download-install" size={14} />
                <span>
                  {hasActiveComposeEngineOp
                    ? '正在安装受管引擎…'
                    : composeEngine?.managedInstalled
                      ? `自动选源重装 ${composeEngine.defaultRelease.version}`
                      : `自动选源安装 ${composeEngine?.defaultRelease.version ?? 'v2.40.3'}`}
                </span>
              </button>
            )}
            <button
              type="button"
              className="hg-btn"
              disabled={hasActiveComposeEngineOp || mutationBusy}
              onClick={onToggleComposeCustomOpen}
              data-testid="docker-compose-engine-custom-toggle"
            >
              <span>{composeCustomOpen ? '切回自动选源' : '指定下载地址'}</span>
            </button>
            {composeEngine?.canUninstallManaged ? (
              <button
                type="button"
                className="hg-btn hg-btn-danger"
                disabled={hasActiveComposeEngineOp || mutationBusy}
                onClick={onUninstallComposeEngine}
                data-testid="docker-compose-engine-uninstall"
              >
                <HyperGlassIcon name="close" size={14} />
                <span>卸载受管引擎</span>
              </button>
            ) : null}
          </div>
        </div>
        {composeCustomOpen ? (
          <div
            className="hg-workbench-stack"
            style={{ marginTop: 12 }}
            data-testid="docker-compose-engine-custom-form"
          >
            <div>
              <label className="hg-field-label" htmlFor="docker-compose-custom-url">
                自定义下载地址（公网 HTTPS）
              </label>
              <input
                id="docker-compose-custom-url"
                type="url"
                className="hg-input hg-tabular-nums"
                placeholder="https://github.com/docker/compose/releases/download/v2.40.3/docker-compose-linux-aarch64"
                value={composeCustomUrl}
                disabled={hasActiveComposeEngineOp || mutationBusy}
                onChange={(e) => onChangeComposeCustomUrl(e.target.value)}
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
                disabled={hasActiveComposeEngineOp || mutationBusy}
                onChange={(e) => onChangeComposeCustomSha256(e.target.value)}
                data-testid="docker-compose-custom-sha256-input"
              />
            </div>
            <div className="hg-wb-actions">
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                disabled={hasActiveComposeEngineOp || mutationBusy || !composeCustomUrl.trim()}
                onClick={() => onInstallComposeEngine('custom')}
                data-testid="docker-compose-engine-install-custom"
              >
                <span>{hasActiveComposeEngineOp ? '正在安装受管引擎…' : '从指定地址安装'}</span>
              </button>
            </div>
          </div>
        ) : null}
      </div>

      <div className="hg-modal-info-box hg-compose-editor-card">
        <div className="hg-wb-toolbar">
          <div>
            <h2 className="hg-dm-panel-title">
              {composeStackName.trim()
                ? `${composeStackName.trim()} · docker-compose.yml`
                : 'Compose 编排配置 · docker-compose.yml'}
            </h2>
          </div>
          <div className="hg-wb-actions">
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              disabled={!composeYaml.trim() || hasActivePullOrComposeOp || mutationBusy}
              onClick={onDeployCompose}
              data-testid="docker-compose-deploy-btn"
            >
              <HyperGlassIcon name="check-circle" size={15} />
              <span>{activePullOrComposeKind === 'compose_up' ? '正在部署编排…' : '验证并部署 Compose'}</span>
            </button>
          </div>
        </div>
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
            onChange={(e) => onChangeComposeStackName(e.target.value)}
            data-testid="docker-compose-stack-name-input"
          />
        </div>
        {composeStacks.some((s) => s.pendingUpdate) || unconfirmedComposeDeployments.length > 0 ? (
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
        <HyperGlassTextarea
          variant="code"
          value={composeYaml}
          onChange={(e) => onChangeComposeYaml(e.target.value)}
          placeholder="粘贴或输入 docker-compose.yml 配置内容…"
          aria-label="Docker Compose YAML 编辑器"
          rows={11}
        />
      </div>
    </>
  );
};
