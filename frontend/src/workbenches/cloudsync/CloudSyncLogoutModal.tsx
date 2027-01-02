import React from 'react';
import { HyperGlassCheckbox } from '../../components/HyperGlassCheckbox';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import {
  type CloudLogoutRecoveryActionType,
  type CloudSyncProviderId,
  type CloudSyncState,
  getCloudLogoutModalPresentation,
} from '../../lib/pluginWorkbenches';

export interface CloudSyncLogoutModalProps {
  providerId: CloudSyncProviderId;
  state: CloudSyncState;
  logoutActionError: string | null;
  onClose: () => void;
  onToggleWipeLocalData: (checked: boolean) => void;
  onConfirmLogout: () => void;
  onRecoveryAction: (actionType: CloudLogoutRecoveryActionType) => void;
}

export const CloudSyncLogoutModal: React.FC<CloudSyncLogoutModalProps> = ({
  providerId,
  state,
  logoutActionError,
  onClose,
  onToggleWipeLocalData,
  onConfirmLogout,
  onRecoveryAction,
}) => {
  const logoutModalPresentation = getCloudLogoutModalPresentation(state);

  return (
    <HyperGlassModal
      isOpen={state.logoutModalOpen}
      modalId={`cloudsync-logout-modal-${providerId}`}
      title={logoutModalPresentation.title}
      titleTestId="cloudsync-logout-title"
      closeDisabled={state.logoutBusy}
      closeAriaLabel="关闭退出账号确认弹窗"
      closeButtonAutoFocus
      closeTestId="cloudsync-logout-close-btn"
      triggerElementId="cloudsync-open-logout-modal-btn"
      backdropTestId="cloudsync-logout-modal"
      onClose={onClose}
      footer={
        <button
          type="button"
          disabled={state.logoutBusy}
          className={`hg-btn ${
            logoutModalPresentation.primaryButtonTone === 'danger'
              ? 'hg-btn-danger'
              : 'hg-btn-primary'
          }`}
          onClick={onConfirmLogout}
          data-testid="cloudsync-logout-primary-btn"
        >
          {logoutModalPresentation.primaryButtonLabel}
        </button>
      }
    >
      <div className="hg-workbench-stack" style={{ gap: 12 }}>
        <HyperGlassCheckbox
          id={`cloudsync-logout-wipe-${providerId}`}
          checked={state.logoutWipeLocalData}
          disabled={state.logoutBusy}
          onChange={onToggleWipeLocalData}
          label={logoutModalPresentation.checkboxLabel}
          testId="cloudsync-logout-wipe-checkbox"
        />

        {/* In-Place Mutually Exclusive Body Copy & Completed Paths */}
        <div
          className={
            state.logoutWipeLocalData ? 'hg-modal-danger-box' : 'hg-modal-info-box'
          }
          data-testid="cloudsync-logout-body-box"
        >
          <p style={{ margin: 0 }} data-testid="cloudsync-logout-body-copy">
            {logoutModalPresentation.bodyCopy}
          </p>

          {logoutModalPresentation.showCompletedPaths ? (
            <div style={{ marginTop: 10 }} data-testid="cloudsync-logout-completed-paths">
              <div
                style={{
                  fontSize: 12,
                  fontWeight: 600,
                  marginBottom: 4,
                  color: 'var(--text-primary)',
                }}
              >
                {logoutModalPresentation.completedPathsHeader}
              </div>
              <div className="hg-completed-path-list hg-tabular-nums">
                {logoutModalPresentation.formattedCompletedPaths.map((line) => (
                  <div key={line}>• {line}</div>
                ))}
              </div>
            </div>
          ) : null}
        </div>

        {logoutActionError ? (
          <div
            className="hg-modal-danger-box"
            role="alert"
            data-testid="cloudsync-logout-error-box"
          >
            {logoutActionError}
          </div>
        ) : null}

        {/* Failure Recovery Banner if a logout error occurred (PR #29 Review Item 2) */}
        {logoutModalPresentation.recovery ? (
          <div
            className="hg-modal-danger-box"
            role="alert"
            data-testid="cloudsync-logout-recovery-box"
          >
            <div style={{ marginBottom: 8 }}>{logoutModalPresentation.recovery.message}</div>
            <button
              type="button"
              className="hg-btn hg-btn-sm hg-btn-primary"
              disabled={state.logoutBusy}
              onClick={() => onRecoveryAction(logoutModalPresentation.recovery!.actionType)}
              data-testid="cloudsync-logout-recovery-action-btn"
            >
              {logoutModalPresentation.recovery.actionLabel}
            </button>
          </div>
        ) : null}
      </div>
    </HyperGlassModal>
  );
};
