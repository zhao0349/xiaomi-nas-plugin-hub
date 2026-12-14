import React, { useCallback, useEffect, useRef } from 'react';
import { cycleFocusIndex } from '../lib/modalStack';
import {
  isTopTransientModalLayer,
  pushTransientModalLayer,
  removeTransientModalLayer,
} from '../lib/pluginWorkbenches';

const FOCUSABLE_SELECTOR =
  'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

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

export interface UseModalKeyboardFocusOptions {
  layerId: string;
  isOpen: boolean;
  dialogRef: React.RefObject<HTMLElement | null>;
  triggerElementId?: string;
  triggerRef?: React.RefObject<HTMLElement | null>;
  disabled?: boolean;
  onCancel: () => void;
}

export function useModalKeyboardFocus({
  layerId,
  isOpen,
  dialogRef,
  triggerElementId,
  triggerRef,
  disabled = false,
  onCancel,
}: UseModalKeyboardFocusOptions): {
  restoreTriggerFocus: () => void;
} {
  const onCancelRef = useRef(onCancel);
  onCancelRef.current = onCancel;
  const disabledRef = useRef(disabled);
  disabledRef.current = disabled;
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
    window.requestAnimationFrame(() => {
      if (targetEl.isConnected) {
        targetEl.focus({ preventScroll: true });
      }
    });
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

    // Move focus into the newly opened modal/sheet on initial open
    const focusTimer = window.requestAnimationFrame(() => {
      const container = dialogRef.current;
      if (!container) {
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
      const preferred = container.querySelector<HTMLElement>('[data-autofocus="true"]');
      if (preferred) {
        preferred.focus({ preventScroll: true });
        return;
      }
      const focusables = Array.from(container.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR));
      if (focusables.length > 0) {
        focusables[0].focus({ preventScroll: true });
      } else {
        container.focus({ preventScroll: true });
      }
    });

    const handleKeyDown = (event: KeyboardEvent) => {
      if (!isTopTransientModalLayer(activeTransientModalStack, layerId)) {
        return;
      }

      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        if (!disabledRef.current) {
          onCancelRef.current();
          restoreTriggerFocus();
        }
        return;
      }

      if (event.key === 'Tab' && dialogRef.current) {
        const focusables = Array.from(
          dialogRef.current.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR),
        );
        if (focusables.length === 0) {
          event.preventDefault();
          return;
        }
        const currentRoot = dialogRef.current.getRootNode?.() as
          | (Document | ShadowRoot)
          | undefined;
        const activeEl =
          ((currentRoot && 'activeElement' in currentRoot ? currentRoot.activeElement : null) ??
            document.activeElement) as HTMLElement | null;
        const currentIndex = activeEl ? focusables.indexOf(activeEl) : -1;
        const nextIndex = cycleFocusIndex(currentIndex, focusables.length, event.shiftKey);
        if (nextIndex >= 0) {
          event.preventDefault();
          focusables[nextIndex].focus();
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
      if (!restoredDuringOpenRef.current) {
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
          const fallbackTarget = targetById ?? triggerRef?.current ?? capturedPrevActive;
          if (!fallbackTarget || !fallbackTarget.isConnected || typeof fallbackTarget.focus !== 'function') {
            return;
          }
          const targetRoot = (fallbackTarget.getRootNode?.() ?? capturedRoot) as
            | (Document | ShadowRoot)
            | null;
          const activeEl =
            ((targetRoot && 'activeElement' in targetRoot ? targetRoot.activeElement : null) ??
              document.activeElement) as Element | null;
          const focusLost =
            !activeEl ||
            activeEl === document.body ||
            activeEl === document.documentElement ||
            (targetRoot instanceof ShadowRoot && activeEl === targetRoot.host);
          if (focusLost) {
            fallbackTarget.focus({ preventScroll: true });
          }
        });
      }
    };
  }, [dialogRef, isOpen, layerId, restoreTriggerFocus, triggerElementId, triggerRef]);

  return { restoreTriggerFocus };
}
