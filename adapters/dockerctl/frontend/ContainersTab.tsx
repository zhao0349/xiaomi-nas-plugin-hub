import React from 'react';
import { AdaptivePicker } from '../../../frontend/src/components/AdaptivePicker';
import { HyperGlassCheckbox } from '../../../frontend/src/components/HyperGlassCheckbox';
import { HyperGlassIcon } from '../../../frontend/src/components/HyperGlassIcon';
import { StatusPill } from '../../../frontend/src/components/StatusPill';
import {
  DOCKER_RESTART_POLICY_OPTIONS,
  isProtectedDockerContainer,
  resolveDockerContainerRemoveEligibility,
  resolveDockerContainerUpgradeEligibility,
  resolveDockerContainersEmptyState,
  type DockerContainerItem,
  type DockerRestartPolicy,
} from './model';

export interface ContainersTabProps {
  containers: DockerContainerItem[];
  containerStackFilter: string | null;
  onClearStackFilter: () => void;
  liveSnapshotLoaded: boolean;
  selectedIds: string[];
  mutationBusy: boolean;
  composeStackLoading: boolean;
  hasActivePullOrComposeOp: boolean;
  onToggleSelectContainer: (id: string) => void;
  onOpenLogs: (container: DockerContainerItem) => void;
  onToggleContainerState: (container: DockerContainerItem) => void;
  onOpenProtectedRestart: (container: DockerContainerItem) => void;
  onOpenUpgrade: (container: DockerContainerItem) => void;
  onManageComposeStack: (stackName: string) => void;
  onOpenRemoveContainer: (container: DockerContainerItem) => void;
  onRestartPolicyChange: (id: string, nextPolicy: DockerRestartPolicy) => void;
}

export const ContainersTab: React.FC<ContainersTabProps> = ({
  containers,
  containerStackFilter,
  onClearStackFilter,
  liveSnapshotLoaded,
  selectedIds,
  mutationBusy,
  composeStackLoading,
  hasActivePullOrComposeOp,
  onToggleSelectContainer,
  onOpenLogs,
  onToggleContainerState,
  onOpenProtectedRestart,
  onOpenUpgrade,
  onManageComposeStack,
  onOpenRemoveContainer,
  onRestartPolicyChange,
}) => (
  <>
    {containerStackFilter ? (
      <div
        className="hg-modal-info-box hg-wb-toolbar"
        data-testid="docker-containers-stack-filter-bar"
      >
        <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8 }}>
          <span>已按 Compose 栈筛选：</span>
          <span className="hg-dm-status-pill hg-pill-system">{containerStackFilter}</span>
          <span className="hg-tabular-nums" style={{ fontSize: 12.5, color: 'var(--text-secondary)' }}>
            共 {containers.length} 个关联容器
          </span>
        </div>
        <button
          type="button"
          className="hg-btn hg-btn-sm"
          onClick={onClearStackFilter}
          data-testid="docker-containers-clear-stack-filter"
        >
          清除筛选
        </button>
      </div>
    ) : null}
    {containers.length === 0 ? (() => {
      if (containerStackFilter) {
        return (
          <div className="hg-modal-info-box hg-wb-toolbar" data-testid="docker-containers-stack-empty-state">
            <span>编排栈「{containerStackFilter}」当前没有关联容器。</span>
            <button
              type="button"
              className="hg-btn hg-btn-sm"
              onClick={onClearStackFilter}
            >
              显示全部容器
            </button>
          </div>
        );
      }
      const emptyPresentation = resolveDockerContainersEmptyState(liveSnapshotLoaded);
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
      const upgradeEligibility = resolveDockerContainerUpgradeEligibility(container);
      const removeEligibility = resolveDockerContainerRemoveEligibility(container);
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
                <HyperGlassCheckbox
                  checked={isChecked}
                  disabled={isProtected || (container.state === 'paused' && !isChecked)}
                  onChange={() => onToggleSelectContainer(container.id)}
                  ariaLabel={`选择容器 ${container.name}`}
                />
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
                      : container.state === 'paused' ? 'Ⅱ 已暂停' : '○ 已停止'}
                </span>
                {isProtected ? (
                  <StatusPill
                    mode="tooltip"
                    className="hg-dm-status-pill hg-pill-system"
                    testId="docker-miot-protected-badge"
                    popoverTestId="docker-miot-protected-tooltip"
                    content="小米 NAS 系统核心容器，禁止停止或删除"
                  >
                    系统核心
                  </StatusPill>
                ) : null}
                {container.managedByHub ? (
                  <StatusPill
                    mode="tooltip"
                    className="hg-dm-status-pill hg-pill-system"
                    testId={`docker-managed-badge-${container.name}`}
                    popoverTestId={`docker-managed-tooltip-${container.name}`}
                    content="由 Plugin Hub 托管的容器"
                  >
                    插件托管
                  </StatusPill>
                ) : null}
                {container.composeProject ? (
                  <StatusPill
                    mode="tooltip"
                    className="hg-dm-status-pill hg-pill-neutral"
                    testId={`docker-compose-badge-${container.name}`}
                    popoverTestId={`docker-compose-tooltip-${container.name}`}
                    content={`属于 Compose 编排栈 ${container.composeProject}`}
                  >
                    Compose · {container.composeProject}
                  </StatusPill>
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

            <div className="hg-card-btn-pair" style={{ flexWrap: 'wrap' }}>
              <button
                id={`docker-logs-btn-${container.name}`}
                type="button"
                className="hg-btn"
                onClick={() => onOpenLogs(container)}
                data-testid={`docker-logs-btn-${container.name}`}
              >
                <HyperGlassIcon name="terminal-log" size={15} />
                <span>日志</span>
              </button>
              <button
                type="button"
                className="hg-btn"
                disabled={isProtected || mutationBusy || container.state === 'paused'}
                onClick={() => onToggleContainerState(container)}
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
                    : container.state === 'paused' ? '已暂停' : '启动'}
                </span>
              </button>
              {isProtected ? (
                <button
                  id={`docker-protected-restart-btn-${container.name}`}
                  type="button"
                  className="hg-btn"
                  disabled={mutationBusy || hasActivePullOrComposeOp}
                  title="重启小米 NAS 系统核心守护容器 miot_central（需高影响二次确认）"
                  onClick={() => onOpenProtectedRestart(container)}
                  data-testid={`docker-protected-restart-btn-${container.name}`}
                >
                  <HyperGlassIcon name="refresh" size={15} />
                  <span>重启</span>
                </button>
              ) : null}
              {container.composeProject ? (
                <button
                  id={`docker-upgrade-btn-${container.name}`}
                  type="button"
                  className="hg-btn"
                  disabled={mutationBusy || composeStackLoading}
                  title={`跳转到「Compose 编排」页管理编排栈 ${container.composeProject}`}
                  onClick={() => onManageComposeStack(container.composeProject!)}
                  data-testid={`docker-upgrade-btn-${container.name}`}
                >
                  <HyperGlassIcon name="compose-topology" size={15} />
                  <span>管理栈</span>
                </button>
              ) : (
                <button
                  id={`docker-upgrade-btn-${container.name}`}
                  type="button"
                  className="hg-btn"
                  disabled={!upgradeEligibility.supported || mutationBusy || hasActivePullOrComposeOp}
                  title={
                    upgradeEligibility.reason ||
                    '拉取目标镜像并按原配置安全重建升级容器（自动核验健康并保留回滚能力）'
                  }
                  onClick={() => onOpenUpgrade(container)}
                  data-testid={`docker-upgrade-btn-${container.name}`}
                >
                  <HyperGlassIcon name="upgrade-arrow" size={15} />
                  <span>升级</span>
                </button>
              )}
              <button
                id={`docker-remove-container-btn-${container.name}`}
                type="button"
                className="hg-btn hg-btn-danger-subtle"
                disabled={!removeEligibility.allowed || mutationBusy || hasActivePullOrComposeOp}
                title={removeEligibility.reason || `删除已停止容器 ${container.name}（保留数据卷与挂载目录）`}
                onClick={() => onOpenRemoveContainer(container)}
                data-testid={`docker-remove-container-btn-${container.name}`}
              >
                <HyperGlassIcon name="trash-uninstall" size={15} />
                <span>删除</span>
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
              onChange={(next) => onRestartPolicyChange(container.id, next)}
              testId={`docker-restart-picker-${container.name}`}
            />
          </div>
        </div>
      );
    })}
  </>
);
