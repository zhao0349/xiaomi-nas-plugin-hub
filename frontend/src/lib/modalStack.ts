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

const DOCUMENT_POSITION_PRECEDING = 2;
const DOCUMENT_POSITION_FOLLOWING = 4;

export function tabbableControls(container: HTMLElement): HTMLElement[] {
  const candidates = container.querySelectorAll<HTMLElement>('button, [href], input, select, textarea, summary, [tabindex]');
  // Chromium can report layout rectangles for controls inside closed details.
  // Only the summary (and its children) remains reachable in that case.
  return Array.from(candidates).filter(element =>
    element.tabIndex >= 0 && !element.matches(':disabled') &&
    !element.closest('[inert], [aria-hidden="true"]') &&
    !element.closest('details:not([open]) > :not(summary)') && element.getClientRects().length > 0,
  );
}

/**
 * Returns a focus target only when a Tab / Shift+Tab press crosses a modal
 * focus boundary, or `null` when native sequential navigation should proceed
 * (preserving browser sub-segment navigation inside composite inputs such as
 * `<input type="datetime-local">`).
 */
export function nextModalTabStop(
  container: HTMLElement,
  activeEl: HTMLElement | null,
  shiftKey: boolean,
): HTMLElement | null {
  const controls = tabbableControls(container);
  if (controls.length === 0) {
    return container;
  }
  if (!activeEl || activeEl === container || !container.contains(activeEl)) {
    return controls[shiftKey ? controls.length - 1 : 0];
  }
  const currentIndex = controls.indexOf(activeEl);
  if (currentIndex >= 0) {
    if (shiftKey && currentIndex === 0) {
      return controls[controls.length - 1];
    }
    if (!shiftKey && currentIndex === controls.length - 1) {
      return controls[0];
    }
    return null;
  }
  const direction = shiftKey ? DOCUMENT_POSITION_PRECEDING : DOCUMENT_POSITION_FOLLOWING;
  const hasNeighbor = controls.some(el => Boolean(activeEl.compareDocumentPosition(el) & direction));
  if (hasNeighbor) {
    return null;
  }
  return controls[shiftKey ? controls.length - 1 : 0];
}

function resolveActiveElement(container: HTMLElement): HTMLElement | null {
  const root = container.getRootNode?.() as (Document | ShadowRoot) | null | undefined;
  const active =
    (root && 'activeElement' in root ? root.activeElement : null) ??
    container.ownerDocument?.activeElement ??
    (typeof document !== 'undefined' ? document.activeElement : null);
  return active as HTMLElement | null;
}

/**
 * Shared boundary-only Tab trap for modal dialogs and window fullscreen overlays.
 * Leaves interior Tab / Shift+Tab presses unhandled so native browser navigation
 * works inside composite controls and ShadowRoot/Document trees.
 */
export function trapModalTabKey(
  container: HTMLElement,
  event: Pick<KeyboardEvent, 'key' | 'shiftKey' | 'preventDefault'> & {
    altKey?: boolean;
    ctrlKey?: boolean;
    metaKey?: boolean;
  },
): boolean {
  if (event.key !== 'Tab' || event.altKey || event.ctrlKey || event.metaKey) {
    return false;
  }
  const target = nextModalTabStop(container, resolveActiveElement(container), event.shiftKey);
  if (!target) {
    return false;
  }
  event.preventDefault();
  target.focus({ preventScroll: true });
  return true;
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
      (el) => Boolean(lastFocusedEl.compareDocumentPosition(el) & DOCUMENT_POSITION_FOLLOWING),
    );
    if (following) {
      return following;
    }
    for (let i = controls.length - 1; i >= 0; i -= 1) {
      if (lastFocusedEl.compareDocumentPosition(controls[i]) & DOCUMENT_POSITION_PRECEDING) {
        return controls[i];
      }
    }
  }
  if (lastFocusedIndex >= 0) {
    return controls[Math.min(lastFocusedIndex, controls.length - 1)];
  }
  return controls[0];
}
