import React from 'react';
import { HyperGlassModal } from './HyperGlassModal';

export interface ConfirmActionModalProps {
  isOpen: boolean;
  modalId: string;
  title: React.ReactNode;
  subtitle?: React.ReactNode;
  impactSummary: React.ReactNode;
  impactTone?: 'info' | 'danger';
  errorMessage?: string | null;
  confirmLabel: string;
  pendingLabel: string;
  cancelLabel?: string;
  closeAriaLabel?: string;
  busy?: boolean;
  triggerElementId?: string;
  dialogTestId?: string;
  confirmTestId?: string;
  cancelTestId?: string;
  errorTestId?: string;
  onClose: () => void;
  onConfirm: () => void;
}

/**
 * Shared confirmation modal wrapper built on HyperGlassModal for destructive actions.
 * Delegates backdrop, portal, scroll lock, single-layer Escape dismissal, and trigger
 * focus restoration to HyperGlassModal while standardizing impact summary, alert errors,
 * and busy-state disabling.
 */
export const ConfirmActionModal: React.FC<ConfirmActionModalProps> = ({
  isOpen,
  modalId,
  title,
  subtitle,
  impactSummary,
  impactTone = 'info',
  errorMessage,
  confirmLabel,
  pendingLabel,
  cancelLabel = '取消',
  closeAriaLabel,
  busy = false,
  triggerElementId,
  dialogTestId,
  confirmTestId,
  cancelTestId,
  errorTestId,
  onClose,
  onConfirm,
}) => {
  return (
    <HyperGlassModal
      isOpen={isOpen}
      modalId={modalId}
      title={title}
      subtitle={subtitle}
      closeDisabled={busy}
      closeAriaLabel={closeAriaLabel}
      triggerElementId={triggerElementId}
      dialogTestId={dialogTestId}
      onClose={() => {
        if (!busy) {
          onClose();
        }
      }}
      footer={({ onRequestClose }) => (
        <>
          <button
            type="button"
            className="hg-btn"
            disabled={busy}
            onClick={onRequestClose}
            data-testid={cancelTestId}
          >
            {cancelLabel}
          </button>
          <button
            type="button"
            className="hg-btn hg-btn-danger"
            disabled={busy}
            onClick={() => {
              if (!busy) {
                onConfirm();
              }
            }}
            data-testid={confirmTestId}
          >
            {busy ? pendingLabel : confirmLabel}
          </button>
        </>
      )}
    >
      <div className="hg-workbench-stack" style={{ gap: 12 }}>
        <div className={impactTone === 'danger' ? 'hg-modal-danger-box' : 'hg-modal-info-box'}>
          {impactSummary}
        </div>
        {errorMessage ? (
          <div className="hg-modal-danger-box" role="alert" data-testid={errorTestId}>
            {errorMessage}
          </div>
        ) : null}
      </div>
    </HyperGlassModal>
  );
};
