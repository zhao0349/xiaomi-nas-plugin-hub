import React, { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useIsMobileSheet, useOverlaySheetPresence } from '../lib/bottomSheetDrag';
import { acquireModalScrollLock, resolveScrollLockTarget } from '../lib/modalScrollLock';
import { HyperGlassIcon } from './HyperGlassIcon';
import { resolvePickerPortalTarget } from './MobilePickerSheet';
import { useModalKeyboardFocus } from './useModalKeyboardFocus';

const useIsomorphicLayoutEffect = typeof document !== 'undefined' ? useLayoutEffect : useEffect;

export interface HyperGlassModalProps {
  isOpen: boolean;
  modalId: string;
  title: React.ReactNode;
  titleAs?: 'h2' | 'h3';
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
  footerError?: React.ReactNode;
  footerErrorId?: string;
  footerErrorTestId?: string;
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
  titleAs = 'h2',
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
  footerError,
  footerErrorId,
  footerErrorTestId,
  footer,
}) => {
  const anchorRef = useRef<HTMLSpanElement | null>(null);
  const backdropRef = useRef<HTMLDivElement | null>(null);
  const dialogRef = useRef<HTMLDivElement | null>(null);
  const backdropPointerDownRef = useRef<boolean | null>(null);
  const reactTitleId = useId();
  const titleId = `${modalId}-title-${reactTitleId}`;
  const isBrowser = typeof document !== 'undefined';
  const isMobileSheet = useIsMobileSheet();
  const restoreTriggerFocusRef = useRef<() => void>(() => {});
  const handleDragDismissCommit = useCallback(() => {
    onClose();
    restoreTriggerFocusRef.current();
  }, [onClose]);

  const {
    rendered,
    closing,
    isClosingOrDismissing,
    dragHandlers,
    onSurfaceAnimationEnd,
  } = useOverlaySheetPresence({
    isOpen,
    isSheetMode: isMobileSheet,
    dragEnabled: isMobileSheet && !closeDisabled && !coveredByNestedModal,
    sheetRef: dialogRef,
    backdropRef,
    baseAlpha: nested ? 0.56 : 0.46,
    blurActiveOnClose: true,
    onDismissCommit: handleDragDismissCommit,
  });
  const [portalState, setPortalState] = useState<{
    resolved: boolean;
    inline: boolean;
    target: Element | DocumentFragment | null;
  }>({ resolved: !isBrowser, inline: !isBrowser, target: null });

  useLayoutEffect(() => {
    if (!rendered) {
      setPortalState({ resolved: false, inline: false, target: null });
      return;
    }
    if (!isOpen) {
      return;
    }
    const anchorEl = anchorRef.current;
    // NvrDialogLayer wraps modals inside `.nvr-bulk-overlay` to constrain to small desktop host windows.
    if (anchorEl?.closest('.nvr-bulk-overlay')) {
      setPortalState({ resolved: true, inline: true, target: null });
      return;
    }
    const target = resolvePickerPortalTarget(anchorEl);
    setPortalState({ resolved: true, inline: target === null, target });
  }, [isOpen, rendered]);

  const activeModalOpen = isOpen && (!isBrowser || portalState.resolved);
  const visibleModalOpen = rendered && (!isBrowser || portalState.resolved);

  const { restoreTriggerFocus } = useModalKeyboardFocus({
    layerId: modalId,
    isOpen: activeModalOpen,
    dialogRef,
    triggerElementId,
    triggerRef,
    disabled: closeDisabled || coveredByNestedModal,
    coveredByNestedModal,
    onCancel: onClose,
  });
  restoreTriggerFocusRef.current = restoreTriggerFocus;

  useIsomorphicLayoutEffect(() => {
    if (!visibleModalOpen || typeof document === 'undefined') {
      return undefined;
    }
    const target = resolveScrollLockTarget(backdropRef.current ?? anchorRef.current);
    return acquireModalScrollLock(target);
  }, [visibleModalOpen]);

  if (!rendered) {
    return null;
  }

  const handleRequestClose = () => {
    if (!isOpen || isClosingOrDismissing() || closeDisabled || coveredByNestedModal) {
      return;
    }
    onClose();
    restoreTriggerFocus();
  };

  const renderedFooter =
    typeof footer === 'function'
      ? footer({ onRequestClose: handleRequestClose, restoreTriggerFocus })
      : footer;

  const anchorNode = isBrowser ? (
    <span ref={anchorRef} style={{ display: 'none' }} aria-hidden="true" />
  ) : null;

  if (isBrowser && !portalState.resolved) {
    return anchorNode;
  }

  const TitleTag = titleAs;

  const modalMarkup = (
    <div
      ref={backdropRef}
      className={`hg-modal-backdrop${nested ? ' hg-modal-nested' : ''}${closing ? ' is-closing' : ''}`}
      role="presentation"
      aria-hidden={closing ? 'true' : undefined}
      inert={closing || undefined}
      onPointerDown={(event) => {
        if (closing) {
          return;
        }
        backdropPointerDownRef.current = event.target === event.currentTarget;
      }}
      onClick={(event) => {
        if (closing) {
          return;
        }
        const allowClose =
          event.target === event.currentTarget && backdropPointerDownRef.current !== false;
        backdropPointerDownRef.current = null;
        if (allowClose) {
          handleRequestClose();
        }
      }}
      data-testid={backdropTestId}
    >
      <div
        ref={dialogRef}
        className={`hg-modal-dialog${size === 'wide' ? ' hg-modal-wide' : ''}${closing ? ' is-closing' : ''}`}
        role="dialog"
        aria-modal={closing || coveredByNestedModal ? undefined : 'true'}
        aria-hidden={closing || coveredByNestedModal ? 'true' : undefined}
        aria-labelledby={ariaLabel ? undefined : titleId}
        aria-label={ariaLabel}
        tabIndex={-1}
        onAnimationEnd={onSurfaceAnimationEnd}
        data-testid={dialogTestId}
      >
        <div className="hg-modal-header" {...(isMobileSheet ? dragHandlers : {})}>
          <div className="hg-modal-header-copy">
            <TitleTag id={titleId} className="hg-modal-title" data-testid={titleTestId}>
              {title}
            </TitleTag>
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

        {footerError || renderedFooter ? (
          <div className={`hg-modal-footer${footerError ? ' has-footer-error' : ''}`}>
            {footerError ? (
              <div
                id={footerErrorId}
                className="hg-modal-danger-box hg-modal-footer-error"
                role="alert"
                data-testid={footerErrorTestId}
              >
                <div className="hg-modal-footer-error-text">{footerError}</div>
              </div>
            ) : null}
            {footerError ? (
              renderedFooter ? <div className="hg-modal-footer-actions">{renderedFooter}</div> : null
            ) : (
              renderedFooter
            )}
          </div>
        ) : null}
      </div>
    </div>
  );

  if (!isBrowser || portalState.inline || !portalState.target) {
    return (
      <>
        {anchorNode}
        {modalMarkup}
      </>
    );
  }

  return (
    <>
      {anchorNode}
      {createPortal(modalMarkup, portalState.target)}
    </>
  );
};
