import React from 'react';
import type { DockerHostPrivilegeStatus } from '../../../frontend/src/lib/pluginWorkbenches';
import type {
  DockerPendingContainerUpgradeItem,
  DockerUnconfirmedComposeDeploymentItem,
} from './model';
import type { HostPrivSyncUiMode } from './hostPrivilegeModalState';

const RECOVERY_STATE_LABELS: Record<string, string> = {
  running: '运行中',
  created: '已创建未启动',
  exited: '已停止',
  paused: '已暂停',
  restarting: '正在重启',
  dead: '已失效',
  removing: '正在移除',
};

export function unexpectedRecoveryState(tx: DockerPendingContainerUpgradeItem): boolean {
  return (
    tx.backupExists &&
    !(tx.wasRunning
      ? tx.newContainerState === 'running'
      : ['created', 'exited'].includes(tx.newContainerState))
  );
}

export interface DockerStatusBannersProps {
  hostPrivilege: DockerHostPrivilegeStatus | null;
  hostPrivBannerRef: React.RefObject<HTMLDivElement | null>;
  hostPrivBannerHighlighted: boolean;
  hostPrivPendingRemainingSec: number;
  hostPrivSyncUiMode: HostPrivSyncUiMode;
  formatHostPrivExpiry: (hp: DockerHostPrivilegeStatus) => string;
  mutationBusy: boolean;
  refreshingOverview: boolean;
  onCopySshCommand: (cmd: string, label: string) => void;
  onRefreshHostPrivilege: () => void;
  onCancelPendingHostPrivilege: () => void;
  onOpenHostPrivilegeRevokeModal: (triggerId: string) => void;
  pendingContainerUpgrades: DockerPendingContainerUpgradeItem[];
  onRecoverPendingUpgrade: (
    tx: DockerPendingContainerUpgradeItem,
    action: 'rollback' | 'finalize',
  ) => void;
  unconfirmedComposeDeployments: DockerUnconfirmedComposeDeploymentItem[];
}

export const DockerStatusBanners: React.FC<DockerStatusBannersProps> = ({
  hostPrivilege,
  hostPrivBannerRef,
  hostPrivBannerHighlighted,
  hostPrivPendingRemainingSec,
  hostPrivSyncUiMode,
  formatHostPrivExpiry,
  mutationBusy,
  refreshingOverview,
  onCopySshCommand,
  onRefreshHostPrivilege,
  onCancelPendingHostPrivilege,
  onOpenHostPrivilegeRevokeModal,
  pendingContainerUpgrades,
  onRecoverPendingUpgrade,
  unconfirmedComposeDeployments,
}) => (
  <>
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
                    onCopySshCommand(hostPrivilege.sshApproveCommand, 'root SSH 授权命令')
                  }
                  data-testid="docker-host-privilege-copy-cmd-btn"
                >
                  <span>复制 SSH 命令</span>
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={hostPrivSyncUiMode === 'manual' || refreshingOverview || mutationBusy}
                  onClick={onRefreshHostPrivilege}
                  data-testid="docker-host-privilege-refresh-btn"
                >
                  <span>{hostPrivSyncUiMode === 'manual' ? '刷新中…' : '刷新状态'}</span>
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={mutationBusy}
                  onClick={onCancelPendingHostPrivilege}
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
                  onOpenHostPrivilegeRevokeModal('docker-host-privilege-revoke-btn')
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
                {tx.inspectUnknown ? (
                  '暂时无法确认容器状态，请刷新后重试。'
                ) : (
                  <>
                    备份旧容器 {tx.backupContainerName || '--'}：
                    {tx.backupExists ? '存在' : '缺失'} · 新容器：
                    {tx.newContainerExists
                      ? RECOVERY_STATE_LABELS[tx.newContainerState] || '状态不明'
                      : '不存在'}
                  </>
                )}
              </div>
              {tx.lastError ? <div>上次记录：{tx.lastError}</div> : null}
            </div>
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
              <button
                type="button"
                className="hg-btn hg-btn-sm hg-btn-danger"
                disabled={mutationBusy || !tx.canRollback}
                onClick={() => onRecoverPendingUpgrade(tx, 'rollback')}
                data-testid={`docker-recover-rollback-${tx.transactionId}`}
              >
                <span>回滚到旧容器</span>
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                disabled={mutationBusy || !tx.canFinalize}
                onClick={() => onRecoverPendingUpgrade(tx, 'finalize')}
                data-testid={`docker-recover-finalize-${tx.transactionId}`}
              >
                <span>
                  {tx.canFinalize && unexpectedRecoveryState(tx)
                    ? `仍保留${RECOVERY_STATE_LABELS[tx.newContainerState]}的新容器，删除旧备份`
                    : '确认保留新容器并清理备份'}
                </span>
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
  </>
);
