// AdaptivePicker, WheelPicker, MobilePickerSheet, DesktopPopover, and number step pure logic.

export interface AdaptivePickerOption<T extends string = string> {
  value: T;
  label: string;
  description?: string;
  badge?: string;
  disabled?: boolean;
}

export function stepWheelIndex(optionsCount: number, currentIndex: number, delta: number): number {
  if (optionsCount <= 0) {
    return 0;
  }
  return Math.max(0, Math.min(optionsCount - 1, currentIndex + delta));
}

/** Find a selectable row starting at an inclusive index in the requested direction. */
export function findEnabledPickerIndex(
  options: readonly { disabled?: boolean }[], start: number, direction: 1 | -1,
): number {
  for (let i = start; i >= 0 && i < options.length; i += direction) {
    if (!options[i].disabled) return i;
  }
  return -1;
}

export function prefersReducedMotion(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return false;
  }
  try {
    return window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  } catch {
    return false;
  }
}

export interface ScrollTargetPositionInput {
  elementTop: number;
  containerTop: number;
  currentScrollTop: number;
  stickyHeaderHeight: number;
  gapPx?: number;
}

export function computeScrollTargetTop(input: ScrollTargetPositionInput): number {
  const elementTop = Number.isFinite(input.elementTop) ? input.elementTop : 0;
  const containerTop = Number.isFinite(input.containerTop) ? input.containerTop : 0;
  const currentScrollTop = Number.isFinite(input.currentScrollTop) ? input.currentScrollTop : 0;
  const stickyHeaderHeight =
    Number.isFinite(input.stickyHeaderHeight) && input.stickyHeaderHeight > 0
      ? input.stickyHeaderHeight
      : 0;
  const gapPx =
    typeof input.gapPx === 'number' && Number.isFinite(input.gapPx) && input.gapPx >= 0
      ? input.gapPx
      : 14;
  return Math.max(
    0,
    Math.round(currentScrollTop + (elementTop - containerTop) - stickyHeaderHeight - gapPx),
  );
}

export interface MobilePickerDraftState<T extends string = string> {
  isOpen: boolean;
  committedValue: T;
  draftValue: T;
}

export function openMobilePickerDraft<T extends string>(committedValue: T): MobilePickerDraftState<T> {
  return {
    isOpen: true,
    committedValue,
    draftValue: committedValue,
  };
}

export function updateMobilePickerDraft<T extends string>(
  state: MobilePickerDraftState<T>,
  nextDraftValue: T,
): MobilePickerDraftState<T> {
  return {
    ...state,
    draftValue: nextDraftValue,
  };
}

export function cancelMobilePickerDraft<T extends string>(
  state: MobilePickerDraftState<T>,
): MobilePickerDraftState<T> {
  return {
    isOpen: false,
    committedValue: state.committedValue,
    draftValue: state.committedValue,
  };
}

export function confirmMobilePickerDraft<T extends string>(
  state: MobilePickerDraftState<T>,
): MobilePickerDraftState<T> {
  return {
    isOpen: false,
    committedValue: state.draftValue,
    draftValue: state.draftValue,
  };
}

export interface DesktopPopoverRect {
  left: number;
  top: number;
  right: number;
  bottom: number;
  width: number;
  height: number;
}

export interface DesktopPopoverBounds {
  left: number;
  top: number;
  right: number;
  bottom: number;
}

export interface DesktopPopoverContainer {
  left: number;
  top: number;
  right: number;
  bottom: number;
  scaleX?: number;
  scaleY?: number;
}

export interface DesktopPopoverLayoutOptions {
  minWidth?: number;
  preferredMaxHeight?: number;
  flipThreshold?: number;
  edgeGap?: number;
  triggerGap?: number;
  container?: DesktopPopoverContainer;
}

export interface DesktopPopoverLayout {
  offscreen: boolean;
  flipUpward: boolean;
  left: number;
  top: number | null;
  bottom: number | null;
  width: number;
  maxHeight: number;
}

/**
 * Computes clamped coordinates and vertical flip direction for portaled desktop picker
 * popovers inside a scroll container, modal backdrop, or host viewport.
 */
export function computeDesktopPopoverLayout(
  trigger: DesktopPopoverRect,
  clipBounds: DesktopPopoverBounds,
  placementBounds: DesktopPopoverBounds,
  options: DesktopPopoverLayoutOptions = {},
): DesktopPopoverLayout {
  const minWidth = options.minWidth ?? 240;
  const preferredMaxHeight = options.preferredMaxHeight ?? 290;
  const flipThreshold = options.flipThreshold ?? 240;
  const edgeGap = options.edgeGap ?? 8;
  const triggerGap = options.triggerGap ?? 6;
  const container = options.container;
  const scaleX = container?.scaleX && container.scaleX > 0 ? container.scaleX : 1;
  const scaleY = container?.scaleY && container.scaleY > 0 ? container.scaleY : 1;
  const originLeft = container?.left ?? 0;
  const originTop = container?.top ?? 0;
  const originBottom = container?.bottom ?? placementBounds.bottom;

  const offscreen =
    clipBounds.right <= clipBounds.left ||
    clipBounds.bottom <= clipBounds.top ||
    trigger.bottom <= clipBounds.top ||
    trigger.top >= clipBounds.bottom ||
    trigger.right <= clipBounds.left ||
    trigger.left >= clipBounds.right;

  const usableLeft = placementBounds.left + edgeGap;
  const usableRight = placementBounds.right - edgeGap;
  const maxAvailableWidth = Math.max(0, usableRight - usableLeft);
  const desiredWidth = Math.min(Math.max(trigger.width, minWidth), maxAvailableWidth);

  let viewportLeft = trigger.left;
  if (viewportLeft + desiredWidth > usableRight) {
    // Align to the trigger's right edge when near the right boundary so end-aligned triggers stay flush.
    const rightAligned = trigger.right - desiredWidth;
    viewportLeft = rightAligned >= usableLeft ? rightAligned : usableRight - desiredWidth;
  }
  viewportLeft = Math.max(usableLeft, Math.min(viewportLeft, usableRight - desiredWidth));

  const below = (placementBounds.bottom - trigger.bottom) / scaleY - edgeGap;
  const above = (trigger.top - placementBounds.top) / scaleY - edgeGap;
  const flipUpward = below < Math.min(preferredMaxHeight, flipThreshold) && above > below;
  const maxHeight = Math.max(
    0,
    Math.min(preferredMaxHeight, flipUpward ? above : below),
  );

  return {
    offscreen,
    flipUpward,
    left: (viewportLeft - originLeft) / scaleX,
    top: flipUpward ? null : (trigger.bottom - originTop) / scaleY + triggerGap,
    bottom: flipUpward ? (originBottom - trigger.top) / scaleY + triggerGap : null,
    width: desiredWidth / scaleX,
    maxHeight,
  };
}

export interface FixedContainerCandidateLike {
  getAttribute?: (name: string) => string | null;
}

/**
 * Resolves the DOM element acting as the positioning containing block for a portaled
 * desktop picker popover: the enclosing `.hg-modal-backdrop` when inside a modal, or
 * `.hg-app-shell[data-host-channel="desktop_micro_app"]` (which uses `contain: layout paint`).
 * Returns null for standard viewport-fixed hosts (`lan_browser`, `mobile_app_webview`).
 */
export function resolveDesktopPopoverFixedContainer(
  modalBackdrop: HTMLElement | null,
  portalTarget: Element | DocumentFragment | null,
): HTMLElement | null;
export function resolveDesktopPopoverFixedContainer<T extends FixedContainerCandidateLike>(
  modalBackdrop: T | null,
  portalTarget: T | DocumentFragment | null,
): T | null;
export function resolveDesktopPopoverFixedContainer(
  modalBackdrop: FixedContainerCandidateLike | null,
  portalTarget: FixedContainerCandidateLike | DocumentFragment | null,
): FixedContainerCandidateLike | null {
  if (modalBackdrop) {
    return modalBackdrop;
  }
  if (
    portalTarget &&
    'getAttribute' in portalTarget &&
    typeof portalTarget.getAttribute === 'function' &&
    portalTarget.getAttribute('data-host-channel') === 'desktop_micro_app'
  ) {
    return portalTarget;
  }
  return null;
}

export interface FixedElementBoxLike {
  getBoundingClientRect: () => DesktopPopoverRect;
  offsetWidth: number;
  offsetHeight: number;
  clientLeft: number;
  clientTop: number;
  clientWidth: number;
  clientHeight: number;
}

/**
 * Measures the padding-box viewport bounds and scale of a fixed positioning container
 * so portaled popovers align cleanly inside scaled or contained desktop shells.
 */
export function measureDesktopPopoverContainerCoords(
  fixedContainer: FixedElementBoxLike,
): Required<DesktopPopoverContainer> {
  const cb = fixedContainer.getBoundingClientRect();
  const scaleX = cb.width / fixedContainer.offsetWidth || 1;
  const scaleY = cb.height / fixedContainer.offsetHeight || 1;
  const left = cb.left + fixedContainer.clientLeft * scaleX;
  const top = cb.top + fixedContainer.clientTop * scaleY;
  return {
    left,
    top,
    right: left + fixedContainer.clientWidth * scaleX,
    bottom: top + fixedContainer.clientHeight * scaleY,
    scaleX,
    scaleY,
  };
}

export interface NumberStepBounds {
  min?: number;
  max?: number;
  step?: number;
}

function clampNumber(value: number, { min, max }: NumberStepBounds): number {
  let next = value;
  if (min !== undefined && next < min) next = min;
  if (max !== undefined && next > max) next = max;
  return next;
}

/** Decimal places of a finite number, including exponent forms such as `1e-7`. */
function fractionDigits(value: number): number {
  const [mantissa, exponent = '0'] = String(Math.abs(value)).split('e');
  return Math.max(0, (mantissa.split('.')[1] ?? '').length - Number(exponent));
}

/** Applies one `- / +` press of HyperGlassNumberInput, keeping the result inside bounds and on the step's precision. */
export function stepNumberInputValue(value: string, direction: 1 | -1, bounds: NumberStepBounds): string {
  const step = bounds.step && bounds.step > 0 ? bounds.step : 1;
  const current = Number(value);
  if (value.trim() === '' || !Number.isFinite(current)) {
    return String(clampNumber(bounds.min ?? 0, bounds));
  }
  const decimals = Math.min(10, Math.max(fractionDigits(step), fractionDigits(current)));
  const next = Number((current + direction * step).toFixed(decimals));
  return String(clampNumber(next, bounds));
}

export function scrollElementToTop(
  container: HTMLElement,
  top: number,
  behavior: ScrollBehavior,
): void {
  if (typeof container.scrollTo === 'function') {
    try {
      container.scrollTo({ top, behavior });
      return;
    } catch {
      // Fall through to direct scrollTop assignment on legacy WebViews.
    }
  }
  container.scrollTop = top;
}

export interface RadioGroupKeyEventLike {
  altKey: boolean;
  ctrlKey: boolean;
  metaKey: boolean;
  key: string;
  target: EventTarget | null;
  currentTarget: Pick<HTMLElement, 'querySelectorAll'>;
  preventDefault: () => void;
}

export function navigateRadioCards(event: RadioGroupKeyEventLike): void {
  if (event.altKey || event.ctrlKey || event.metaKey) return;
  const cards = Array.from(
    event.currentTarget.querySelectorAll<HTMLButtonElement>('button[role="radio"]:not(:disabled)'),
  );
  const current = cards.indexOf(event.target as HTMLButtonElement);
  if (current < 0) return;
  const next =
    event.key === 'Home'
      ? 0
      : event.key === 'End'
        ? cards.length - 1
        : event.key === 'ArrowRight' || event.key === 'ArrowDown'
          ? (current + 1) % cards.length
          : event.key === 'ArrowLeft' || event.key === 'ArrowUp'
            ? (current - 1 + cards.length) % cards.length
            : -1;
  if (next < 0) return;
  event.preventDefault();
  cards[next].focus();
  cards[next].click();
}
