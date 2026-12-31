import React, { useCallback, useEffect, useRef } from 'react';
import { getVisibleFocusableElements } from '../lib/focusable';
import { nextModalTabStop } from '../lib/modalStack';
import {
  isTopTransientModalLayer,
  pushTransientModalLayer,
  removeTransientModalLayer,
} from '../lib/pluginWorkbenches';

let activeTransientModalStack: string[] = [];
let nextTransientLayerGen = 0;
const transientLayerGenerations = new Map<string, number>();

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

// A user can focus the next control before the closing modal's animation frame.
// Only retry restoration if removing the modal actually left focus nowhere.
export function focusIfLost(target: HTMLElement | null) {
  if (!target?.isConnected || typeof target.focus !== 'function') return;
  const root = target.getRootNode() as Document | ShadowRoot;
  const doc = target.ownerDocument;
  const active = root.activeElement ?? doc.activeElement;
  if (!active || active === doc.body || active === doc.documentElement ||
      (root instanceof ShadowRoot && active === root.host)) {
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

    const focusLayer = () => {
      const container = dialogRef.current;
      if (!container || !container.isConnected) {
        return;
      }
      const currentRoot = container.getRootNode?.() as
        | (Document & { getElementById?: (id: string) => HTMLElement | null })
        | (ShadowRoot & { getElementById?: (id: string) => HTMLElement | null })
        | undefined;
      if (currentRoot) {
        rootNodeRef.current = currentRoot;
      }
      const activeEl =
        ((currentRoot && 'activeElement' in currentRoot ? currentRoot.activeElement : null) ??
          document.activeElement) as Node | null;
      if (activeEl && container.contains(activeEl)) {
        return;
      }
      if (initialFocus === 'container') {
        container.focus({ preventScroll: true });
        return;
      }
      const focusables = getVisibleFocusableElements(container);
      const preferred =
        initialFocus === 'auto'
          ? focusables.find((el) => el.dataset.autofocus === 'true')
          : undefined;
      (preferred ?? focusables[0] ?? container).focus({ preventScroll: true });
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
        const currentRoot = dialogRef.current.getRootNode?.() as
          | (Document | ShadowRoot)
          | undefined;
        const activeEl =
          ((currentRoot && 'activeElement' in currentRoot ? currentRoot.activeElement : null) ??
            document.activeElement) as HTMLElement | null;
        const next = nextModalTabStop(dialogRef.current, activeEl, event.shiftKey);
        event.preventDefault();
        if (next) {
          next.focus({ preventScroll: true });
        } else {
          dialogRef.current.focus({ preventScroll: true });
        }
      }
    };

    const capturedRoot = rootNodeRef.current;
    const capturedPrevActive = previousActiveElementRef.current;
    window.addEventListener('keydown', handleKeyDown, true);
    return () => {
      window.cancelAnimationFrame(focusTimer);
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
