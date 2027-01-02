import React from 'react';
import { HyperGlassCheckbox } from '../../../frontend/src/components/HyperGlassCheckbox';
import { HyperGlassModal } from '../../../frontend/src/components/HyperGlassModal';
import {
  formatHostPrivilegeRequestSubmitLabel,
  formatHostPrivilegeRevokeSubmitLabel,
  type HostPrivConfirmState,
  type HostPrivRequestModalState,
  type HostPrivRevokeModalState,
} from './hostPrivilegeModalState';
import {
  canSubmitHostPrivilegeRequest,
  canSubmitHostPrivilegeRevoke,
} from '../../../frontend/src/lib/hostPrivilegeChallenge';
import {
  HOST_PRIVILEGE_RISK_ACK_TEXT,
  formatDigestTrustLabel,
} from './model';

export interface HostPrivilegeModalsProps {
  requestModal: HostPrivRequestModalState;
  revokeModal: HostPrivRevokeModalState;
  confirmState: HostPrivConfirmState | null;
  composeCustomUrl: string;
  mutationBusy: boolean;
  onCloseRequestModal: () => void;
  onRequestCheckboxChange: (checked: boolean) => void;
  onSubmitRequest: () => void;
  onCloseRevokeModal: () => void;
  onSubmitRevoke: () => void;
  onCloseConfirmModal: () => void;
  onConfirmHostPrivilegeSubmit: () => void;
}

export const HostPrivilegeModals: React.FC<HostPrivilegeModalsProps> = ({
  requestModal,
  revokeModal,
  confirmState,
  composeCustomUrl,
  mutationBusy,
  onCloseRequestModal,
  onRequestCheckboxChange,
  onSubmitRequest,
  onCloseRevokeModal,
  onSubmitRevoke,
  onCloseConfirmModal,
  onConfirmHostPrivilegeSubmit,
}) => (
  <>
    {/* 3-Zone Out-of-Band Host-Privilege Request Modal (3s countdown + mandatory ack checkbox) */}
    <HyperGlassModal
      isOpen={requestModal.open}
      modalId="docker-host-priv-request-modal"
      title="开启宿主级权限模式"
      subtitle="提交申请后将生成一次性授权码，还需在 NAS 的 root SSH 终端批准后才会生效"
      size="wide"
      triggerElementId="docker-host-privilege-request-btn"
      closeDisabled={requestModal.submitting}
      backdropTestId="docker-host-privilege-request-modal"
      dialogTestId="docker-host-privilege-request-dialog"
      closeAriaLabel="关闭开启宿主级权限弹窗"
      onClose={onCloseRequestModal}
      footer={({ onRequestClose }) => {
        const canSubmit = canSubmitHostPrivilegeRequest({
          hasChallenge: Boolean(requestModal.challenge),
          invalidated: requestModal.invalidated,
          expired: requestModal.expired,
          countdownRemainingSec: requestModal.countdownRemainingSec,
          checkboxChecked: requestModal.checkboxChecked,
          confirmAcked: requestModal.confirmAcked,
          confirmSending: requestModal.confirmSending,
          submitting: requestModal.submitting,
        });
        const submitLabel = formatHostPrivilegeRequestSubmitLabel(requestModal);
        return (
          <>
            <button
              type="button"
              className="hg-btn"
              disabled={requestModal.submitting}
              onClick={onRequestClose}
              data-testid="docker-host-privilege-request-cancel-btn"
            >
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-danger"
              disabled={!canSubmit}
              onClick={onSubmitRequest}
              data-testid="docker-host-privilege-request-submit-btn"
            >
              {submitLabel}
            </button>
          </>
        );
      }}
    >
      <div className="hg-workbench-stack" style={{ gap: 12 }}>
        <div className="hg-modal-danger-box" role="alert">
          <div style={{ fontWeight: 600, marginBottom: 4 }}>高风险操作提醒</div>
          <div>
            开启宿主级权限模式将放宽常规容器隔离。一旦在后续编排中启用特权模式（privileged）、挂载 Docker Socket 或敏感系统目录，容器内进程将可能获得等同于宿主机 root 的控制能力，
            <strong>甚至能够以 root 身份在 NAS 上执行任意命令</strong>
            ，从而绕过管理界面的安全限制。
          </div>
        </div>

        <div className="hg-modal-info-box" style={{ lineHeight: 1.6 }}>
          <div>
            <strong>开启后会发生什么：</strong>
            <span>
              允许部署包含特权模式（privileged）、宿主机网络与命名空间（host / pid / ipc）、设备节点直通、内核能力（cap_add）以及数据池外目录挂载的 Compose 配置，也允许安装并使用非官方自定义来源的 Compose 引擎。
            </span>
          </div>
          <div style={{ marginTop: 8 }}>
            <strong>仍保留的保护与生效方式：</strong>
            <span>
              每次高权限操作执行前仍会再次弹窗核对；/data/docker、/nas/pool0/*/bak 与系统核心容器 miot_central 始终禁止触碰。本次点击确认后仅进入等待批准状态，还需在 10 分钟内通过 root SSH 执行授权命令才会正式开启。
            </span>
          </div>
        </div>

        <div className="hg-modal-info-box">
          <HyperGlassCheckbox
            id="docker-host-priv-ack-checkbox"
            checked={requestModal.checkboxChecked}
            disabled={
              requestModal.loading ||
              requestModal.invalidated ||
              requestModal.expired ||
              requestModal.confirmSending ||
              requestModal.submitting
            }
            onChange={onRequestCheckboxChange}
            label={HOST_PRIVILEGE_RISK_ACK_TEXT}
            testId="docker-host-priv-ack-checkbox"
          />
        </div>

        {requestModal.error || requestModal.invalidated || requestModal.expired ? (
          <div
            className="hg-modal-danger-box"
            role="alert"
            data-testid="docker-host-privilege-request-error"
          >
            {requestModal.error ||
              '本次申请凭证已失效或过期，请关闭弹窗后重新发起申请。'}
          </div>
        ) : null}
      </div>
    </HyperGlassModal>

    {/* 3-Zone Host-Privilege Revoke Confirmation Modal (1s countdown, no checkbox) */}
    <HyperGlassModal
      isOpen={revokeModal.open}
      modalId="docker-host-priv-revoke-modal"
      title="关闭宿主级权限模式"
      subtitle="确认后将立即切回普通编排模式"
      triggerElementId={revokeModal.triggerElementId}
      closeDisabled={revokeModal.submitting}
      backdropTestId="docker-host-privilege-revoke-modal"
      dialogTestId="docker-host-privilege-revoke-dialog"
      closeAriaLabel="关闭退出宿主级权限确认弹窗"
      onClose={onCloseRevokeModal}
      footer={({ onRequestClose }) => {
        const canSubmit = canSubmitHostPrivilegeRevoke({
          hasChallenge: Boolean(revokeModal.challenge),
          invalidated: revokeModal.invalidated,
          expired: revokeModal.expired,
          countdownRemainingSec: revokeModal.countdownRemainingSec,
          submitting: revokeModal.submitting,
        });
        const submitLabel = formatHostPrivilegeRevokeSubmitLabel(revokeModal);
        return (
          <>
            <button
              type="button"
              className="hg-btn"
              disabled={revokeModal.submitting}
              onClick={onRequestClose}
              data-testid="docker-host-privilege-revoke-cancel-btn"
            >
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-danger"
              disabled={!canSubmit}
              onClick={onSubmitRevoke}
              data-testid="docker-host-privilege-revoke-submit-btn"
            >
              {submitLabel}
            </button>
          </>
        );
      }}
    >
      <div className="hg-workbench-stack" style={{ gap: 12 }}>
        <div className="hg-modal-info-box" style={{ lineHeight: 1.6 }}>
          <div>
            <strong>关闭宿主级权限模式后：</strong>
          </div>
          <ul style={{ margin: '6px 0 0 18px', padding: 0 }}>
            <li>立即恢复普通编排隔离规则，后续无法再部署包含特权模式、宿主机网络、设备直通、内核能力或数据池外目录挂载的 Compose 配置；</li>
            <li>此前通过自定义来源安装的第三方 Compose 引擎将被立即禁止执行（磁盘文件仍会保留，重新开启后可恢复使用），官方可信引擎不受影响；</li>
            <li>
              <strong>当前正在运行中的容器不会被自动停止或删除</strong>
              ；若后续需要再次开启，需重新提交申请并通过 root SSH 批准。
            </li>
          </ul>
        </div>

        {revokeModal.error || revokeModal.invalidated || revokeModal.expired ? (
          <div
            className="hg-modal-danger-box"
            role="alert"
            data-testid="docker-host-privilege-revoke-error"
          >
            {revokeModal.error ||
              '本次确认凭证已失效或过期，请关闭弹窗后重新打开再试。'}
          </div>
        ) : null}
      </div>
    </HyperGlassModal>

    {/* 3-Zone Host-Privilege Risk Confirmation Modal */}
    <HyperGlassModal
      isOpen={confirmState !== null}
      modalId="docker-host-priv-confirm-modal"
      title="确认宿主级高权限操作"
      subtitle={confirmState?.payload.message}
      size="wide"
      closeDisabled={mutationBusy}
      backdropTestId="docker-host-privilege-confirm-modal"
      closeAriaLabel="关闭宿主级高风险确认弹窗"
      onClose={onCloseConfirmModal}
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
            className="hg-btn hg-btn-danger"
            disabled={mutationBusy}
            onClick={onConfirmHostPrivilegeSubmit}
            data-testid="docker-host-privilege-confirm-submit"
          >
            我已了解风险并确认执行
          </button>
        </>
      )}
    >
      {confirmState ? (
        <>
          <div className="hg-modal-danger-box" role="alert">
            {confirmState.payload.warning}
          </div>

          {confirmState.payload.actionKind === 'compose_engine_install' ? (
            <div className="hg-modal-info-box">
              <div>
                <strong>目标下载地址：</strong>
                <span className="hg-tabular-nums" style={{ wordBreak: 'break-all' }}>
                  {confirmState.payload.url || composeCustomUrl}
                </span>
              </div>
              {confirmState.payload.actualSha256 ? (
                <div style={{ marginTop: 4 }}>
                  <strong>实测 SHA-256（将记录防篡改）：</strong>
                  <code className="hg-tabular-nums" style={{ wordBreak: 'break-all' }}>
                    {confirmState.payload.actualSha256}
                  </code>
                </div>
              ) : null}
              {confirmState.payload.requestedSha256 ? (
                <div style={{ marginTop: 4 }}>
                  <strong>用户提供 SHA-256：</strong>
                  <code className="hg-tabular-nums" style={{ wordBreak: 'break-all' }}>
                    {confirmState.payload.requestedSha256}
                  </code>
                </div>
              ) : null}
              {confirmState.payload.digestTrustSource ? (
                <div style={{ marginTop: 4 }}>
                  <strong>信任语义标签：</strong>
                  <span>{formatDigestTrustLabel(confirmState.payload.digestTrustSource)}</span>
                </div>
              ) : null}
            </div>
          ) : null}

          <div className="hg-workbench-stack" style={{ marginTop: 12 }}>
            {confirmState.payload.findings.map((finding) => (
              <div key={finding.category} className="hg-modal-info-box">
                <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8 }}>
                  <strong>{finding.title}</strong>
                  <span
                    className={`hg-dm-status-pill ${
                      finding.highRisk ? 'hg-pill-danger' : 'hg-pill-warn'
                    }`}
                  >
                    {finding.highRisk ? '高影响能力' : '扩展能力'}
                  </span>
                </div>
                {finding.summary ? (
                  <div style={{ marginTop: 4, fontSize: 12.5 }}>{finding.summary}</div>
                ) : null}
                {finding.items.length > 0 ? (
                  <ul style={{ margin: '6px 0 0 18px', padding: 0, fontSize: 12.5 }}>
                    {finding.items.map((item) => (
                      <li key={item} style={{ wordBreak: 'break-all' }}>
                        {item}
                      </li>
                    ))}
                  </ul>
                ) : null}
              </div>
            ))}
          </div>
        </>
      ) : null}
    </HyperGlassModal>
  </>
);
