import { getVisibleFocusableElements } from './focusable';

export interface ModalStackEntry<TPayload = unknown> {
  id: string;
  title: string;
  triggerElementId?: string;
  payload?: TPayload;
}

export interface ModalStackState<TPayload = unknown> {
  stack: ReadonlyArray<ModalStackEntry<TPayload>>;
  lastRestoredTriggerId: string | null;
}

export function createModalStackState<TPayload = unknown>(): ModalStackState<TPayload> {
  return {
    stack: [],
    lastRestoredTriggerId: null,
  };
}

/**
 * Pushes a new modal onto the stack (or replaces an existing entry with the same ID at the top).
 */
export function pushModal<TPayload = unknown>(
  state: ModalStackState<TPayload>,
  entry: ModalStackEntry<TPayload>,
): ModalStackState<TPayload> {
  const filtered = state.stack.filter((item) => item.id !== entry.id);
  return {
    stack: [...filtered, entry],
    lastRestoredTriggerId: null,
  };
}

/**
 * Pops ONLY the topmost modal from the stack (invoked on Escape key, backdrop click, or top close button).
 * Records `triggerElementId` of the popped modal so keyboard focus can be restored accurately.
 */
export function popTopModal<TPayload = unknown>(
  state: ModalStackState<TPayload>,
): ModalStackState<TPayload> {
  if (state.stack.length === 0) {
    return state;
  }
  const popped = state.stack[state.stack.length - 1];
  return {
    stack: state.stack.slice(0, -1),
    lastRestoredTriggerId: popped.triggerElementId ?? null,
  };
}

/**
 * Closes a specific modal by ID and records its `triggerElementId`.
 */
export function closeModalById<TPayload = unknown>(
  state: ModalStackState<TPayload>,
  modalId: string,
): ModalStackState<TPayload> {
  const target = state.stack.find((item) => item.id === modalId);
  if (!target) {
    return state;
  }
  return {
    stack: state.stack.filter((item) => item.id !== modalId),
    lastRestoredTriggerId: target.triggerElementId ?? null,
  };
}

export function getTopModal<TPayload = unknown>(
  state: ModalStackState<TPayload>,
): ModalStackEntry<TPayload> | null {
  if (state.stack.length === 0) {
    return null;
  }
  return state.stack[state.stack.length - 1];
}

/**
 * Pure helper for keyboard Tab / Shift+Tab focus ring wrapping inside the active top modal.
 */
export function cycleFocusIndex(
  currentIndex: number,
  totalFocusable: number,
  shiftKey: boolean,
): number {
  if (totalFocusable <= 0) {
    return -1;
  }
  if (currentIndex < 0 || currentIndex >= totalFocusable) {
    return shiftKey ? totalFocusable - 1 : 0;
  }
  if (shiftKey) {
    return currentIndex === 0 ? totalFocusable - 1 : currentIndex - 1;
  }
  return currentIndex === totalFocusable - 1 ? 0 : currentIndex + 1;
}

export function tabbableControls(container: HTMLElement): HTMLElement[] {
  return getVisibleFocusableElements(container);
}

/** Follow DOM order even if a widget moved focus to an in-dialog tabindex=-1
 * element (for example, a directory list whose focused child was replaced). */
export function nextModalTabStop(
  container: HTMLElement,
  activeEl: HTMLElement | null,
  shiftKey: boolean,
): HTMLElement | undefined {
  const controls = tabbableControls(container);
  const currentIndex = activeEl ? controls.indexOf(activeEl) : -1;
  if (currentIndex < 0 && activeEl && container.contains(activeEl)) {
    const direction = shiftKey ? Node.DOCUMENT_POSITION_PRECEDING : Node.DOCUMENT_POSITION_FOLLOWING;
    const ordered = shiftKey ? [...controls].reverse() : controls;
    const neighbor = ordered.find(el => activeEl.compareDocumentPosition(el) & direction);
    if (neighbor) return neighbor;
  }
  return controls[cycleFocusIndex(currentIndex, controls.length, shiftKey)];
}

/**
 * Resolves a manual focus wrap target ONLY when Tab / Shift+Tab would escape the container
 * (first/last boundary, outside focus, tabindex=-1 without an in-direction neighbor, or empty container).
 * Returns `null` for internal Tab navigation so the native browser handles focus movement and scrolling.
 */
export function resolveModalTabWrapTarget(
  container: HTMLElement,
  activeEl: HTMLElement | null,
  shiftKey: boolean,
): HTMLElement | null {
  const controls = tabbableControls(container);
  if (controls.length === 0) {
    return container;
  }
  if (!activeEl || !container.contains(activeEl)) {
    return shiftKey ? controls[controls.length - 1] : controls[0];
  }
  const currentIndex = controls.indexOf(activeEl);
  if (currentIndex >= 0) {
    if (!shiftKey && currentIndex === controls.length - 1) {
      return controls[0];
    }
    if (shiftKey && currentIndex === 0) {
      return controls[controls.length - 1];
    }
    return null;
  }
  const direction = shiftKey ? Node.DOCUMENT_POSITION_PRECEDING : Node.DOCUMENT_POSITION_FOLLOWING;
  const hasNeighborInDirection = controls.some((el) =>
    Boolean(activeEl.compareDocumentPosition(el) & direction),
  );
  if (!hasNeighborInDirection) {
    return shiftKey ? controls[controls.length - 1] : controls[0];
  }
  return null;
}

/**
 * Returns true when focus has dropped out of the active layer to the document root/body,
 * ShadowRoot host, null, or a disconnected element.
 */
export function isFocusLost(
  activeEl: Element | null | undefined,
  doc: Pick<Document, 'body' | 'documentElement'>,
  root?: Document | ShadowRoot | null,
): boolean {
  if (!activeEl) {
    return true;
  }
  if ('isConnected' in activeEl && activeEl.isConnected === false) {
    return true;
  }
  if (activeEl === doc.body || activeEl === doc.documentElement) {
    return true;
  }
  if (typeof ShadowRoot !== 'undefined' && root instanceof ShadowRoot && activeEl === root.host) {
    return true;
  }
  return false;
}

/**
 * Resolves the fallback focus target inside a modal/popover layer after the previously
 * focused control is removed or disabled: picks the nearest remaining visible focusable
 * control by DOM index, or the container itself when no controls remain.
 */
export function resolveModalFocusFallback(
  container: HTMLElement,
  lastFocusedIndex: number,
): HTMLElement {
  const controls = tabbableControls(container);
  if (controls.length === 0) {
    return container;
  }
  const clampedIndex =
    lastFocusedIndex < 0 ? 0 : Math.min(lastFocusedIndex, controls.length - 1);
  return controls[clampedIndex];
}
