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
  const candidates = container.querySelectorAll<HTMLElement>('button, [href], input, select, textarea, summary, [tabindex]');
  // Chromium can report layout rectangles for controls inside closed details.
  // Only the summary (and its children) remains reachable in that case.
  return Array.from(candidates).filter(element =>
    element.tabIndex >= 0 && !element.matches(':disabled') &&
    !element.closest('details:not([open]) > :not(summary)') && element.getClientRects().length > 0,
  );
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
  if (currentIndex < 0 && activeEl && activeEl !== container && container.contains(activeEl)) {
    const direction = shiftKey ? Node.DOCUMENT_POSITION_PRECEDING : Node.DOCUMENT_POSITION_FOLLOWING;
    const ordered = shiftKey ? [...controls].reverse() : controls;
    const neighbor = ordered.find(el => activeEl.compareDocumentPosition(el) & direction);
    if (neighbor) return neighbor;
  }
  return controls[cycleFocusIndex(currentIndex, controls.length, shiftKey)];
}

/** Returns true when keyboard focus has dropped out to document.body,
 * document.documentElement, a ShadowRoot host, or null. */
export function isFocusLost(
  root: Document | ShadowRoot | null | undefined,
  doc: Document,
): boolean {
  const active = (root && 'activeElement' in root ? root.activeElement : null) ?? doc.activeElement;
  if (!active || active === doc.body || active === doc.documentElement) {
    return true;
  }
  if (typeof ShadowRoot !== 'undefined' && root instanceof ShadowRoot && active === root.host) {
    return true;
  }
  return false;
}

/** Choose the nearest enabled tabbable control inside container when a focused
 * descendant is disabled or unmounted, falling back to container (tabIndex=-1). */
export function resolveModalFocusFallback(
  container: HTMLElement,
  lastFocusedEl: HTMLElement | null,
  lastFocusedIndex: number,
): HTMLElement {
  const controls = tabbableControls(container);
  if (controls.length === 0) {
    return container;
  }
  if (lastFocusedEl && lastFocusedEl.isConnected && container.contains(lastFocusedEl)) {
    if (controls.includes(lastFocusedEl)) {
      return lastFocusedEl;
    }
    const following = controls.find(
      (el) => Boolean(lastFocusedEl.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING),
    );
    if (following) {
      return following;
    }
    for (let i = controls.length - 1; i >= 0; i -= 1) {
      if (lastFocusedEl.compareDocumentPosition(controls[i]) & Node.DOCUMENT_POSITION_PRECEDING) {
        return controls[i];
      }
    }
  }
  if (lastFocusedIndex >= 0) {
    return controls[Math.min(lastFocusedIndex, controls.length - 1)];
  }
  return controls[0];
}
