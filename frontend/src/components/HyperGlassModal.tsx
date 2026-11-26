import React, { useEffect, useId, useRef } from 'react';
import { acquireModalScrollLock, resolveScrollLockTarget } from '../lib/modalScrollLock';
import { HyperGlassIcon } from './HyperGlassIcon';
import { useModalKeyboardFocus } from './useModalKeyboardFocus';

export interface HyperGlassModalProps {
  isOpen: boolean;
  modalId: string;
  title: React.ReactNode;
  subtitle?: React.ReactNode;
  ariaLabel?: string;
  size?: 'default' | 'wide';
  nested?: boolean;
  coveredByNestedModal?: boolean;
  triggerElementId?: string;
  triggerRef?: React.RefObject<HTMLElement | null>;
  closeDisabled?: boolean;
  closeAriaLabel?: string;
  backdropTestId?: string;
  dialogTestId?: string;
  titleTestId?: string;
  closeTestId?: string;
  closeButtonAutoFocus?: boolean;
  onClose: () => void;
  children: React.ReactNode;
  footer?:
    | React.ReactNode
    | ((ctx: { onRequestClose: () => void; restoreTriggerFocus: () => void }) => React.ReactNode);
}

/**
 * Reusable 3-zone frosted-glass modal primitive enforcing uniform Gaussian blur,
 * jitter-free scroll lock compensation, single-layer Escape dismissal, and focus restoration.
 */
export const HyperGlassModal: React.FC<HyperGlassModalProps> = ({
  isOpen,
  modalId,
  title,
  subtitle,
  ariaLabel,
  size = 'default',
  nested = false,
  coveredByNestedModal = false,
  triggerElementId,
  triggerRef,
  closeDisabled = false,
  closeAriaLabel,
  backdropTestId,
  dialogTestId,
  titleTestId,
  closeTestId,
  closeButtonAutoFocus = false,
  onClose,
  children,
  footer,
}) => {
  const backdropRef = useRef<HTMLDivElement | null>(null);
  const dialogRef = useRef<HTMLDivElement | null>(null);
  const reactTitleId = useId();
  const titleId = `${modalId}-title-${reactTitleId}`;

  const { restoreTriggerFocus } = useModalKeyboardFocus({
    layerId: modalId,
    isOpen,
    dialogRef,
    triggerElementId,
    triggerRef,
    disabled: closeDisabled || coveredByNestedModal,
    onCancel: onClose,
  });

  useEffect(() => {
    if (!isOpen || typeof document === 'undefined') {
      return undefined;
    }
    const target = resolveScrollLockTarget(backdropRef.current);
    return acquireModalScrollLock(target);
  }, [isOpen]);

  if (!isOpen) {
    return null;
  }

  const handleRequestClose = () => {
    if (closeDisabled || coveredByNestedModal) {
      return;
    }
    onClose();
    restoreTriggerFocus();
  };

  const renderedFooter =
    typeof footer === 'function'
      ? footer({ onRequestClose: handleRequestClose, restoreTriggerFocus })
      : footer;

  return (
    <div
      ref={backdropRef}
      className={`hg-modal-backdrop${nested ? ' hg-modal-nested' : ''}`}
      role="presentation"
      onClick={(event) => {
        if (event.target === event.currentTarget) {
          handleRequestClose();
        }
      }}
      data-testid={backdropTestId}
    >
      <div
        ref={dialogRef}
        className={`hg-modal-dialog${size === 'wide' ? ' hg-modal-wide' : ''}`}
        role="dialog"
        aria-modal={coveredByNestedModal ? undefined : 'true'}
        aria-hidden={coveredByNestedModal ? 'true' : undefined}
        aria-labelledby={ariaLabel ? undefined : titleId}
        aria-label={ariaLabel}
        tabIndex={-1}
        data-testid={dialogTestId}
      >
        <div className="hg-modal-header">
          <div className="hg-modal-header-copy">
            <h3 id={titleId} className="hg-modal-title" data-testid={titleTestId}>
              {title}
            </h3>
            {subtitle ? <p className="hg-modal-subtitle">{subtitle}</p> : null}
          </div>
          <button
            type="button"
            className="hg-modal-close-btn"
            aria-label={closeAriaLabel || '关闭弹窗'}
            data-autofocus={closeButtonAutoFocus ? 'true' : undefined}
            disabled={closeDisabled}
            onClick={handleRequestClose}
            data-testid={closeTestId}
          >
            <HyperGlassIcon name="close" size={16} />
          </button>
        </div>

        <div className="hg-modal-body">{children}</div>

        {renderedFooter ? <div className="hg-modal-footer">{renderedFooter}</div> : null}
      </div>
    </div>
  );
};
