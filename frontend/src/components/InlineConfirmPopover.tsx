import React, { useCallback, useEffect, useRef } from 'react';
import { usePopoverPresence } from './AnimatedPopover';
import {
  isTransientModalLayerTop,
  markEventAsPopoverDismiss,
  useModalKeyboardFocus,
} from './useModalKeyboardFocus';

export interface InlineConfirmPopoverRenderContext {
  dismiss: () => void;
  restoreTriggerFocus: () => void;
}

export interface InlineConfirmPopoverProps {
  isOpen: boolean;
  layerId: string;
  ariaLabel: string;
  className?: string;
  triggerRef?: React.RefObject<HTMLElement | null>;
  fallbackFocusRef?: React.RefObject<HTMLElement | null>;
  disabled?: boolean;
  onDismiss: () => void;
  children:
    | React.ReactNode
    | ((ctx: InlineConfirmPopoverRenderContext) => React.ReactNode);
}

/**
 * Determines whether a capture-phase pointerdown event occurred outside both the
 * popover dialog and its initiating trigger (ShadowRoot-safe via composedPath).
 */
export function shouldDismissInlinePopoverOnPointerDown(
  event: Pick<PointerEvent, 'target'> & { composedPath?: () => EventTarget[] },
  dialogEl: HTMLElement | null,
  triggerEl: HTMLElement | null | undefined,
  options: { disabled: boolean; isTopLayer: boolean },
): boolean {
  if (options.disabled || !options.isTopLayer || !dialogEl) {
    return false;
  }
  const path = typeof event.composedPath === 'function' ? event.composedPath() : [];
  const targetNode =
    typeof Node !== 'undefined' && event.target instanceof Node ? event.target : null;
  const insideDialog =
    path.includes(dialogEl) || (targetNode !== null && dialogEl.contains(targetNode));
  if (insideDialog) {
    return false;
  }
  const insideTrigger = Boolean(
    triggerEl &&
      (path.includes(triggerEl) || (targetNode !== null && triggerEl.contains(targetNode))),
  );
  return !insideTrigger;
}

/**
 * Lightweight anchored confirmation popover wired to `useModalKeyboardFocus`.
 * Registers on the shared transient modal stack so `ModalStackHost` yields Tab
 * and Escape handling while the popover is topmost, traps Tab/Shift+Tab at
 * boundaries, dismisses on outside pointerdown (ShadowRoot-safe), and restores
 * focus to the trigger or fallback target when closed.
 */
export const InlineConfirmPopover: React.FC<InlineConfirmPopoverProps> = ({
  isOpen,
  layerId,
  ariaLabel,
  className,
  triggerRef,
  fallbackFocusRef,
  disabled = false,
  onDismiss,
  children,
}) => {
  const dialogRef = useRef<HTMLDivElement | null>(null);
  const { rendered, closing, handleAnimationEnd } = usePopoverPresence(isOpen, dialogRef);
  const disabledRef = useRef(disabled);
  disabledRef.current = disabled;
  const onDismissRef = useRef(onDismiss);
  onDismissRef.current = onDismiss;

  const { restoreTriggerFocus } = useModalKeyboardFocus({
    layerId,
    layerKind: 'popover',
    isOpen,
    dialogRef,
    triggerRef,
    fallbackFocusRef,
    disabled,
    onCancel: onDismiss,
  });

  useEffect(() => {
    if (!isOpen || typeof document === 'undefined') {
      return;
    }
    const ownerDoc =
      dialogRef.current?.ownerDocument ?? triggerRef?.current?.ownerDocument ?? document;
    const handlePointerDown = (event: PointerEvent) => {
      if (
        shouldDismissInlinePopoverOnPointerDown(event, dialogRef.current, triggerRef?.current, {
          disabled: disabledRef.current,
          isTopLayer: isTransientModalLayerTop(layerId),
        })
      ) {
        markEventAsPopoverDismiss(event);
        onDismissRef.current();
      }
    };
    ownerDoc.addEventListener('pointerdown', handlePointerDown, true);
    return () => {
      ownerDoc.removeEventListener('pointerdown', handlePointerDown, true);
    };
  }, [isOpen, layerId, triggerRef]);

  const dismiss = useCallback(() => {
    if (disabledRef.current) {
      return;
    }
    onDismissRef.current();
    restoreTriggerFocus();
  }, [restoreTriggerFocus]);

  if (!rendered) {
    return null;
  }

  const content =
    typeof children === 'function' ? children({ dismiss, restoreTriggerFocus }) : children;

  const baseClass = className ? `hg-install-confirm ${className}` : 'hg-install-confirm';

  return (
    <div
      ref={dialogRef}
      className={closing ? `${baseClass} is-closing` : baseClass}
      role={closing ? 'presentation' : 'dialog'}
      aria-label={closing ? undefined : ariaLabel}
      aria-hidden={closing ? 'true' : undefined}
      inert={closing || undefined}
      tabIndex={closing ? undefined : -1}
      onAnimationEnd={handleAnimationEnd}
    >
      {content}
    </div>
  );
};
