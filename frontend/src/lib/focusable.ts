export const FOCUSABLE_SELECTOR =
  'button, [href], input:not([type="hidden"]), select, textarea, summary, [tabindex]';

function isNodeHiddenOrInert(el: HTMLElement): boolean {
  if (el.hidden || el.hasAttribute?.('hidden')) {
    return true;
  }
  if ((el as HTMLElement & { inert?: boolean }).inert || el.hasAttribute?.('inert')) {
    return true;
  }
  if (el.style?.display === 'none') {
    return true;
  }
  const view = el.ownerDocument?.defaultView ?? (typeof window !== 'undefined' ? window : null);
  if (view && typeof view.getComputedStyle === 'function') {
    const computed = view.getComputedStyle(el);
    if (computed.display === 'none') {
      return true;
    }
  }
  return false;
}

function isElementVisibilityHidden(el: HTMLElement): boolean {
  const inlineVisibility = el.style?.visibility;
  if (inlineVisibility === 'hidden' || inlineVisibility === 'collapse') {
    return true;
  }
  const view = el.ownerDocument?.defaultView ?? (typeof window !== 'undefined' ? window : null);
  if (view && typeof view.getComputedStyle === 'function') {
    const computed = view.getComputedStyle(el);
    if (computed.visibility === 'hidden' || computed.visibility === 'collapse') {
      return true;
    }
  }
  return false;
}

function hasLayoutGeometry(el: HTMLElement): boolean {
  return typeof el.getClientRects === 'function' && el.getClientRects().length > 0;
}

/**
 * Returns true if `element` is disconnected, disabled, hidden, inert, or inside a closed `<details>`.
 * Unlike `isElementVisibleAndFocusable`, this allows programmatic `tabIndex={-1}` focus targets
 * (such as dialogs, error regions, or folder lists).
 */
export function isElementDisabledOrHidden(
  element: HTMLElement,
  containerHasGeometry = false,
): boolean {
  if (element.isConnected === false) {
    return true;
  }
  if (
    (typeof element.matches === 'function' && element.matches(':disabled')) ||
    Boolean((element as HTMLButtonElement).disabled)
  ) {
    return true;
  }
  if (typeof element.closest === 'function' && element.closest('[inert], [aria-hidden="true"]')) {
    return true;
  }
  // Chromium can report layout rectangles for controls inside closed <details>.
  // Only the <summary> (and its children) remains reachable in that case.
  if (typeof element.closest === 'function' && element.closest('details:not([open]) > :not(summary)')) {
    return true;
  }
  if (isElementVisibilityHidden(element)) {
    return true;
  }
  let current: HTMLElement | null = element;
  while (current) {
    if (isNodeHiddenOrInert(current)) {
      return true;
    }
    current = current.parentElement;
  }
  if (containerHasGeometry && !hasLayoutGeometry(element)) {
    return true;
  }
  return false;
}

/**
 * Returns true if `element` is connected, enabled, tabbable, and visible
 * (filtering out `hidden`, `inert`, `input[type="hidden"]`, `display: none`,
 * `visibility: hidden`, closed `<details>` descendants, and disconnected nodes).
 *
 * When `containerHasGeometry` is true (real browser layout), also requires
 * non-empty client rects; when false (e.g. JSDOM/unit tests where geometry is zero),
 * relies on DOM attributes and computed/inline styles.
 */
export function isElementVisibleAndFocusable(
  element: HTMLElement,
  containerHasGeometry = false,
): boolean {
  if (element.tabIndex < 0) {
    return false;
  }
  if (
    element.tagName === 'INPUT' &&
    String((element as HTMLInputElement).type ?? '').toLowerCase() === 'hidden'
  ) {
    return false;
  }
  return !isElementDisabledOrHidden(element, containerHasGeometry);
}

/**
 * Returns all visible, keyboard-tabbable elements within `container` in DOM order.
 */
export function getVisibleFocusableElements(container: HTMLElement): HTMLElement[] {
  if (container.isConnected === false) {
    return [];
  }
  const candidates = Array.from(container.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR));
  const containerHasGeometry =
    hasLayoutGeometry(container) ||
    (typeof container.getClientRects !== 'function' && candidates.some((el) => hasLayoutGeometry(el)));
  return candidates.filter((element) =>
    isElementVisibleAndFocusable(element, containerHasGeometry),
  );
}
