import React, { useCallback, useEffect, useRef } from 'react';
import {
  getVisibleFocusableElements,
  isElementDisabledOrHidden,
} from '../lib/focusable';
import {
  isFocusLost,
  resolveModalFocusFallback,
  resolveModalTabWrapTarget,
} from '../lib/modalStack';
import {
  isTopTransientModalLayer,
  pushTransientModalLayer,
  removeTransientModalLayer,
} from '../lib/pluginWorkbenches';

let activeTransientModalStack: string[] = [];
let nextTransientLayerGen = 0;
const transientLayerGenerations = new Map<string, number>();
let lastAutoFallbackFocusEl: HTMLElement | null = null;

export function registerTransientModalLayer(layerId: string): () => void {
  const gen = ++nextTransientLayerGen;
  transientLayerGenerations.set(layerId, gen);
  activeTransientModalStack = pushTransientModalLayer(activeTransientModalStack, layerId);
  return () => {
    activeTransientModalStack = removeTransientModalLayer(activeTransientModalStack, layerId);
    if (transientLayerGenerations.get(layerId) === gen) {
      transientLayerGenerations.delete(layerId);
    }
  };
}

export function isTransientModalLayerTop(layerId: string): boolean {
  return isTopTransientModalLayer(activeTransientModalStack, layerId);
}

export function hasOpenTransientModalLayer(): boolean {
  return activeTransientModalStack.length > 0;
}

// A user can focus the next control before the closing modal's animation frame.
// Only retry restoration if removing the modal actually left focus nowhere
// (or on an automatic container fallback that has not been overridden by user navigation).
export function focusIfLost(target: HTMLElement | null) {
  if (!target?.isConnected || typeof target.focus !== 'function') return;
  const root = target.getRootNode() as Document | ShadowRoot;
  const doc = target.ownerDocument;
  const active = root.activeElement ?? doc.activeElement;
  if (
    isFocusLost(active, doc, root) ||
    (lastAutoFallbackFocusEl !== null &&
      active === lastAutoFallbackFocusEl &&
      target !== lastAutoFallbackFocusEl)
  ) {
    lastAutoFallbackFocusEl = null;
    target.focus({ preventScroll: true });
  }
}

export type ModalKeyboardLayerKind = 'modal' | 'popover' | 'alertdialog';

export interface UseModalKeyboardFocusOptions {
  layerId: string;
  isOpen: boolean;
  dialogRef: React.RefObject<HTMLElement | null>;
  triggerElementId?: string;
  triggerRef?: React.RefObject<HTMLElement | null>;
  disabled?: boolean;
  layerKind?: ModalKeyboardLayerKind;
  initialFocus?: 'auto' | 'first' | 'container';
  trapFocus?: boolean;
  restoreFocusOnClose?: boolean;
  onCancel: () => void;
}

export function useModalKeyboardFocus({
  layerId,
  isOpen,
  dialogRef,
  triggerElementId,
  triggerRef,
  disabled = false,
  layerKind = 'modal',
  initialFocus = 'auto',
  trapFocus = true,
  restoreFocusOnClose = true,
  onCancel,
}: UseModalKeyboardFocusOptions): {
  restoreTriggerFocus: () => void;
} {
  const onCancelRef = useRef(onCancel);
  onCancelRef.current = onCancel;
  const disabledRef = useRef(disabled);
  disabledRef.current = disabled;
  const trapFocusRef = useRef(trapFocus);
  trapFocusRef.current = trapFocus;
  const restoreFocusOnCloseRef = useRef(restoreFocusOnClose);
  restoreFocusOnCloseRef.current = restoreFocusOnClose;
  const previousActiveElementRef = useRef<HTMLElement | null>(null);
  const restoredDuringOpenRef = useRef(false);
  const rootNodeRef = useRef<
    (Document & { getElementById?: (id: string) => HTMLElement | null })
    | (ShadowRoot & { getElementById?: (id: string) => HTMLElement | null })
    | null
  >(null);

  const restoreTriggerFocus = useCallback(() => {
    restoredDuringOpenRef.current = true;
    if (typeof window === 'undefined' || typeof document === 'undefined') {
      return;
    }
    const rootNode = (dialogRef.current?.getRootNode?.() ?? rootNodeRef.current) as
      | (Document & { getElementById?: (id: string) => HTMLElement | null })
      | (ShadowRoot & { getElementById?: (id: string) => HTMLElement | null })
      | null;
    const targetById = triggerElementId
      ? (rootNode?.getElementById?.(triggerElementId) ?? document.getElementById(triggerElementId))
      : null;
    const targetEl = targetById ?? triggerRef?.current ?? previousActiveElementRef.current;
    if (!targetEl || !targetEl.isConnected || typeof targetEl.focus !== 'function') {
      return;
    }
    targetEl.focus({ preventScroll: true });
    window.requestAnimationFrame(() => focusIfLost(targetEl));
  }, [dialogRef, triggerElementId, triggerRef]);

  useEffect(() => {
    if (!isOpen || typeof window === 'undefined' || typeof document === 'undefined') {
      return;
    }

    restoredDuringOpenRef.current = false;
    const initialRoot = dialogRef.current?.getRootNode?.() as
      | (Document & { getElementById?: (id: string) => HTMLElement | null })
      | (ShadowRoot & { getElementById?: (id: string) => HTMLElement | null })
      | undefined;
    if (initialRoot) {
      rootNodeRef.current = initialRoot;
    }
    previousActiveElementRef.current =
      ((initialRoot && 'activeElement' in initialRoot ? initialRoot.activeElement : null) ??
        document.activeElement) as HTMLElement | null;
    const myGen = ++nextTransientLayerGen;
    transientLayerGenerations.set(layerId, myGen);
    activeTransientModalStack = pushTransientModalLayer(activeTransientModalStack, layerId);

    let disposed = false;
    let recoveryTimer: number | null = null;
    let lastFocusedEl: HTMLElement | null = null;
    let lastFocusedIndex = -1;

    const hasContainerGeometry = (el: HTMLElement) =>
      typeof el.getClientRects === 'function' && el.getClientRects().length > 0;

    const getRootAndActive = (container: HTMLElement) => {
      const currentRoot = (container.getRootNode?.() ?? rootNodeRef.current) as
        | (Document & { getElementById?: (id: string) => HTMLElement | null })
        | (ShadowRoot & { getElementById?: (id: string) => HTMLElement | null })
        | null;
      if (currentRoot) {
        rootNodeRef.current = currentRoot;
      }
      const doc = container.ownerDocument ?? document;
      const activeEl =
        ((currentRoot && 'activeElement' in currentRoot ? currentRoot.activeElement : null) ??
          doc.activeElement) as HTMLElement | null;
      return { currentRoot, doc, activeEl };
    };

    const recordFocus = (target: EventTarget | null) => {
      const container = dialogRef.current;
      if (!container || !(target instanceof HTMLElement) || !container.contains(target)) {
        return;
      }
      if (target !== lastAutoFallbackFocusEl) {
        lastAutoFallbackFocusEl = null;
      }
      lastFocusedEl = target;
      if (target === container) {
        return;
      }
      const controls = getVisibleFocusableElements(container);
      const idx = controls.indexOf(target);
      if (idx >= 0) {
        lastFocusedIndex = idx;
      }
    };

    const recoverFocusIfLost = () => {
      recoveryTimer = null;
      if (disposed) {
        return;
      }
      const container = dialogRef.current;
      if (
        !container ||
        !container.isConnected ||
        container.getAttribute('aria-hidden') === 'true' ||
        !isTopTransientModalLayer(activeTransientModalStack, layerId)
      ) {
        return;
      }
      const { currentRoot, doc, activeEl } = getRootAndActive(container);
      const lost = isFocusLost(activeEl, doc, currentRoot);
      const activeInsideUnavailable =
        Boolean(activeEl) &&
        activeEl !== container &&
        container.contains(activeEl) &&
        isElementDisabledOrHidden(activeEl as HTMLElement, hasContainerGeometry(container));
      if (!lost && !activeInsideUnavailable) {
        return;
      }
      const fallback = resolveModalFocusFallback(container, lastFocusedIndex);
      if (fallback && typeof fallback.focus === 'function') {
        lastAutoFallbackFocusEl = fallback;
        fallback.focus();
        lastFocusedEl = fallback;
        if (fallback !== container) {
          const controls = getVisibleFocusableElements(container);
          const idx = controls.indexOf(fallback);
          if (idx >= 0) {
            lastFocusedIndex = idx;
          }
        }
      }
    };

    const scheduleFocusRecovery = () => {
      if (disposed || recoveryTimer !== null) {
        return;
      }
      recoveryTimer = window.requestAnimationFrame(recoverFocusIfLost);
    };

    const handleFocusIn = (event: FocusEvent) => {
      recordFocus(event.target);
    };

    const handleFocusOut = (event: FocusEvent) => {
      const container = dialogRef.current;
      if (!container || event.relatedTarget !== null) {
        return;
      }
      const target = event.target;
      if (!(target instanceof HTMLElement) || target === container) {
        return;
      }
      if (isElementDisabledOrHidden(target, hasContainerGeometry(container))) {
        scheduleFocusRecovery();
      }
    };

    const observedContainer = dialogRef.current;
    let observer: MutationObserver | null = null;
    if (observedContainer) {
      observedContainer.addEventListener('focusin', handleFocusIn);
      observedContainer.addEventListener('focusout', handleFocusOut);
      if (typeof MutationObserver !== 'undefined') {
        observer = new MutationObserver(() => {
          const container = dialogRef.current;
          if (disposed || !container || !container.isConnected || !lastFocusedEl) {
            return;
          }
          const { currentRoot, doc, activeEl } = getRootAndActive(container);
          if (
            isFocusLost(activeEl, doc, currentRoot) ||
            !lastFocusedEl.isConnected ||
            (lastFocusedEl !== container &&
              isElementDisabledOrHidden(lastFocusedEl, hasContainerGeometry(container)))
          ) {
            scheduleFocusRecovery();
          }
        });
        observer.observe(observedContainer, {
          childList: true,
          subtree: true,
          attributes: true,
          attributeFilter: ['disabled', 'hidden', 'inert', 'aria-hidden', 'tabindex'],
        });
      }
    }

    const focusLayer = () => {
      const container = dialogRef.current;
      if (!container || !container.isConnected) {
        return;
      }
      const { activeEl } = getRootAndActive(container);
      if (activeEl && container.contains(activeEl)) {
        recordFocus(activeEl);
        return;
      }
      if (initialFocus === 'container') {
        container.focus({ preventScroll: true });
        recordFocus(container);
        return;
      }
      const focusables = getVisibleFocusableElements(container);
      const preferred =
        initialFocus === 'auto'
          ? focusables.find((el) => el.dataset.autofocus === 'true')
          : undefined;
      const target = preferred ?? focusables[0] ?? container;
      target.focus({ preventScroll: true });
      recordFocus(target);
    };

    // Move focus into popover/alertdialog layers immediately and verify on the next animation frame
    if (layerKind !== 'modal') {
      focusLayer();
    }
    const focusTimer = window.requestAnimationFrame(focusLayer);

    const handleKeyDown = (event: KeyboardEvent) => {
      if (!isTopTransientModalLayer(activeTransientModalStack, layerId)) {
        return;
      }

      if (event.key === 'Escape') {
        lastAutoFallbackFocusEl = null;
        event.preventDefault();
        event.stopPropagation();
        if (!disabledRef.current) {
          onCancelRef.current();
          if (restoreFocusOnCloseRef.current) {
            restoreTriggerFocus();
          }
        }
        return;
      }

      if (event.key === 'Tab' && trapFocusRef.current && dialogRef.current) {
        lastAutoFallbackFocusEl = null;
        const { activeEl } = getRootAndActive(dialogRef.current);
        const wrapTarget = resolveModalTabWrapTarget(dialogRef.current, activeEl, event.shiftKey);
        if (wrapTarget) {
          event.preventDefault();
          wrapTarget.focus();
        }
      }
    };

    const capturedRoot = rootNodeRef.current;
    const capturedPrevActive = previousActiveElementRef.current;
    window.addEventListener('keydown', handleKeyDown, true);
    return () => {
      disposed = true;
      window.cancelAnimationFrame(focusTimer);
      if (recoveryTimer !== null) {
        window.cancelAnimationFrame(recoveryTimer);
        recoveryTimer = null;
      }
      observer?.disconnect();
      if (observedContainer) {
        observedContainer.removeEventListener('focusin', handleFocusIn);
        observedContainer.removeEventListener('focusout', handleFocusOut);
        if (lastAutoFallbackFocusEl && observedContainer.contains(lastAutoFallbackFocusEl)) {
          lastAutoFallbackFocusEl = null;
        }
      }
      window.removeEventListener('keydown', handleKeyDown, true);
      activeTransientModalStack = removeTransientModalLayer(activeTransientModalStack, layerId);
      if (transientLayerGenerations.get(layerId) === myGen) {
        transientLayerGenerations.delete(layerId);
      }
      if (restoreFocusOnCloseRef.current && !restoredDuringOpenRef.current) {
        window.requestAnimationFrame(() => {
          const currentTopId = activeTransientModalStack[activeTransientModalStack.length - 1];
          const currentTopGen = currentTopId
            ? (transientLayerGenerations.get(currentTopId) ?? Infinity)
            : 0;
          if (currentTopGen >= myGen) {
            return;
          }
          const targetById = triggerElementId
            ? (capturedRoot?.getElementById?.(triggerElementId) ??
              document.getElementById(triggerElementId))
            : null;
          focusIfLost(targetById ?? triggerRef?.current ?? capturedPrevActive);
        });
      }
    };
  }, [dialogRef, initialFocus, isOpen, layerId, layerKind, restoreTriggerFocus, triggerElementId, triggerRef]);

  return { restoreTriggerFocus };
}
