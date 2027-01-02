import React, { useMemo } from 'react';
import { HyperGlassIcon } from '../../../frontend/src/components/HyperGlassIcon';
import { HyperGlassTextarea } from '../../../frontend/src/components/HyperGlassTextarea';
import type { DockerHostPrivilegeStatus } from '../../../frontend/src/lib/pluginWorkbenches';
import {
  buildDockerComposeStackRows,
  formatComposeStackUpdatedAt,
  isDockerComposeEngineHealthy,
  resolveDockerComposeEnginePresentation,
} from './composeDisplayModel';
import {
  resolveComposeStackLifecycleControls,
  type ComposeEnvDraftRow,
} from './composeDraftState';
import {
  formatDigestTrustLabel,
  type DockerComposeEngineStatus,
  type DockerComposeStackItem,
  type DockerContainerItem,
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
  composeEnginePanelExpanded: boolean;
  onToggleComposeEnginePanelExpanded: () => void;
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
  onRequestUninstallComposeEngine: () => void;
  composeStackName: string;
  composeStackError: string | null;
  onChangeComposeStackName: (value: string) => void;
  composeYaml: string;
  composeYamlError: string | null;
  onChangeComposeYaml: (value: string) => void;
  selectedComposeStack: string | null;
  composeStackLoading: boolean;
  composeDraftDirty: boolean;
  composeStackHasSourceYaml: boolean;
  composeStackPendingCandidate: string | null;
  composeEnvRows: ComposeEnvDraftRow[];
  composeEnvRevealed: boolean;
  composeStacks: DockerComposeStackItem[];
  unconfirmedComposeDeployments: DockerUnconfirmedComposeDeploymentItem[];
  containers: DockerContainerItem[];
  onNewComposeStack: () => void;
  onLoadComposeStackDetail: (stackName: string) => void;
  onLoadCandidateYaml: (candidateYaml: string) => void;
  onRequestComposeStackNameFill: (stackName: string) => void;
  onInspectComposeStackContainers: (stackName: string) => void;
  onRedeployComposeStack: (stackName: string) => void;
  onComposeStackAction: (stackName: string, action: 'start' | 'stop' | 'restart') => void;
  onPullComposeStack: (stackName: string) => void;
  onRequestComposeDown: (stack: DockerComposeStackItem) => void;
  onToggleComposeEnvReveal: () => void;
  onAddComposeEnvRow: () => void;
  onUpdateComposeEnvRow: (rowId: string, field: 'key' | 'value', nextVal: string) => void;
  onRemoveComposeEnvRow: (rowId: string) => void;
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
  composeEnginePanelExpanded,
  onToggleComposeEnginePanelExpanded,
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
  onRequestUninstallComposeEngine,
  composeStackName,
  composeStackError,
  onChangeComposeStackName,
  composeYaml,
  composeYamlError,
  onChangeComposeYaml,
  selectedComposeStack,
  composeStackLoading,
  composeDraftDirty,
  composeStackHasSourceYaml,
  composeStackPendingCandidate,
  composeEnvRows,
  composeEnvRevealed,
  composeStacks,
  unconfirmedComposeDeployments,
  containers,
  onNewComposeStack,
  onLoadComposeStackDetail,
  onLoadCandidateYaml,
  onRequestComposeStackNameFill,
  onInspectComposeStackContainers,
  onRedeployComposeStack,
  onComposeStackAction,
  onPullComposeStack,
  onRequestComposeDown,
  onToggleComposeEnvReveal,
  onAddComposeEnvRow,
  onUpdateComposeEnvRow,
  onRemoveComposeEnvRow,
  onDeployCompose,
}) => {
  const hasActivePullOrComposeOp = Boolean(activePullOrComposeKind);
  const composeStackRows = useMemo(
    () =>
      buildDockerComposeStackRows(
        composeStacks,
        unconfirmedComposeDeployments,
        containers,
      ),
    [composeStacks, unconfirmedComposeDeployments, containers],
  );
  const composeStackByName = useMemo(() => {
    const map = new Map<string, DockerComposeStackItem>();
    for (const stack of composeStacks) {
      const name = stack.name.trim();
      if (name && !map.has(name)) {
        map.set(name, stack);
      }
    }
    return map;
  }, [composeStacks]);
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
      {(() => {
        const composeEngineHealthy = isDockerComposeEngineHealthy(
          composeEngine,
          hasActiveComposeEngineOp,
        );
        const composePresentation = resolveDockerComposeEnginePresentation(
          composeEngine,
          liveSnapshotLoaded,
        );
        const isComposeEnginePanelOpen =
          liveSnapshotLoaded && composeEngine
            ? !composeEngineHealthy || composeEnginePanelExpanded || composeCustomOpen
            : hasActiveComposeEngineOp || composeEnginePanelExpanded;
        const installOfficialIsPrimary = Boolean(
          composeEngine && !composePresentation.activeAvailable,
        );
        const installCustomIsPrimary = Boolean(
          composeEngine && !composePresentation.activeAvailable,
        );

        return (
          <div
            className="hg-modal-info-box hg-engine-bar"
            data-testid="docker-compose-engine-panel"
          >
            <div className="hg-engine-bar-head">
              <div className="hg-engine-bar-summary">
                <span
                  className={`hg-dm-status-pill ${composePresentation.statusBadge.tone}`}
                  data-testid="docker-compose-engine-status-pill"
                >
                  {composePresentation.statusBadge.label}
                </span>
                <span className="hg-engine-bar-title">Compose 引擎</span>
                <span className="hg-engine-bar-meta hg-tabular-nums">
                  {composePresentation.activeEngineLabel}
                </span>
              </div>
              {composeEngineHealthy || !liveSnapshotLoaded || !composeEngine ? (
                <button
                  type="button"
                  className="hg-btn hg-btn-sm hg-engine-bar-toggle"
                  aria-expanded={isComposeEnginePanelOpen}
                  onClick={onToggleComposeEnginePanelExpanded}
                  data-testid="docker-compose-engine-panel-toggle"
                >
                  <span>{isComposeEnginePanelOpen ? '收起管理' : '引擎管理'}</span>
                  <HyperGlassIcon
                    name="chevron-down"
                    size={14}
                    className={isComposeEnginePanelOpen ? 'hg-chevron-rotated' : ''}
                  />
                </button>
              ) : null}
            </div>

            {isComposeEnginePanelOpen ? (
              <div
                className="hg-engine-bar-body"
                data-testid="docker-compose-engine-details"
              >
                <div className="hg-wb-toolbar">
                  <div>
                    <div className="hg-field-hint" style={{ marginTop: 0 }}>
                      {composeCustomOpen
                        ? '本次安装只使用下方指定的 HTTPS 地址。'
                        : 'NAS 将同时测速 GitHub 官方源和 DaoCloud，自动选择下载源，下载失败时切换。'}
                    </div>
                    {composeEngine ? (
                      <div
                        className="hg-status-strip"
                        style={{ marginTop: 8, marginBottom: 0, padding: '6px 10px' }}
                      >
                        {composePresentation.activeAvailable ? (
                          <>
                            <span className="hg-status-chip hg-tabular-nums">
                              当前引擎：{composePresentation.activeEngineLabel}
                            </span>
                            {composeEngine.binaryPath ? (
                              <span className="hg-status-chip hg-tabular-nums">
                                路径：{composeEngine.binaryPath}
                              </span>
                            ) : null}
                            <span
                              className="hg-status-chip"
                              style={
                                composePresentation.managedCopyUntrusted
                                  ? { color: 'var(--status-danger-text)' }
                                  : undefined
                              }
                              data-testid="docker-compose-managed-copy-chip"
                            >
                              {composePresentation.managedCopyLabel}
                            </span>
                            {composeEngine.managedInstalled && composeEngine.managedDigestTrustSource ? (
                              <span className="hg-status-chip">
                                摘要来源：{formatDigestTrustLabel(composeEngine.managedDigestTrustSource)}
                              </span>
                            ) : null}
                          </>
                        ) : composePresentation.managedCopyUntrusted ? (
                          <>
                            <span className="hg-status-chip">当前引擎：不可用</span>
                            <span
                              className="hg-status-chip"
                              style={{ color: 'var(--status-danger-text)' }}
                              data-testid="docker-compose-managed-copy-chip"
                            >
                              {composeEngine.managedUntrustedReason ||
                                '当前受管 Compose 二进制未匹配官方可信 SHA-256，已禁止执行。'}
                            </span>
                          </>
                        ) : (
                          <>
                            <span className="hg-status-chip">当前引擎：未安装</span>
                            <span
                              className="hg-status-chip hg-tabular-nums"
                              data-testid="docker-compose-managed-copy-chip"
                            >
                              {composePresentation.managedCopyLabel} · 目标版本 {composeEngine.defaultRelease.version}（ARM64）
                            </span>
                          </>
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
                        className={installOfficialIsPrimary ? 'hg-btn hg-btn-primary' : 'hg-btn'}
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
                        id="docker-compose-engine-uninstall-btn"
                        type="button"
                        className="hg-btn hg-btn-danger-subtle"
                        disabled={hasActiveComposeEngineOp || mutationBusy}
                        onClick={onRequestUninstallComposeEngine}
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
                        className={installCustomIsPrimary ? 'hg-btn hg-btn-primary' : 'hg-btn'}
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
            ) : null}
          </div>
        );
      })()}

      {/* Managed Compose Stacks List */}
      <div className="hg-modal-info-box hg-compose-stacks-card" data-testid="docker-compose-stack-list">
        <div className="hg-wb-toolbar">
          <div className="hg-dm-panel-title-wrap">
            <span className="hg-dm-section-icon">
              <HyperGlassIcon name="compose-topology" size={17} />
            </span>
            <h2 className="hg-dm-panel-title">已管理 Compose 编排栈</h2>
            <span
              className="hg-dm-status-pill hg-pill-system hg-tabular-nums"
              data-testid="docker-compose-stacks-count"
            >
              {composeStackRows.length} 个
            </span>
          </div>
          <div className="hg-wb-actions">
            <button
              type="button"
              className="hg-btn hg-btn-sm"
              disabled={mutationBusy || composeStackLoading}
              onClick={onNewComposeStack}
              data-testid="docker-compose-new-stack-btn"
            >
              <HyperGlassIcon name="plus" size={14} />
              <span>新建编排栈</span>
            </button>
          </div>
        </div>
        {composeStackRows.length === 0 ? (
          <div
            className="hg-wb-muted-text"
            style={{ fontSize: 13 }}
            data-testid="docker-compose-stacks-empty"
          >
            {liveSnapshotLoaded
              ? '尚未部署受管 Compose 编排栈。可在下方编辑 YAML 与栈内 .env 变量后直接部署。'
              : '尚未获取 Compose 编排栈快照。'}
          </div>
        ) : (
          <div className="hg-compose-stack-list" data-testid="docker-compose-stacks-list">
            {composeStackRows.map((row) => {
              const managedStack = composeStackByName.get(row.name) ?? null;
              if (!managedStack) {
                return (
                  <div
                    key={row.name}
                    className="hg-compose-stack-row"
                    data-testid={`docker-compose-stack-row-${row.name}`}
                  >
                    <div className="hg-compose-stack-main">
                      <div className="hg-compose-stack-head">
                        <span className="hg-dm-drive-model">{row.name}</span>
                        {row.pendingBadge ? (
                          <span
                            className="hg-dm-status-pill hg-pill-warn"
                            data-testid={`docker-compose-stack-pending-${row.name}`}
                          >
                            {row.pendingBadge}
                          </span>
                        ) : null}
                      </div>
                      <div className="hg-dm-docker-meta hg-tabular-nums">
                        <span data-testid={`docker-compose-stack-containers-${row.name}`}>
                          {row.containerCount > 0
                            ? `容器 ${row.runningContainerCount}/${row.containerCount} 运行中`
                            : '0 个容器'}
                        </span>
                        {row.updatedAt > 0 ? (
                          <>
                            <span>·</span>
                            <span>最近更新：{formatComposeStackUpdatedAt(row.updatedAt)}</span>
                          </>
                        ) : null}
                        <span>·</span>
                        <span>待宿主级权限确认后纳管</span>
                      </div>
                    </div>
                    <div className="hg-wb-actions hg-compose-stack-actions">
                      <button
                        type="button"
                        className="hg-btn hg-btn-sm"
                        onClick={() => onRequestComposeStackNameFill(row.name)}
                        data-testid={`docker-compose-stack-edit-${row.name}`}
                      >
                        <span>仅填入栈名</span>
                      </button>
                      <button
                        type="button"
                        className="hg-btn hg-btn-sm"
                        onClick={() => onInspectComposeStackContainers(row.name)}
                        data-testid={`docker-compose-stack-inspect-${row.name}`}
                      >
                        <span>查看容器</span>
                      </button>
                    </div>
                  </div>
                );
              }
              const isSelected = selectedComposeStack === managedStack.name;
              const statusLabel =
                managedStack.status === 'running'
                  ? '● 运行中'
                  : managedStack.status === 'partial'
                    ? '◐ 部分运行'
                    : managedStack.status === 'stopped'
                      ? '○ 已停止'
                      : '○ 未启动';
              const statusPillClass =
                managedStack.status === 'running'
                  ? 'hg-pill-ok'
                  : managedStack.status === 'partial'
                    ? 'hg-pill-warn'
                    : 'hg-pill-neutral';
              const actionDisabled =
                mutationBusy || hasActivePullOrComposeOp || composeStackLoading;
              const lifecycleControls = resolveComposeStackLifecycleControls(managedStack);
              return (
                <div
                  key={row.name}
                  className={`hg-compose-stack-row${isSelected ? ' is-selected' : ''}`}
                  data-testid={`docker-compose-stack-row-${row.name}`}
                >
                  <div className="hg-compose-stack-main">
                    <div className="hg-compose-stack-head">
                      <span className="hg-dm-drive-model">{row.name}</span>
                      <span
                        className={`hg-dm-status-pill ${statusPillClass}`}
                        data-testid={`docker-compose-stack-status-${row.name}`}
                      >
                        {statusLabel}
                      </span>
                      {managedStack.hasEnv ? (
                        <span
                          className="hg-dm-status-pill hg-pill-system hg-tabular-nums"
                          title="已配置栈内独立 .env 变量文件"
                        >
                          .env · {managedStack.envCount ?? 0}
                        </span>
                      ) : null}
                      {row.pendingBadge ? (
                        <span
                          className="hg-dm-status-pill hg-pill-warn"
                          data-testid={`docker-compose-stack-pending-${row.name}`}
                        >
                          {row.pendingBadge}
                        </span>
                      ) : null}
                    </div>
                    <div className="hg-dm-docker-meta hg-tabular-nums">
                      <span>服务 {managedStack.serviceCount ?? 0} 个</span>
                      <span>·</span>
                      <span data-testid={`docker-compose-stack-containers-${row.name}`}>
                        容器 {managedStack.runningCount ?? row.runningContainerCount}/
                        {managedStack.totalCount ?? row.containerCount} 运行中
                      </span>
                      {row.updatedAt > 0 ? (
                        <>
                          <span>·</span>
                          <span>最近更新：{formatComposeStackUpdatedAt(row.updatedAt)}</span>
                        </>
                      ) : null}
                      {lifecycleControls.isEmptyStack ? (
                        <>
                          <span>·</span>
                          <span data-testid={`docker-compose-empty-hint-${row.name}`}>
                            已保留配置，点击「重新部署」重建容器
                          </span>
                        </>
                      ) : null}
                      {managedStack.containers && managedStack.containers.length > 0 ? (
                        <>
                          <span>·</span>
                          <span>
                            {managedStack.containers
                              .slice(0, 3)
                              .map((c) => c.name)
                              .join('、')}
                            {managedStack.containers.length > 3
                              ? ` 等 ${managedStack.containers.length} 个`
                              : ''}
                          </span>
                        </>
                      ) : null}
                    </div>
                  </div>
                  <div className="hg-wb-actions hg-compose-stack-actions">
                    <button
                      type="button"
                      className={`hg-btn hg-btn-sm${isSelected ? ' hg-btn-primary' : ''}`}
                      disabled={composeStackLoading}
                      onClick={() => onLoadComposeStackDetail(managedStack.name)}
                      data-testid={`docker-compose-edit-btn-${row.name}`}
                    >
                      <span>{isSelected ? '编辑中' : '编辑'}</span>
                    </button>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      onClick={() => onRequestComposeStackNameFill(row.name)}
                      data-testid={`docker-compose-stack-edit-${row.name}`}
                    >
                      <span>仅填入栈名</span>
                    </button>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      onClick={() => onInspectComposeStackContainers(row.name)}
                      data-testid={`docker-compose-stack-inspect-${row.name}`}
                    >
                      <span>查看容器</span>
                    </button>
                    {lifecycleControls.primaryAction === 'redeploy' ? (
                      <button
                        type="button"
                        className="hg-btn hg-btn-sm"
                        disabled={actionDisabled || !lifecycleControls.canRedeploy}
                        title="当前编排栈已无容器，仅保留配置；点击将复用已保存的 YAML 与 .env 重新部署"
                        onClick={() => onRedeployComposeStack(managedStack.name)}
                        data-testid={`docker-compose-redeploy-btn-${row.name}`}
                      >
                        <HyperGlassIcon name="play" size={14} />
                        <span>重新部署</span>
                      </button>
                    ) : (
                      <button
                        type="button"
                        className="hg-btn hg-btn-sm"
                        disabled={actionDisabled || !lifecycleControls.canStart}
                        onClick={() => onComposeStackAction(managedStack.name, 'start')}
                        data-testid={`docker-compose-start-btn-${row.name}`}
                      >
                        <HyperGlassIcon name="play" size={14} />
                        <span>启动</span>
                      </button>
                    )}
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      disabled={actionDisabled || !lifecycleControls.canStop}
                      onClick={() => onComposeStackAction(managedStack.name, 'stop')}
                      data-testid={`docker-compose-stop-btn-${row.name}`}
                    >
                      <HyperGlassIcon name="pause" size={14} />
                      <span>停止</span>
                    </button>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      disabled={actionDisabled || !lifecycleControls.canRestart}
                      onClick={() => onComposeStackAction(managedStack.name, 'restart')}
                      data-testid={`docker-compose-restart-btn-${row.name}`}
                    >
                      <HyperGlassIcon name="refresh" size={14} />
                      <span>重启</span>
                    </button>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      disabled={actionDisabled}
                      onClick={() => onPullComposeStack(managedStack.name)}
                      data-testid={`docker-compose-pull-btn-${row.name}`}
                    >
                      <HyperGlassIcon name="upgrade-arrow" size={14} />
                      <span>拉取更新</span>
                    </button>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                      disabled={actionDisabled}
                      onClick={() => onRequestComposeDown(managedStack)}
                      data-testid={`docker-compose-down-btn-${row.name}`}
                    >
                      <HyperGlassIcon name="trash-uninstall" size={14} />
                      <span>清理</span>
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>

      <div className="hg-modal-info-box hg-compose-editor-card">
        <div className="hg-wb-toolbar">
          <div className="hg-dm-panel-title-wrap">
            <h2 className="hg-dm-panel-title">
              {composeStackName.trim()
                ? `${composeStackName.trim()} · docker-compose.yml`
                : 'Compose 编排配置 · docker-compose.yml'}
            </h2>
            {composeDraftDirty ? (
              <span
                className="hg-dm-status-pill hg-pill-warn"
                data-testid="docker-compose-draft-dirty-pill"
              >
                有未保存修改
              </span>
            ) : null}
          </div>
          <div className="hg-wb-actions">
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              disabled={!composeYaml.trim() || hasActivePullOrComposeOp || mutationBusy || composeStackLoading}
              onClick={onDeployCompose}
              data-testid="docker-compose-deploy-btn"
            >
              <HyperGlassIcon name="check-circle" size={15} />
              <span>
                {activePullOrComposeKind === 'compose_up'
                  ? '正在部署编排…'
                  : activePullOrComposeKind === 'compose_pull'
                    ? '正在拉取更新…'
                    : activePullOrComposeKind === 'compose_down'
                      ? '正在清理编排栈…'
                      : '验证并部署 Compose'}
              </span>
            </button>
          </div>
        </div>
        {composeStackLoading ? (
          <div className="hg-wb-muted-text" style={{ fontSize: 13 }}>
            正在加载编排栈配置与环境变量…
          </div>
        ) : null}
        {selectedComposeStack && !composeStackHasSourceYaml ? (
          <div className="hg-modal-info-box" style={{ fontSize: 12.5 }}>
            该编排栈为旧版本部署，未单独保存原始模板，当前展示的是已审计规范化后的 compose.yaml；重新部署后将自动保留您编写的源模板与变量引用。
          </div>
        ) : null}
        {composeStackPendingCandidate ? (
          <div className="hg-modal-info-box" style={{ fontSize: 12.5 }}>
            <div className="hg-wb-toolbar">
              <span>检测到该编排栈存在未确认的候选更新配置。</span>
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                onClick={() => onLoadCandidateYaml(composeStackPendingCandidate)}
                data-testid="docker-compose-load-candidate-btn"
              >
                载入候选 YAML
              </button>
            </div>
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
            aria-invalid={composeStackError ? true : undefined}
            aria-describedby={composeStackError ? 'docker-compose-stack-name-error' : undefined}
            onChange={(e) => onChangeComposeStackName(e.target.value)}
            data-testid="docker-compose-stack-name-input"
          />
          {composeStackError ? (
            <div
              id="docker-compose-stack-name-error"
              role="alert"
              className="hg-modal-danger-box"
              style={{ marginTop: 8 }}
              data-testid="docker-compose-stack-name-error"
            >
              {composeStackError}
            </div>
          ) : null}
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
          aria-invalid={composeYamlError ? true : undefined}
          aria-describedby={composeYamlError ? 'docker-compose-yaml-error' : undefined}
          onChange={(e) => onChangeComposeYaml(e.target.value)}
          placeholder="粘贴或输入 docker-compose.yml 配置内容…"
          aria-label="Docker Compose YAML 编辑器"
          rows={11}
        />
        {composeYamlError ? (
          <div
            id="docker-compose-yaml-error"
            role="alert"
            className="hg-modal-danger-box"
            data-testid="docker-compose-yaml-error"
          >
            {composeYamlError}
          </div>
        ) : null}

        <div className="hg-compose-env-panel" data-testid="docker-compose-env-panel">
          <div className="hg-wb-toolbar">
            <div>
              <div className="hg-field-label" style={{ marginBottom: 2 }}>
                栈内环境变量（.env · 仅当前编排栈生效，权限 0600）
              </div>
              <div className="hg-wb-muted-text" style={{ fontSize: 12 }}>
                在 YAML 中通过 {'${VAR}'} 或 {'${VAR:-默认值}'} 引用；部署前按本栈 .env 展开并执行安全审计，绝不读取宿主机环境变量。
              </div>
            </div>
            <div className="hg-wb-actions">
              {selectedComposeStack && composeEnvRows.some((row) => row.secret) ? (
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={composeStackLoading}
                  onClick={onToggleComposeEnvReveal}
                  data-testid="docker-compose-env-reveal-btn"
                >
                  <span>{composeEnvRevealed ? '隐藏密钥' : '显示密钥'}</span>
                </button>
              ) : null}
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                disabled={mutationBusy || composeStackLoading}
                onClick={onAddComposeEnvRow}
                data-testid="docker-compose-env-add-btn"
              >
                <HyperGlassIcon name="plus" size={14} />
                <span>添加变量</span>
              </button>
            </div>
          </div>
          {composeEnvRows.length === 0 ? (
            <div className="hg-wb-muted-text" style={{ fontSize: 12.5 }}>
              暂未配置栈内环境变量。点击「添加变量」可为当前编排栈定义端口、数据路径或密钥。
            </div>
          ) : (
            <div className="hg-compose-env-rows">
              {composeEnvRows.map((row, idx) => (
                <div
                  key={row.id}
                  className="hg-compose-env-row"
                  data-testid={`docker-compose-env-row-${idx}`}
                >
                  <input
                    type="text"
                    className="hg-input hg-tabular-nums hg-compose-env-key"
                    placeholder="例如 APP_PORT"
                    value={row.key}
                    aria-label={`环境变量名 ${idx + 1}`}
                    onChange={(e) => onUpdateComposeEnvRow(row.id, 'key', e.target.value)}
                    data-testid={`docker-compose-env-key-${idx}`}
                  />
                  <input
                    type={row.secret && !composeEnvRevealed && !row.keepExisting ? 'password' : 'text'}
                    className="hg-input hg-tabular-nums hg-compose-env-val"
                    placeholder={
                      row.keepExisting
                        ? '••••••（保留已保存密钥，输入新值可覆盖）'
                        : '变量值'
                    }
                    value={row.value}
                    aria-label={`环境变量值 ${idx + 1}`}
                    onChange={(e) => onUpdateComposeEnvRow(row.id, 'value', e.target.value)}
                    data-testid={`docker-compose-env-val-${idx}`}
                  />
                  {row.secret ? (
                    <span className="hg-dm-status-pill hg-pill-warn">密钥</span>
                  ) : null}
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                    aria-label={`移除环境变量 ${row.key || idx + 1}`}
                    onClick={() => onRemoveComposeEnvRow(row.id)}
                    data-testid={`docker-compose-env-remove-${idx}`}
                  >
                    <HyperGlassIcon name="close" size={14} />
                  </button>
                </div>
              ))}
            </div>
          )}
        </div>
      </div>
    </>
  );
};
