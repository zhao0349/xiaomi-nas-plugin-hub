import React, { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { acquireModalScrollLock, resolveScrollLockTarget } from '../lib/modalScrollLock';
import { prefersReducedMotion } from '../lib/pluginWorkbenches';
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

const SHEET_EXIT_FALLBACK_MS = 260;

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
  const closeTimerRef = useRef<number | null>(null);
  const closingRef = useRef(false);
  const lastPortalTargetRef = useRef<Element | DocumentFragment | null>(null);
  const onAfterCloseRef = useRef(onAfterClose);
  onAfterCloseRef.current = onAfterClose;

  const [rendered, setRendered] = useState(isOpen);
  const [closing, setClosing] = useState(false);

  if (isOpen && (!rendered || closing)) {
    setRendered(true);
    setClosing(false);
  }

  const clearCloseTimer = useCallback(() => {
    if (closeTimerRef.current !== null && typeof window !== 'undefined') {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
  }, []);

  const finishClosing = useCallback(() => {
    clearCloseTimer();
    if (!closingRef.current) {
      return;
    }
    closingRef.current = false;
    setClosing(false);
    setRendered(false);
    onAfterCloseRef.current?.();
  }, [clearCloseTimer]);

  useEffect(() => clearCloseTimer, [clearCloseTimer]);

  useLayoutEffect(() => {
    clearCloseTimer();
    if (isOpen) {
      closingRef.current = false;
      return;
    }
    if (!rendered) {
      closingRef.current = false;
      return;
    }
    if (prefersReducedMotion() || typeof window === 'undefined') {
      closingRef.current = false;
      setClosing(false);
      setRendered(false);
      onAfterCloseRef.current?.();
      return;
    }
    closingRef.current = true;
    setClosing(true);
    closeTimerRef.current = window.setTimeout(finishClosing, SHEET_EXIT_FALLBACK_MS);
  }, [isOpen, rendered, clearCloseTimer, finishClosing]);

  const { restoreTriggerFocus } = useModalKeyboardFocus({
    layerId: resolvedLayerId,
    isOpen,
    dialogRef: sheetRef,
    triggerRef,
    onCancel,
  });

  useEffect(() => {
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
    if (!isOpen || closingRef.current) {
      return;
    }
    onCancel();
    restoreTriggerFocus();
  };

  const handleConfirm = () => {
    if (!isOpen || closingRef.current || confirmDisabled) {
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
        onAnimationEnd={(e) => {
          if (closingRef.current && e.target === e.currentTarget) {
            finishClosing();
          }
        }}
        data-testid={testId ? `${testId}-sheet` : undefined}
      >
        <div className="hg-picker-sheet-topbar">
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
