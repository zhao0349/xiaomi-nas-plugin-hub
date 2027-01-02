import React, { useCallback, useEffect, useId, useLayoutEffect, useRef } from 'react';
import { createPortal } from 'react-dom';
import { useOverlaySheetPresence } from '../lib/bottomSheetDrag';
import { acquireModalScrollLock, resolveScrollLockTarget } from '../lib/modalScrollLock';
import { useModalKeyboardFocus } from './useModalKeyboardFocus';

export interface PortalOriginLike {
  closest?: (selector: string) => Element | null;
  getRootNode?: () => Node;
  ownerDocument?: { body?: HTMLElement | null } | null;
}

/**
 * Resolves the portal target for mobile bottom sheets so `position: fixed; inset: 0;`
 * escapes card/modal `backdrop-filter` containing blocks while staying inside Shadow DOM
 * roots when plugins run inline under `#managedPluginView.shadowRoot`.
 */
export function resolvePickerPortalTarget(
  origin: PortalOriginLike | null,
): Element | DocumentFragment | null {
  const appShell = origin?.closest?.('.hg-app-shell');
  if (appShell) {
    return appShell;
  }
  const rootNode = origin?.getRootNode?.();
  if (typeof ShadowRoot !== 'undefined' && rootNode instanceof ShadowRoot) {
    return rootNode;
  }
  return origin?.ownerDocument?.body ?? (typeof document !== 'undefined' ? document.body : null);
}

export interface MobilePickerSheetProps {
  isOpen: boolean;
  title: string;
  id?: string;
  confirmDisabled?: boolean;
  cancelLabel?: string;
  confirmLabel?: string;
  portalOriginRef: React.RefObject<PortalOriginLike | null>;
  triggerRef?: React.RefObject<HTMLElement | null>;
  mobileLayer?: (sheet: React.ReactNode) => React.ReactNode;
  layerId?: string;
  testId?: string;
  onCancel: () => void;
  onConfirm: () => void;
  onAfterClose?: () => void;
  children: React.ReactNode;
}

const useIsomorphicLayoutEffect = typeof document !== 'undefined' ? useLayoutEffect : useEffect;

/**
 * Unified HyperGlass mobile bottom-sheet shell featuring Gaussian blur backdrop,
 * single 52px plain-text topbar ("取消 / title / 确定"), enter/exit animations,
 * scroll locking, and focus management.
 */
export function MobilePickerSheet({
  isOpen,
  title,
  id,
  confirmDisabled = false,
  cancelLabel = '取消',
  confirmLabel = '确定',
  portalOriginRef,
  triggerRef,
  mobileLayer,
  layerId,
  testId,
  onCancel,
  onConfirm,
  onAfterClose,
  children,
}: MobilePickerSheetProps): React.ReactElement | null {
  const generatedId = useId();
  const resolvedLayerId = layerId ?? `picker-sheet-${generatedId}`;

  const sheetBackdropRef = useRef<HTMLDivElement | null>(null);
  const sheetRef = useRef<HTMLDivElement | null>(null);
  const lastPortalTargetRef = useRef<Element | DocumentFragment | null>(null);

  const { restoreTriggerFocus } = useModalKeyboardFocus({
    layerId: resolvedLayerId,
    isOpen,
    dialogRef: sheetRef,
    triggerRef,
    onCancel,
  });

  const handleDragDismissCommit = useCallback(() => {
    onCancel();
    restoreTriggerFocus();
  }, [onCancel, restoreTriggerFocus]);

  const {
    rendered,
    closing,
    isClosingOrDismissing,
    dragHandlers,
    onSurfaceAnimationEnd,
  } = useOverlaySheetPresence({
    isOpen,
    isSheetMode: true,
    dragEnabled: true,
    sheetRef,
    backdropRef: sheetBackdropRef,
    baseAlpha: 0.48,
    onDismissCommit: handleDragDismissCommit,
    onAfterClose,
  });

  useIsomorphicLayoutEffect(() => {
    if (!rendered || typeof document === 'undefined') {
      return undefined;
    }
    const target = resolveScrollLockTarget(
      sheetBackdropRef.current ?? (portalOriginRef.current as Element | null),
    );
    return acquireModalScrollLock(target);
  }, [rendered, portalOriginRef]);

  if (!rendered) {
    return null;
  }

  const handleCancel = () => {
    if (!isOpen || isClosingOrDismissing()) {
      return;
    }
    onCancel();
    restoreTriggerFocus();
  };

  const handleConfirm = () => {
    if (!isOpen || isClosingOrDismissing() || confirmDisabled) {
      return;
    }
    onConfirm();
    restoreTriggerFocus();
  };

  const resolvedTarget = resolvePickerPortalTarget(portalOriginRef.current);
  if (resolvedTarget) {
    lastPortalTargetRef.current = resolvedTarget;
  }
  const portalTarget = resolvedTarget ?? lastPortalTargetRef.current;

  const sheetElement = (
    <div
      ref={sheetBackdropRef}
      className={`hg-picker-sheet-backdrop${mobileLayer ? ' hg-custom-picker-layer' : ''}${
        closing ? ' is-closing' : ''
      }`}
      role="presentation"
      onClick={(e) => {
        e.stopPropagation();
        if (e.target === e.currentTarget) {
          handleCancel();
        }
      }}
      data-testid={testId ? `${testId}-sheet-backdrop` : undefined}
    >
      <div
        ref={sheetRef}
        id={id}
        className={`hg-picker-sheet${closing ? ' is-closing' : ''}`}
        role="dialog"
        aria-modal="true"
        aria-label={title}
        tabIndex={-1}
        onAnimationEnd={onSurfaceAnimationEnd}
        data-testid={testId ? `${testId}-sheet` : undefined}
      >
        <div
          className="hg-picker-sheet-grabber-zone"
          aria-hidden="true"
          {...dragHandlers}
        >
          <span className="hg-picker-sheet-grabber" />
        </div>
        <div
          className="hg-picker-sheet-topbar"
          {...dragHandlers}
        >
          <button
            type="button"
            className="hg-picker-sheet-action is-cancel"
            onClick={handleCancel}
            data-testid={testId ? `${testId}-sheet-cancel` : undefined}
          >
            {cancelLabel}
          </button>
          <span className="hg-picker-sheet-title">{title}</span>
          <button
            type="button"
            className="hg-picker-sheet-action is-confirm"
            disabled={confirmDisabled}
            onClick={handleConfirm}
            data-testid={testId ? `${testId}-sheet-confirm` : undefined}
          >
            {confirmLabel}
          </button>
        </div>
        {children}
      </div>
    </div>
  );

  if (mobileLayer) {
    return <>{mobileLayer(sheetElement)}</>;
  }
  return portalTarget ? createPortal(sheetElement, portalTarget) : sheetElement;
}
