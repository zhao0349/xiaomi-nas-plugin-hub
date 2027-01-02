import React from 'react';
import { HyperGlassCheckbox } from '../../../frontend/src/components/HyperGlassCheckbox';
import { HyperGlassModal } from '../../../frontend/src/components/HyperGlassModal';
import type { OperationSnapshot } from '../../../frontend/src/lib/operationState';
import type { PendingComposeSwitchAction } from './composeDraftState';
import type { DockerComposeStackItem } from './model';

export interface ComposeModalsProps {
  mutationBusy: boolean;
  activePullOrComposeOp: OperationSnapshot | null;
  composeStackLoading: boolean;
  composeStackName: string;
  selectedComposeStack: string | null;
  composeDownTarget: DockerComposeStackItem | null;
  composeDownRemoveConfig: boolean;
  onChangeComposeDownRemoveConfig: (checked: boolean) => void;
  onCloseComposeDownModal: () => void;
  onConfirmComposeDown: () => void;
  pendingComposeSwitch: PendingComposeSwitchAction | null;
  onClosePendingComposeSwitch: () => void;
  onConfirmPendingComposeSwitch: () => void;
  pendingStackNameFill: string | null;
  onClosePendingStackNameFill: () => void;
  onConfirmPendingStackNameFill: (stackName: string) => void;
}

export const ComposeModals: React.FC<ComposeModalsProps> = ({
  mutationBusy,
  activePullOrComposeOp,
  composeStackLoading,
  composeStackName,
  selectedComposeStack,
  composeDownTarget,
  composeDownRemoveConfig,
  onChangeComposeDownRemoveConfig,
  onCloseComposeDownModal,
  onConfirmComposeDown,
  pendingComposeSwitch,
  onClosePendingComposeSwitch,
  onConfirmPendingComposeSwitch,
  pendingStackNameFill,
  onClosePendingStackNameFill,
  onConfirmPendingStackNameFill,
}) => (
  <>
    {/* 3-Zone Compose Stack Clean (down) Confirmation Modal */}
    <HyperGlassModal
      isOpen={composeDownTarget !== null}
      modalId="docker-compose-down-modal"
      title={composeDownTarget ? `清理 Compose 编排栈 · ${composeDownTarget.name}` : '清理 Compose 编排栈'}
      subtitle="将停止并移除该编排栈创建的容器与专属网络，默认保留所有命名数据卷与 NAS 目录数据"
      size="default"
      triggerElementId={
        composeDownTarget ? `docker-compose-down-btn-${composeDownTarget.name}` : undefined
      }
      closeDisabled={mutationBusy}
      backdropTestId="docker-compose-down-modal"
      closeAriaLabel="关闭清理编排栈弹窗"
      onClose={onCloseComposeDownModal}
      footer={({ onRequestClose }) => (
        <>
          <button type="button" className="hg-btn" disabled={mutationBusy} onClick={onRequestClose}>
            取消
          </button>
          <button
            type="button"
            className="hg-btn hg-btn-danger"
            disabled={mutationBusy || Boolean(activePullOrComposeOp)}
            onClick={onConfirmComposeDown}
            data-testid="docker-compose-down-confirm-btn"
          >
            <span>{mutationBusy ? '正在提交清理…' : '确认清理编排栈'}</span>
          </button>
        </>
      )}
    >
      {composeDownTarget ? (
        <div className="hg-workbench-stack" style={{ gap: 12 }}>
          <div className="hg-modal-info-box">
            <div>
              <strong>数据安全保护：</strong>
              执行 <code>docker compose down --remove-orphans</code> 仅移除该编排栈的容器与网络，绝不传递{' '}
              <code>--volumes</code>，也不会删除 <code>/nas/pool0</code> 下的用户持久化数据。
            </div>
            <div style={{ marginTop: 6 }}>
              当前状态：服务 {composeDownTarget.serviceCount ?? 0} 个 · 运行中容器{' '}
              {composeDownTarget.runningCount ?? 0}/{composeDownTarget.totalCount ?? 0} 个
            </div>
          </div>
          <HyperGlassCheckbox
            id="docker-compose-down-remove-config-checkbox"
            checked={composeDownRemoveConfig}
            disabled={mutationBusy}
            onChange={onChangeComposeDownRemoveConfig}
            label="清理完成后同时删除已保存的 Compose 配置文件与栈内 .env 文件（仅清理配置文件，不影响 NAS 数据卷）"
            testId="docker-compose-down-remove-config-checkbox"
          />
        </div>
      ) : null}
    </HyperGlassModal>

    {/* Unsaved Compose Draft Switch Confirmation Modal */}
    <HyperGlassModal
      isOpen={pendingComposeSwitch !== null}
      modalId="docker-compose-switch-confirm-modal"
      title="放弃未保存的 Compose 草稿？"
      subtitle="当前编排栈存在尚未部署的 YAML 或环境变量修改，切换目标后将被清空"
      size="default"
      closeDisabled={composeStackLoading}
      backdropTestId="docker-compose-switch-confirm-modal"
      closeAriaLabel="关闭切换编排栈确认弹窗"
      onClose={onClosePendingComposeSwitch}
      footer={({ onRequestClose }) => (
        <>
          <button
            type="button"
            className="hg-btn"
            onClick={onRequestClose}
            data-testid="docker-compose-switch-cancel-btn"
          >
            保留当前草稿
          </button>
          <button
            type="button"
            className="hg-btn hg-btn-danger"
            onClick={onConfirmPendingComposeSwitch}
            data-testid="docker-compose-switch-confirm-btn"
          >
            放弃草稿并切换
          </button>
        </>
      )}
    >
      {pendingComposeSwitch ? (
        <div className="hg-modal-info-box">
          {pendingComposeSwitch.kind === 'new' ? (
            <div>
              当前草稿（{composeStackName.trim() || selectedComposeStack || '未命名编排栈'}）包含未提交的修改。确定放弃当前草稿并新建空白编排栈吗？
            </div>
          ) : (
            <div>
              当前草稿（{composeStackName.trim() || selectedComposeStack || '未命名编排栈'}）包含未提交的修改。确定放弃当前草稿并切换至编排栈「
              <code>{pendingComposeSwitch.stackName}</code>」吗？
            </div>
          )}
        </div>
      ) : null}
    </HyperGlassModal>

    {/* Compose Stack Name Switch Confirmation Modal */}
    <HyperGlassModal
      isOpen={pendingStackNameFill !== null}
      modalId="docker-compose-stack-name-switch-modal"
      title="确认仅切换编排栈名称"
      subtitle="该操作只会修改栈名输入框，不会读取已有栈的 YAML 配置"
      backdropTestId="docker-compose-stack-name-switch-modal"
      dialogTestId="docker-compose-stack-name-switch-dialog"
      closeAriaLabel="关闭切换编排栈名称确认弹窗"
      onClose={onClosePendingStackNameFill}
      footer={({ onRequestClose }) => (
        <>
          <button type="button" className="hg-btn" onClick={onRequestClose}>
            取消
          </button>
          <button
            type="button"
            className="hg-btn hg-btn-primary"
            onClick={() => {
              if (pendingStackNameFill) {
                onConfirmPendingStackNameFill(pendingStackNameFill);
              }
              onClosePendingStackNameFill();
            }}
            data-testid="docker-compose-stack-name-switch-confirm-btn"
          >
            确认仅填入栈名
          </button>
        </>
      )}
    >
      {pendingStackNameFill ? (
        <div className="hg-workbench-stack" style={{ gap: 12 }}>
          <div className="hg-modal-info-box">
            <div>
              编辑器中当前存在未提交的 YAML 草稿
              {composeStackName.trim()
                ? `（原目标栈名：「${composeStackName.trim()}」）`
                : '（尚未指定目标栈名）'}
              。
            </div>
            <div style={{ marginTop: 6 }}>
              继续后仅会将栈名改为「<strong>{pendingStackNameFill}</strong>」，
              <strong>不会</strong>载入该栈现有的 <code>docker-compose.yml</code>，当前 YAML 与环境变量草稿会原样保留。请确认是否继续，避免误将当前草稿部署到新目标栈。
            </div>
          </div>
        </div>
      ) : null}
    </HyperGlassModal>
  </>
);
