import React, { useCallback, useEffect, useRef } from 'react';
import { isElementDisabledOrHidden } from '../lib/focusable';
import {
  isFocusLost,
  resolveModalFocusFallback,
  tabbableControls,
  trapModalTabKey,
} from '../lib/modalStack';
import {
  isTopTransientModalLayer,
  pushTransientModalLayer,
  removeTransientModalLayer,
} from '../lib/pluginWorkbenches';

let activeTransientModalStack: string[] = [];
let nextTransientLayerGen = 0;
const transientLayerGenerations = new Map<string, number>();
let lastRecoveredFocusTarget: HTMLElement | null = null;
const popoverDismissEvents = new WeakSet<Event>();

/**
 * Marks a capture-phase native pointerdown event that dismissed a topmost
 * transient popover so an underlying ModalStackHost backdrop skips onPopTop()
 * for the same nativeEvent without blocking clicks on normal controls.
 */
export function markEventAsPopoverDismiss(event: Event): void {
  popoverDismissEvents.add(event);
}

/**
 * Returns true if the given native event was already used to dismiss a topmost
 * transient popover during capture phase.
 */
export function isEventPopoverDismiss(event: Event | null | undefined): boolean {
  return Boolean(event && popoverDismissEvents.has(event));
}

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

export function getActiveElementInRoot(node: Node | null | undefined): HTMLElement | null {
  if (!node) {
    return typeof document !== 'undefined' ? (document.activeElement as HTMLElement | null) : null;
  }
  const root = node.getRootNode?.() as Document | ShadowRoot | undefined;
  const doc = node.ownerDocument ?? (typeof document !== 'undefined' ? document : null);
  return ((root && 'activeElement' in root ? root.activeElement : null) ??
    doc?.activeElement ??
    null) as HTMLElement | null;
}

export function hasOpenTransientModalLayer(): boolean {
  return activeTransientModalStack.length > 0;
}

export function resolveUsableFocusTarget(
  ...candidates: Array<HTMLElement | null | undefined>
): HTMLElement | null {
  for (const candidate of candidates) {
    if (
      candidate &&
      candidate.isConnected &&
      typeof candidate.focus === 'function' &&
      !isElementDisabledOrHidden(candidate)
    ) {
      return candidate;
    }
  }
  return null;
}

// A user can focus the next control before the closing modal's animation frame.
// Only retry restoration if removing the modal actually left focus nowhere,
// or if focus is only held by shared modal fallback recovery.
export function focusIfLost(target: HTMLElement | null) {
  if (!target?.isConnected || typeof target.focus !== 'function' || isElementDisabledOrHidden(target)) {
    return;
  }
  const root = target.getRootNode() as Document | ShadowRoot;
  const doc = target.ownerDocument;
  const active = (root && 'activeElement' in root ? root.activeElement : null) ?? doc.activeElement;
  if (
    isFocusLost(root, doc) ||
    (lastRecoveredFocusTarget !== null &&
      active === lastRecoveredFocusTarget &&
      target !== lastRecoveredFocusTarget)
  ) {
    lastRecoveredFocusTarget = null;
    target.focus({ preventScroll: true });
  }
}

export type ModalKeyboardLayerKind = 'modal' | 'popover' | 'alertdialog';

/**
 * Performs an explicit focus handoff after an asynchronous state transition
 * only when the user has not deliberately moved focus to another usable control
 * while waiting (i.e. focus is still on the initiating control, lost, held by
 * shared modal fallback recovery, or stranded on a disabled/hidden element).
 */
export function focusIfUninterrupted(
  target: HTMLElement | null,
  origin: HTMLElement | null = null,
): boolean {
  if (!target?.isConnected || typeof target.focus !== 'function') return false;
  const root = target.getRootNode() as Document | ShadowRoot;
  const doc = target.ownerDocument;
  const active = ((root && 'activeElement' in root ? root.activeElement : null) ??
    doc.activeElement) as HTMLElement | null;
  if (active === target) {
    lastRecoveredFocusTarget = null;
    return true;
  }
  const stranded = Boolean(
    active &&
      typeof active.matches === 'function' &&
      (active.matches(':disabled') ||
        (typeof active.getClientRects === 'function' && active.getClientRects().length === 0)),
  );
  const canHandoff =
    isFocusLost(root, doc) ||
    (lastRecoveredFocusTarget !== null && active === lastRecoveredFocusTarget) ||
    (origin !== null && active === origin) ||
    stranded;
  if (!canHandoff) {
    return false;
  }
  lastRecoveredFocusTarget = null;
  target.focus({ preventScroll: true });
  return true;
}

type FocusLookupRoot = (Document | ShadowRoot) & {
  getElementById?: (id: string) => HTMLElement | null;
};

/**
 * Returns adjacent item IDs (next sibling first, then previous sibling) around a removed row
 * so keyboard focus can stay in the list after the deleted row's trigger unmounts.
 */
export function resolveNeighborItemIds<T extends { id: string }>(
  items: readonly T[],
  removedId: string,
): string[] {
  const idx = items.findIndex((item) => item.id === removedId);
  if (idx < 0) return [];
  const ids: string[] = [];
  if (idx + 1 < items.length) {
    ids.push(items[idx + 1].id);
  }
  if (idx - 1 >= 0) {
    ids.push(items[idx - 1].id);
  }
  return ids;
}

/**
 * Resolves the first connected, enabled, visible control from `candidateIds` (ShadowRoot-safe)
 * and hands off focus via `focusIfUninterrupted`, avoiding stealing focus if the user already moved it.
 */
export function handoffFocusAfterRemoval(
  root: FocusLookupRoot | null,
  candidateIds: readonly string[],
  origin: HTMLElement | null = null,
): boolean {
  const doc = typeof document !== 'undefined' ? document : null;
  for (const id of candidateIds) {
    if (!id) continue;
    const el = root?.getElementById?.(id) ?? doc?.getElementById?.(id) ?? null;
    if (!el || !el.isConnected) continue;
    if (isElementDisabledOrHidden(el, false)) {
      continue;
    }
    return focusIfUninterrupted(el, origin);
  }
  return false;
}

/**
 * Schedules a post-removal focus handoff on the next animation frame after the deleted row
 * and confirmation modal unmount.
 */
export function scheduleFocusAfterRemoval(
  node: Node | null | undefined,
  candidateIds: readonly string[],
  origin: HTMLElement | null = null,
): void {
  if (typeof window === 'undefined' || candidateIds.length === 0) {
    return;
  }
  const root = (node?.getRootNode?.() ??
    (typeof document !== 'undefined' ? document : null)) as FocusLookupRoot | null;
  window.requestAnimationFrame(() => {
    handoffFocusAfterRemoval(root, candidateIds, origin);
  });
}

export interface UseModalKeyboardFocusOptions {
  layerId: string;
  isOpen: boolean;
  dialogRef: React.RefObject<HTMLElement | null>;
  triggerElementId?: string;
  triggerRef?: React.RefObject<HTMLElement | null>;
  fallbackFocusRef?: React.RefObject<HTMLElement | null>;
  disabled?: boolean;
  layerKind?: ModalKeyboardLayerKind;
  initialFocus?: 'auto' | 'first' | 'container';
  trapFocus?: boolean;
  restoreFocusOnClose?: boolean;
  coveredByNestedModal?: boolean;
  onCancel: () => void;
}

export function useModalKeyboardFocus({
  layerId,
  isOpen,
  dialogRef,
  triggerElementId,
  triggerRef,
  fallbackFocusRef,
  disabled = false,
  layerKind = 'modal',
  initialFocus = 'auto',
  trapFocus = true,
  restoreFocusOnClose = true,
  coveredByNestedModal = false,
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
  const coveredByNestedModalRef = useRef(coveredByNestedModal);
  coveredByNestedModalRef.current = coveredByNestedModal;
  const previousActiveElementRef = useRef<HTMLElement | null>(null);
  const lastFocusedElementRef = useRef<HTMLElement | null>(null);
  const lastFocusedIndexRef = useRef(-1);
  const restoredDuringOpenRef = useRef(false);
  const layerGenRef = useRef(0);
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
    const targetEl = resolveUsableFocusTarget(
      targetById,
      triggerRef?.current,
      previousActiveElementRef.current,
      fallbackFocusRef?.current,
    );
    if (!targetEl) {
      return;
    }
    const restoreGen = layerGenRef.current;
    targetEl.focus({ preventScroll: true });
    window.requestAnimationFrame(() => {
      const currentTopId = activeTransientModalStack[activeTransientModalStack.length - 1];
      const currentTopGen = currentTopId
        ? (transientLayerGenerations.get(currentTopId) ?? Infinity)
        : 0;
      if (restoreGen > 0 && currentTopGen >= restoreGen) {
        return;
      }
      focusIfLost(resolveUsableFocusTarget(targetEl, fallbackFocusRef?.current));
    });
  }, [dialogRef, fallbackFocusRef, triggerElementId, triggerRef]);

  useEffect(() => {
    if (!isOpen || typeof window === 'undefined' || typeof document === 'undefined') {
      return;
    }

    restoredDuringOpenRef.current = false;
    lastFocusedElementRef.current = null;
    lastFocusedIndexRef.current = -1;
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
    layerGenRef.current = myGen;
    transientLayerGenerations.set(layerId, myGen);
    activeTransientModalStack = pushTransientModalLayer(activeTransientModalStack, layerId);

    const hasContainerGeometry = (el: HTMLElement) =>
      typeof el.getClientRects === 'function' && el.getClientRects().length > 0;

    const recordFocusedDescendant = (container: HTMLElement, target: EventTarget | null) => {
      if (
        !isTopTransientModalLayer(activeTransientModalStack, layerId) ||
        coveredByNestedModalRef.current
      ) {
        return;
      }
      if (!(target instanceof HTMLElement) || target === container || !container.contains(target)) {
        return;
      }
      lastFocusedElementRef.current = target;
      const controls = tabbableControls(container);
      const idx = controls.indexOf(target);
      if (idx >= 0) {
        lastFocusedIndexRef.current = idx;
      }
    };

    let applyingRecoveryFocus = false;
    let recoveryFrame: number | null = null;
    const scheduleFocusRecovery = () => {
      if (
        recoveryFrame !== null ||
        !isTopTransientModalLayer(activeTransientModalStack, layerId) ||
        coveredByNestedModalRef.current
      ) {
        return;
      }
      recoveryFrame = window.requestAnimationFrame(() => {
        recoveryFrame = null;
        const container = dialogRef.current;
        if (
          !container ||
          !container.isConnected ||
          !isTopTransientModalLayer(activeTransientModalStack, layerId) ||
          coveredByNestedModalRef.current
        ) {
          return;
        }
        const currentRoot = (container.getRootNode?.() ?? rootNodeRef.current) as
          | Document
          | ShadowRoot
          | null;
        const doc = container.ownerDocument ?? document;
        const activeEl =
          ((currentRoot && 'activeElement' in currentRoot ? currentRoot.activeElement : null) ??
            doc.activeElement) as HTMLElement | null;
        const strandedOnDisabledDescendant = Boolean(
          activeEl &&
            activeEl !== container &&
            container.contains(activeEl) &&
            isElementDisabledOrHidden(activeEl, hasContainerGeometry(container)),
        );
        if (!isFocusLost(currentRoot, doc) && !strandedOnDisabledDescendant) {
          return;
        }
        const fallback = resolveModalFocusFallback(
          container,
          strandedOnDisabledDescendant ? activeEl : lastFocusedElementRef.current,
          lastFocusedIndexRef.current,
        );
        if (typeof fallback.focus === 'function') {
          applyingRecoveryFocus = true;
          try {
            fallback.focus({ preventScroll: true });
            lastRecoveredFocusTarget = fallback;
            if (fallback !== container) {
              recordFocusedDescendant(container, fallback);
            }
          } finally {
            applyingRecoveryFocus = false;
          }
        }
      });
    };

    const focusLayer = () => {
      const container = dialogRef.current;
      if (!container || !container.isConnected) {
        return;
      }
      const currentRoot = container.getRootNode?.() as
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
      if (activeEl && container.contains(activeEl)) {
        recordFocusedDescendant(container, activeEl);
        return;
      }
      if (lastFocusedElementRef.current) {
        scheduleFocusRecovery();
        return;
      }
      if (initialFocus === 'container') {
        container.focus({ preventScroll: true });
        return;
      }
      const focusables = tabbableControls(container);
      const preferred =
        initialFocus === 'auto'
          ? focusables.find((el) => el.dataset.autofocus === 'true')
          : undefined;
      const initialTarget = preferred ?? focusables[0] ?? container;
      initialTarget.focus({ preventScroll: true });
      if (initialTarget !== container) {
        recordFocusedDescendant(container, initialTarget);
      }
    };

    // Move focus into popover/alertdialog layers immediately and verify on the next animation frame
    if (layerKind !== 'modal') {
      focusLayer();
    }
    const focusTimer = window.requestAnimationFrame(focusLayer);

    const observedContainer = dialogRef.current;
    const handleFocusIn = (event: FocusEvent) => {
      if (!applyingRecoveryFocus) {
        lastRecoveredFocusTarget = null;
      }
      if (observedContainer) {
        recordFocusedDescendant(observedContainer, event.target);
      }
    };
    const handleFocusOut = () => {
      scheduleFocusRecovery();
    };
    let mutationObserver: MutationObserver | null = null;
    if (observedContainer) {
      const currentActive = getActiveElementInRoot(observedContainer);
      if (currentActive && observedContainer.contains(currentActive)) {
        recordFocusedDescendant(observedContainer, currentActive);
      }
      observedContainer.addEventListener('focusin', handleFocusIn);
      observedContainer.addEventListener('focusout', handleFocusOut);
      if (typeof MutationObserver !== 'undefined') {
        mutationObserver = new MutationObserver(() => {
          scheduleFocusRecovery();
        });
        mutationObserver.observe(observedContainer, {
          subtree: true,
          childList: true,
          attributes: true,
          attributeFilter: ['disabled', 'hidden', 'inert', 'aria-hidden', 'tabindex'],
        });
      }
    }

    const handleKeyDown = (event: KeyboardEvent) => {
      if (!isTopTransientModalLayer(activeTransientModalStack, layerId)) {
        return;
      }

      if (event.key === 'Escape') {
        lastRecoveredFocusTarget = null;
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
        lastRecoveredFocusTarget = null;
        trapModalTabKey(dialogRef.current, event);
      }
    };

    const capturedRoot = rootNodeRef.current;
    const capturedPrevActive = previousActiveElementRef.current;
    window.addEventListener('keydown', handleKeyDown, true);
    return () => {
      window.cancelAnimationFrame(focusTimer);
      if (recoveryFrame !== null) {
        window.cancelAnimationFrame(recoveryFrame);
        recoveryFrame = null;
      }
      mutationObserver?.disconnect();
      if (observedContainer) {
        observedContainer.removeEventListener('focusin', handleFocusIn);
        observedContainer.removeEventListener('focusout', handleFocusOut);
        if (lastRecoveredFocusTarget && observedContainer.contains(lastRecoveredFocusTarget)) {
          lastRecoveredFocusTarget = null;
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
          focusIfLost(
            resolveUsableFocusTarget(
              targetById,
              // eslint-disable-next-line react-hooks/exhaustive-deps -- Resolve the live trigger/fallback refs at restore time so desktop/mobile remounts (e.g. TimePicker) restore focus to the newly mounted connected node instead of a detached DOM snapshot.
              triggerRef?.current,
              capturedPrevActive,
              // eslint-disable-next-line react-hooks/exhaustive-deps -- Resolve the live fallback ref at restore time alongside triggerRef so remounted fallback nodes remain usable.
              fallbackFocusRef?.current,
            ),
          );
        });
      }
    };
  }, [
    dialogRef,
    fallbackFocusRef,
    initialFocus,
    isOpen,
    layerId,
    layerKind,
    restoreTriggerFocus,
    triggerElementId,
    triggerRef,
  ]);

  return { restoreTriggerFocus };
}
