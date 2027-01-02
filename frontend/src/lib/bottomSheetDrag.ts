import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type AnimationEvent as ReactAnimationEvent,
  type PointerEvent as ReactPointerEvent,
  type RefObject,
} from 'react';
import { prefersReducedMotion } from './pluginWorkbenches';

export const DESKTOP_MODAL_EXIT_FALLBACK_MS = 180;
export const SHEET_EXIT_FALLBACK_MS = 280;

export const SHEET_MAX_BLUR_PX = 10;
export const SHEET_MAX_SATURATE_PCT = 140;
export const SHEET_BLUR_EXPONENT = 3;
export const SHEET_SCRIM_EXPONENT = 2.4;

export const SHEET_SETTLE_BEZIER = [0.22, 1, 0.36, 1] as const;
export const SHEET_EXIT_BEZIER = [0.32, 0.72, 0, 1] as const;

export type CubicBezierTuple = readonly [number, number, number, number];
export type SheetFlightMode = 'idle' | 'dismiss' | 'snap-back' | 'programmatic-exit';

export interface SheetBackdropVisual {
  blurPx: number;
  saturatePct: number;
  alpha: number;
  backdropFilter: string;
  backgroundColor: string;
}

/**
 * 1:1 finger tracking downward with smooth asymptotic rubber-band resistance upward.
 */
export function computeSheetDragOffset(rawY: number): number {
  if (rawY >= 0) {
    return rawY;
  }
  return -28 * (1 - Math.exp(rawY / 140));
}

/**
 * Non-linear backdrop blur and scrim attenuation for bottom-sheet drags.
 * Uses cubic ease-in decay (`1 - p^3`) for blur so initial drag barely softens
 * the backdrop while approaching the bottom accelerates blur release.
 * Never alters backdrop `opacity` so the sheet child stays fully opaque.
 */
export function computeSheetBackdropVisual(
  progress: number,
  baseAlpha = 0.48,
): SheetBackdropVisual {
  const p = Math.min(1, Math.max(0, Number.isFinite(progress) ? progress : 0));
  const blurRetention = 1 - Math.pow(p, SHEET_BLUR_EXPONENT);
  const scrimRetention = 1 - Math.pow(p, SHEET_SCRIM_EXPONENT);
  const blurPx = SHEET_MAX_BLUR_PX * blurRetention;
  const saturatePct = 100 + (SHEET_MAX_SATURATE_PCT - 100) * blurRetention;
  const alpha = baseAlpha * scrimRetention;
  return {
    blurPx,
    saturatePct,
    alpha,
    backdropFilter: `blur(${blurPx.toFixed(2)}px) saturate(${saturatePct.toFixed(1)}%)`,
    backgroundColor: `rgba(15, 23, 42, ${alpha.toFixed(4)})`,
  };
}

function cubicBezierAxis(p1: number, p2: number, u: number): number {
  const inv = 1 - u;
  return 3 * inv * inv * u * p1 + 3 * inv * u * u * p2 + u * u * u;
}

/**
 * Evaluates a CSS cubic-bezier(x1, y1, x2, y2) timing function at normalized time x ∈ [0, 1].
 */
export function evaluateCubicBezierY(
  x1: number,
  y1: number,
  x2: number,
  y2: number,
  x: number,
): number {
  if (x <= 0) return 0;
  if (x >= 1) return 1;
  let lo = 0;
  let hi = 1;
  let mid = x;
  for (let i = 0; i < 12; i += 1) {
    mid = (lo + hi) * 0.5;
    const bx = cubicBezierAxis(x1, x2, mid);
    if (bx < x) {
      lo = mid;
    } else {
      hi = mid;
    }
  }
  return cubicBezierAxis(y1, y2, mid);
}

/**
 * Builds linear-timed WAAPI keyframes for the backdrop whose blur/scrim follow
 * the exact same non-linear attenuation law as the sheet's eased Y position.
 */
export function buildNonLinearBackdropKeyframes(options: {
  fromY: number;
  toY: number;
  sheetHeight: number;
  baseAlpha?: number;
  bezier?: CubicBezierTuple;
  steps?: number;
}): Keyframe[] {
  const {
    fromY,
    toY,
    sheetHeight,
    baseAlpha = 0.48,
    bezier = SHEET_SETTLE_BEZIER,
    steps = 12,
  } = options;
  const safeHeight = Math.max(1, sheetHeight);
  const safeSteps = Math.max(2, Math.round(steps));
  const frames: Keyframe[] = [];
  for (let i = 0; i <= safeSteps; i += 1) {
    const t = i / safeSteps;
    const eased = evaluateCubicBezierY(bezier[0], bezier[1], bezier[2], bezier[3], t);
    const y = fromY + (toY - fromY) * eased;
    const p = Math.min(1, Math.max(0, Math.max(0, y) / safeHeight));
    const visual = computeSheetBackdropVisual(p, baseAlpha);
    frames.push({
      backgroundColor: visual.backgroundColor,
      backdropFilter: visual.backdropFilter,
      webkitBackdropFilter: visual.backdropFilter,
    });
  }
  return frames;
}

export function shouldDismissSheetDrag(options: {
  offsetY: number;
  sheetHeight: number;
  velocityPxPerMs: number;
  cancelled: boolean;
}): boolean {
  const { offsetY, sheetHeight, velocityPxPerMs, cancelled } = options;
  if (cancelled) {
    return false;
  }
  const distanceThreshold = Math.min(120, Math.max(1, sheetHeight) * 0.28);
  if (velocityPxPerMs > 0.55 && offsetY > 20) {
    return true;
  }
  return offsetY > distanceThreshold && velocityPxPerMs >= -0.25;
}

export function computeSheetFlightDurationMs(options: {
  remainingPx: number;
  sheetHeight: number;
  velocityPxPerMs: number;
  mode: 'dismiss' | 'snap-back';
}): number {
  const safeHeight = Math.max(1, options.sheetHeight);
  const ratio = Math.min(1, Math.abs(options.remainingPx) / safeHeight);
  if (options.mode === 'dismiss') {
    const speedFactor = options.velocityPxPerMs > 0.55
      ? Math.max(0.58, 1 - Math.min(0.42, (options.velocityPxPerMs - 0.55) * 0.25))
      : 1;
    return Math.round(Math.min(260, Math.max(140, (120 + 140 * ratio) * speedFactor)));
  }
  return Math.round(Math.min(280, Math.max(170, 160 + 120 * ratio)));
}

/**
 * Reads the live rendered vertical translation of an element from its computed transform matrix.
 */
export function readElementTranslateY(el: HTMLElement | null): number {
  if (!el || typeof window === 'undefined' || typeof getComputedStyle !== 'function') {
    return 0;
  }
  const raw = getComputedStyle(el).transform;
  if (!raw || raw === 'none') {
    return 0;
  }
  if (typeof DOMMatrixReadOnly !== 'undefined') {
    try {
      const matrix = new DOMMatrixReadOnly(raw);
      return Number.isFinite(matrix.m42) ? matrix.m42 : 0;
    } catch {
      /* Fallback to regex parsing below */
    }
  }
  const m3d = raw.match(/^matrix3d\(([^)]+)\)$/);
  if (m3d) {
    const parts = m3d[1].split(',').map((part) => Number(part.trim()));
    return parts.length === 16 && Number.isFinite(parts[13]) ? parts[13] : 0;
  }
  const m2d = raw.match(/^matrix\(([^)]+)\)$/);
  if (m2d) {
    const parts = m2d[1].split(',').map((part) => Number(part.trim()));
    return parts.length === 6 && Number.isFinite(parts[5]) ? parts[5] : 0;
  }
  return 0;
}

function bezierCssString(bezier: CubicBezierTuple): string {
  return `cubic-bezier(${bezier[0]}, ${bezier[1]}, ${bezier[2]}, ${bezier[3]})`;
}

function applyBackdropVisual(backdropEl: HTMLElement | null, visual: SheetBackdropVisual): void {
  if (!backdropEl) return;
  backdropEl.style.backgroundColor = visual.backgroundColor;
  backdropEl.style.backdropFilter = visual.backdropFilter;
  (backdropEl.style as CSSStyleDeclaration & { webkitBackdropFilter?: string }).webkitBackdropFilter =
    visual.backdropFilter;
}

function clearBackdropInlineStyles(backdropEl: HTMLElement | null): void {
  if (!backdropEl) return;
  backdropEl.style.backgroundColor = '';
  backdropEl.style.backdropFilter = '';
  (backdropEl.style as CSSStyleDeclaration & { webkitBackdropFilter?: string }).webkitBackdropFilter = '';
}

function computeRollingVelocity(samples: ReadonlyArray<{ y: number; t: number }>, now: number): number {
  if (samples.length < 2) {
    return 0;
  }
  const latest = samples[samples.length - 1];
  if (now - latest.t > 100) {
    return 0;
  }
  let anchor = samples[0];
  for (let i = samples.length - 2; i >= 0; i -= 1) {
    if (latest.t - samples[i].t <= 80) {
      anchor = samples[i];
    } else {
      break;
    }
  }
  const dt = latest.t - anchor.t;
  if (dt <= 0) {
    return 0;
  }
  return (latest.y - anchor.y) / dt;
}

/**
 * Tracks whether the viewport is in mobile bottom-sheet layout (`max-width: 640px`).
 */
export function useIsMobileSheet(): boolean {
  const query = '(max-width: 640px)';
  const [isMobileSheet, setIsMobileSheet] = useState(
    () => typeof window !== 'undefined' && typeof window.matchMedia === 'function' && window.matchMedia(query).matches,
  );

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
      return undefined;
    }
    const media = window.matchMedia(query);
    const update = () => setIsMobileSheet(media.matches);
    update();
    media.addEventListener('change', update);
    return () => media.removeEventListener('change', update);
  }, []);

  return isMobileSheet;
}

export interface UseBottomSheetDragOptions {
  enabled: boolean;
  isOpen: boolean;
  sheetRef: RefObject<HTMLElement | null>;
  backdropRef: RefObject<HTMLElement | null>;
  baseAlpha?: number;
  onDismissCommit: () => void;
}

export interface BottomSheetDragHandlers {
  onPointerDown: (event: ReactPointerEvent<HTMLElement>) => void;
  onPointerMove: (event: ReactPointerEvent<HTMLElement>) => void;
  onPointerUp: (event: ReactPointerEvent<HTMLElement>) => void;
  onPointerCancel: (event: ReactPointerEvent<HTMLElement>) => void;
}

export interface UseBottomSheetDragResult {
  dragHandlers: BottomSheetDragHandlers;
  isDismissing: () => boolean;
  consumeCompletedDragDismiss: () => boolean;
  animateExitFromCurrentPosition: (onFinish: () => void) => boolean;
  resetOnOpen: () => void;
}

interface ActiveDragState {
  pointerId: number;
  startClientY: number;
  startOffsetY: number;
  currentOffsetY: number;
  sheetHeight: number;
  active: boolean;
  samples: Array<{ y: number; t: number }>;
}

/**
 * Shared interruptible drag-to-dismiss controller for mobile bottom sheets.
 * Supports catching the sheet mid-enter, mid-snap-back, or mid-dismiss flight,
 * tracks the pointer 1:1 downward with non-linear backdrop blur attenuation,
 * and launches WAAPI settle/dismiss flights strictly from the release offset.
 */
export function useBottomSheetDrag({
  enabled,
  isOpen,
  sheetRef,
  backdropRef,
  baseAlpha = 0.48,
  onDismissCommit,
}: UseBottomSheetDragOptions): UseBottomSheetDragResult {
  const sheetAnimRef = useRef<Animation | null>(null);
  const backdropAnimRef = useRef<Animation | null>(null);
  const flightModeRef = useRef<SheetFlightMode>('idle');
  const completedDragDismissRef = useRef(false);
  const dragRef = useRef<ActiveDragState | null>(null);
  const onDismissCommitRef = useRef(onDismissCommit);
  const configRef = useRef({ enabled, isOpen, baseAlpha });

  useEffect(() => {
    onDismissCommitRef.current = onDismissCommit;
    configRef.current = { enabled, isOpen, baseAlpha };
  }, [enabled, isOpen, baseAlpha, onDismissCommit]);

  const cancelAnimations = useCallback(() => {
    const sheetAnim = sheetAnimRef.current;
    sheetAnimRef.current = null;
    if (sheetAnim) {
      sheetAnim.onfinish = null;
      sheetAnim.oncancel = null;
      try {
        sheetAnim.cancel();
      } catch {
        /* Ignore already-finished animation cancellation */
      }
    }
    const backdropAnim = backdropAnimRef.current;
    backdropAnimRef.current = null;
    if (backdropAnim) {
      backdropAnim.onfinish = null;
      backdropAnim.oncancel = null;
      try {
        backdropAnim.cancel();
      } catch {
        /* Ignore already-finished animation cancellation */
      }
    }
    flightModeRef.current = 'idle';
  }, []);

  const clearInlineDragStyles = useCallback(() => {
    const sheetEl = sheetRef.current;
    if (sheetEl) {
      sheetEl.style.transform = '';
      sheetEl.style.transition = '';
    }
    clearBackdropInlineStyles(backdropRef.current);
  }, [sheetRef, backdropRef]);

  const resetOnOpen = useCallback(() => {
    dragRef.current = null;
    completedDragDismissRef.current = false;
    cancelAnimations();
    const sheetEl = sheetRef.current;
    if (sheetEl) {
      sheetEl.style.animation = '';
      sheetEl.style.transform = '';
      sheetEl.style.transition = '';
    }
    const backdropEl = backdropRef.current;
    if (backdropEl) {
      backdropEl.style.animation = '';
      clearBackdropInlineStyles(backdropEl);
    }
  }, [cancelAnimations, sheetRef, backdropRef]);

  const isDismissing = useCallback(() => flightModeRef.current === 'dismiss', []);

  const consumeCompletedDragDismiss = useCallback(() => {
    if (!completedDragDismissRef.current) {
      return false;
    }
    completedDragDismissRef.current = false;
    return true;
  }, []);

  const animateExitFromCurrentPosition = useCallback(
    (onFinish: () => void): boolean => {
      const sheetEl = sheetRef.current;
      const backdropEl = backdropRef.current;
      if (!sheetEl || !backdropEl || typeof sheetEl.animate !== 'function' || typeof backdropEl.animate !== 'function') {
        return false;
      }
      const currentY = readElementTranslateY(sheetEl);
      const sheetHeight = Math.max(sheetEl.getBoundingClientRect().height, 240);
      dragRef.current = null;
      cancelAnimations();
      flightModeRef.current = 'programmatic-exit';

      // Freeze CSS keyframe animations and start strictly from live rendered offset
      sheetEl.style.animation = 'none';
      backdropEl.style.animation = 'none';
      sheetEl.style.transition = 'none';
      backdropEl.style.transition = 'none';
      sheetEl.style.transform = `translate3d(0, ${currentY.toFixed(1)}px, 0)`;
      applyBackdropVisual(
        backdropEl,
        computeSheetBackdropVisual(Math.max(0, currentY) / sheetHeight, configRef.current.baseAlpha),
      );

      const remainingPx = Math.max(0, sheetHeight - currentY);
      if (remainingPx <= 1) {
        flightModeRef.current = 'idle';
        onFinish();
        return true;
      }

      const duration = computeSheetFlightDurationMs({
        remainingPx,
        sheetHeight,
        velocityPxPerMs: 0,
        mode: 'dismiss',
      });
      const sheetAnim = sheetEl.animate(
        [
          { transform: `translate3d(0, ${currentY.toFixed(1)}px, 0)` },
          { transform: `translate3d(0, ${sheetHeight.toFixed(1)}px, 0)` },
        ],
        {
          duration,
          easing: bezierCssString(SHEET_EXIT_BEZIER),
          fill: 'forwards',
        },
      );
      const backdropAnim = backdropEl.animate(
        buildNonLinearBackdropKeyframes({
          fromY: currentY,
          toY: sheetHeight,
          sheetHeight,
          baseAlpha: configRef.current.baseAlpha,
          bezier: SHEET_EXIT_BEZIER,
        }),
        {
          duration,
          easing: 'linear',
          fill: 'forwards',
        },
      );
      sheetAnimRef.current = sheetAnim;
      backdropAnimRef.current = backdropAnim;
      sheetAnim.onfinish = () => {
        if (sheetAnimRef.current !== sheetAnim) {
          return;
        }
        sheetAnimRef.current = null;
        backdropAnimRef.current = null;
        flightModeRef.current = 'idle';
        onFinish();
      };
      return true;
    },
    [cancelAnimations, sheetRef, backdropRef],
  );

  useEffect(
    () => () => {
      cancelAnimations();
      dragRef.current = null;
    },
    [cancelAnimations],
  );

  const onPointerDown = useCallback(
    (event: ReactPointerEvent<HTMLElement>) => {
      const { enabled: isEnabled, isOpen: open, baseAlpha: alpha } = configRef.current;
      if (!isEnabled || !open || event.button !== 0 || prefersReducedMotion()) {
        return;
      }
      if (flightModeRef.current === 'programmatic-exit') {
        return;
      }
      if ((event.target as Element | null)?.closest('button, a, input, select, textarea')) {
        return;
      }
      const sheetEl = sheetRef.current;
      if (!sheetEl) {
        return;
      }
      const currentY = readElementTranslateY(sheetEl);
      const sheetHeight = Math.max(sheetEl.getBoundingClientRect().height, 240);
      const caughtMidFlight = Math.abs(currentY) > 0.5 || flightModeRef.current !== 'idle';

      // Interrupt any running CSS enter or WAAPI snap-back/dismiss flight immediately
      cancelAnimations();
      sheetEl.style.animation = 'none';
      sheetEl.style.transition = 'none';
      const backdropEl = backdropRef.current;
      if (backdropEl) {
        backdropEl.style.animation = 'none';
        backdropEl.style.transition = 'none';
      }
      if (caughtMidFlight) {
        sheetEl.style.transform = `translate3d(0, ${currentY.toFixed(1)}px, 0)`;
        applyBackdropVisual(
          backdropEl,
          computeSheetBackdropVisual(Math.max(0, currentY) / sheetHeight, alpha),
        );
      }

      const now = performance.now();
      dragRef.current = {
        pointerId: event.pointerId,
        startClientY: event.clientY,
        startOffsetY: currentY,
        currentOffsetY: currentY,
        sheetHeight,
        active: caughtMidFlight,
        samples: [{ y: currentY, t: now }],
      };
      try {
        event.currentTarget.setPointerCapture(event.pointerId);
      } catch {
        /* Ignore synthetic pointer events without capture support */
      }
    },
    [cancelAnimations, sheetRef, backdropRef],
  );

  const onPointerMove = useCallback(
    (event: ReactPointerEvent<HTMLElement>) => {
      const drag = dragRef.current;
      if (!drag || drag.pointerId !== event.pointerId) {
        return;
      }
      const rawY = drag.startOffsetY + (event.clientY - drag.startClientY);
      if (!drag.active && Math.abs(event.clientY - drag.startClientY) <= 3) {
        return;
      }
      drag.active = true;
      const offsetY = computeSheetDragOffset(rawY);
      drag.currentOffsetY = offsetY;
      const now = performance.now();
      drag.samples.push({ y: offsetY, t: now });
      if (drag.samples.length > 5) {
        drag.samples.shift();
      }

      const sheetEl = sheetRef.current;
      if (sheetEl) {
        sheetEl.style.animation = 'none';
        sheetEl.style.transition = 'none';
        sheetEl.style.transform = `translate3d(0, ${offsetY.toFixed(1)}px, 0)`;
      }
      const backdropEl = backdropRef.current;
      if (backdropEl) {
        backdropEl.style.animation = 'none';
        backdropEl.style.transition = 'none';
        const progress = Math.min(1, Math.max(0, offsetY) / drag.sheetHeight);
        applyBackdropVisual(backdropEl, computeSheetBackdropVisual(progress, configRef.current.baseAlpha));
      }
    },
    [sheetRef, backdropRef],
  );

  const onPointerEnd = useCallback(
    (event: ReactPointerEvent<HTMLElement>) => {
      const drag = dragRef.current;
      if (!drag || drag.pointerId !== event.pointerId) {
        return;
      }
      dragRef.current = null;
      try {
        if (event.currentTarget.hasPointerCapture(event.pointerId)) {
          event.currentTarget.releasePointerCapture(event.pointerId);
        }
      } catch {
        /* Ignore capture release errors */
      }

      const sheetEl = sheetRef.current;
      const backdropEl = backdropRef.current;
      if (!drag.active) {
        return;
      }

      const now = performance.now();
      const offsetY = drag.currentOffsetY;
      const velocityPxPerMs = computeRollingVelocity(drag.samples, now);
      const cancelled = event.type === 'pointercancel';
      const alpha = configRef.current.baseAlpha;

      const dismiss = shouldDismissSheetDrag({
        offsetY,
        sheetHeight: drag.sheetHeight,
        velocityPxPerMs,
        cancelled,
      });

      if (dismiss) {
        const remainingPx = Math.max(0, drag.sheetHeight - offsetY);
        if (
          remainingPx <= 1 ||
          !sheetEl ||
          !backdropEl ||
          typeof sheetEl.animate !== 'function' ||
          typeof backdropEl.animate !== 'function'
        ) {
          completedDragDismissRef.current = true;
          onDismissCommitRef.current();
          return;
        }
        const bezier = velocityPxPerMs > 0.55 ? SHEET_SETTLE_BEZIER : SHEET_EXIT_BEZIER;
        const duration = computeSheetFlightDurationMs({
          remainingPx,
          sheetHeight: drag.sheetHeight,
          velocityPxPerMs,
          mode: 'dismiss',
        });
        flightModeRef.current = 'dismiss';
        const sheetAnim = sheetEl.animate(
          [
            { transform: `translate3d(0, ${offsetY.toFixed(1)}px, 0)` },
            { transform: `translate3d(0, ${drag.sheetHeight.toFixed(1)}px, 0)` },
          ],
          {
            duration,
            easing: bezierCssString(bezier),
            fill: 'forwards',
          },
        );
        const backdropAnim = backdropEl.animate(
          buildNonLinearBackdropKeyframes({
            fromY: offsetY,
            toY: drag.sheetHeight,
            sheetHeight: drag.sheetHeight,
            baseAlpha: alpha,
            bezier,
          }),
          {
            duration,
            easing: 'linear',
            fill: 'forwards',
          },
        );
        sheetAnimRef.current = sheetAnim;
        backdropAnimRef.current = backdropAnim;
        sheetAnim.onfinish = () => {
          if (sheetAnimRef.current !== sheetAnim) {
            return;
          }
          sheetAnimRef.current = null;
          backdropAnimRef.current = null;
          flightModeRef.current = 'idle';
          completedDragDismissRef.current = true;
          onDismissCommitRef.current();
        };
        return;
      }

      // Snap back smoothly from the exact release offset
      if (
        !sheetEl ||
        !backdropEl ||
        typeof sheetEl.animate !== 'function' ||
        typeof backdropEl.animate !== 'function'
      ) {
        clearInlineDragStyles();
        return;
      }
      const duration = computeSheetFlightDurationMs({
        remainingPx: offsetY,
        sheetHeight: drag.sheetHeight,
        velocityPxPerMs,
        mode: 'snap-back',
      });
      flightModeRef.current = 'snap-back';
      const sheetAnim = sheetEl.animate(
        [
          { transform: `translate3d(0, ${offsetY.toFixed(1)}px, 0)` },
          { transform: 'translate3d(0, 0px, 0)' },
        ],
        {
          duration,
          easing: bezierCssString(SHEET_SETTLE_BEZIER),
          fill: 'none',
        },
      );
      const backdropAnim = backdropEl.animate(
        buildNonLinearBackdropKeyframes({
          fromY: offsetY,
          toY: 0,
          sheetHeight: drag.sheetHeight,
          baseAlpha: alpha,
          bezier: SHEET_SETTLE_BEZIER,
        }),
        {
          duration,
          easing: 'linear',
          fill: 'none',
        },
      );
      // Clear inline overrides immediately so settled base styles show cleanly when WAAPI finishes
      // while keeping animation: 'none' so the CSS enter animation never replays.
      clearInlineDragStyles();
      sheetAnimRef.current = sheetAnim;
      backdropAnimRef.current = backdropAnim;
      sheetAnim.onfinish = () => {
        if (sheetAnimRef.current !== sheetAnim) {
          return;
        }
        sheetAnimRef.current = null;
        backdropAnimRef.current = null;
        flightModeRef.current = 'idle';
      };
    },
    [clearInlineDragStyles, sheetRef, backdropRef],
  );

  return {
    dragHandlers: {
      onPointerDown,
      onPointerMove,
      onPointerUp: onPointerEnd,
      onPointerCancel: onPointerEnd,
    },
    isDismissing,
    consumeCompletedDragDismiss,
    animateExitFromCurrentPosition,
    resetOnOpen,
  };
}

export interface UseOverlaySheetPresenceOptions {
  isOpen: boolean;
  isSheetMode: boolean;
  dragEnabled: boolean;
  sheetRef: RefObject<HTMLElement | null>;
  backdropRef: RefObject<HTMLElement | null>;
  baseAlpha: number;
  blurActiveOnClose?: boolean;
  onDismissCommit: () => void;
  onAfterClose?: () => void;
}

/**
 * Shared enter/exit presence, fallback unmount timer, interruptible exit flight,
 * and finger-following drag lifecycle for both MobilePickerSheet and HyperGlassModal.
 */
export function useOverlaySheetPresence({
  isOpen,
  isSheetMode,
  dragEnabled,
  sheetRef,
  backdropRef,
  baseAlpha,
  blurActiveOnClose = false,
  onDismissCommit,
  onAfterClose,
}: UseOverlaySheetPresenceOptions) {
  const isBrowser = typeof document !== 'undefined';
  const closeTimerRef = useRef<number | null>(null);
  const closingRef = useRef(false);
  const onAfterCloseRef = useRef(onAfterClose);
  onAfterCloseRef.current = onAfterClose;

  const [rendered, setRendered] = useState(isOpen);
  const [closing, setClosing] = useState(false);

  if (isOpen && (!rendered || closing)) {
    setRendered(true);
    setClosing(false);
  }

  const clearCloseTimer = useCallback(() => {
    if (closeTimerRef.current !== null && typeof window !== 'undefined') {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
  }, []);

  const finishClosing = useCallback(() => {
    clearCloseTimer();
    if (!closingRef.current) {
      return;
    }
    closingRef.current = false;
    setClosing(false);
    setRendered(false);
    onAfterCloseRef.current?.();
  }, [clearCloseTimer]);

  const {
    dragHandlers,
    isDismissing,
    consumeCompletedDragDismiss,
    animateExitFromCurrentPosition,
    resetOnOpen,
  } = useBottomSheetDrag({
    enabled: dragEnabled,
    isOpen,
    sheetRef,
    backdropRef,
    baseAlpha,
    onDismissCommit,
  });

  useEffect(() => clearCloseTimer, [clearCloseTimer]);

  useLayoutEffect(() => {
    clearCloseTimer();
    if (isOpen) {
      closingRef.current = false;
      resetOnOpen();
      return;
    }
    if (!rendered) {
      closingRef.current = false;
      return;
    }
    if (consumeCompletedDragDismiss() || !isBrowser || prefersReducedMotion() || typeof window === 'undefined') {
      closingRef.current = false;
      setClosing(false);
      setRendered(false);
      onAfterCloseRef.current?.();
      return;
    }
    if (blurActiveOnClose) {
      const backdropEl = backdropRef.current;
      if (backdropEl) {
        const rootNode = backdropEl.getRootNode?.() as (Document | ShadowRoot) | undefined;
        const activeEl = ((rootNode && 'activeElement' in rootNode ? rootNode.activeElement : null) ??
          document.activeElement) as HTMLElement | null;
        if (activeEl && backdropEl.contains(activeEl) && typeof activeEl.blur === 'function') {
          activeEl.blur();
        }
      }
    }
    closingRef.current = true;
    setClosing(true);
    if (isSheetMode) {
      animateExitFromCurrentPosition(finishClosing);
    }
    closeTimerRef.current = window.setTimeout(
      finishClosing,
      isSheetMode ? SHEET_EXIT_FALLBACK_MS : DESKTOP_MODAL_EXIT_FALLBACK_MS,
    );
  }, [
    isOpen,
    rendered,
    isBrowser,
    isSheetMode,
    blurActiveOnClose,
    backdropRef,
    clearCloseTimer,
    finishClosing,
    resetOnOpen,
    consumeCompletedDragDismiss,
    animateExitFromCurrentPosition,
  ]);

  const isClosingOrDismissing = useCallback(
    () => closingRef.current || isDismissing(),
    [isDismissing],
  );

  const onSurfaceAnimationEnd = useCallback(
    (event: ReactAnimationEvent<HTMLElement>) => {
      if (closingRef.current && event.target === event.currentTarget) {
        finishClosing();
      }
    },
    [finishClosing],
  );

  return {
    rendered,
    closing,
    isClosingOrDismissing,
    dragHandlers,
    onSurfaceAnimationEnd,
  };
}
