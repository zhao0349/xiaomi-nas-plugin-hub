import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import {
  SLIDER_POSITION_SPRING,
  SLIDER_WIDTH_SPRING,
  clampSlidingThumbBounds,
  computeVelocityStretch,
  isSpringSettled,
  stepSpring1D,
  type SpringState,
} from './springPhysics';

export interface UseSlidingThumbOptions {
  activeIndex: number;
  itemCount: number;
  enabled?: boolean;
}

export interface UseSlidingThumbResult {
  containerRef: React.RefObject<HTMLDivElement | null>;
  thumbRef: React.RefObject<HTMLSpanElement | null>;
  setItemRef: (index: number) => (el: HTMLButtonElement | null) => void;
  thumbReady: boolean;
}

function prefersReducedMotion(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return false;
  }
  try {
    return window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  } catch {
    return false;
  }
}

/**
 * Drives a floating pill thumb across segmented/switch buttons using a real 2nd-order spring.
 * Measures button geometry relative to container via offsetLeft/offsetWidth (Shadow DOM safe).
 */
export function useSlidingThumb({
  activeIndex,
  itemCount,
  enabled = true,
}: UseSlidingThumbOptions): UseSlidingThumbResult {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const thumbRef = useRef<HTMLSpanElement | null>(null);
  const itemRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const [thumbReady, setThumbReady] = useState(false);

  const hasSnappedInitialRef = useRef(false);
  const xSpringRef = useRef<SpringState>({ position: 0, velocity: 0 });
  const wSpringRef = useRef<SpringState>({ position: 0, velocity: 0 });
  const targetRef = useRef<{ x: number; width: number; top: number; height: number }>({
    x: 0,
    width: 0,
    top: 0,
    height: 0,
  });
  const rafIdRef = useRef<number | null>(null);
  const lastFrameMsRef = useRef<number | null>(null);

  const stopAnimation = useCallback(() => {
    if (rafIdRef.current !== null && typeof window !== 'undefined') {
      window.cancelAnimationFrame(rafIdRef.current);
      rafIdRef.current = null;
    }
    lastFrameMsRef.current = null;
  }, []);

  const getTrackBounds = useCallback((): { minEdge: number; maxEdge: number } | null => {
    if (itemCount <= 0) {
      return null;
    }
    const firstEl = itemRefs.current[0];
    const lastEl = itemRefs.current[itemCount - 1];
    if (!firstEl || !lastEl || firstEl.offsetWidth <= 0 || lastEl.offsetWidth <= 0) {
      return null;
    }
    const pad = Math.max(0, firstEl.offsetLeft);
    const bleed = Math.min(2, pad);
    const minEdge = Math.max(0, firstEl.offsetLeft - bleed);
    const maxEdge = lastEl.offsetLeft + lastEl.offsetWidth + bleed;
    return maxEdge > minEdge ? { minEdge, maxEdge } : null;
  }, [itemCount]);

  const applyThumbGeometry = useCallback(
    (x: number, width: number, top: number, height: number, stretch = 1) => {
      const thumbEl = thumbRef.current;
      if (!thumbEl) {
        return;
      }
      if (height > 0) {
        thumbEl.style.top = `${top.toFixed(1)}px`;
        thumbEl.style.bottom = 'auto';
        thumbEl.style.height = `${height.toFixed(1)}px`;
      }
      const bounds = getTrackBounds();
      if (bounds) {
        const clamped = clampSlidingThumbBounds(x, width, stretch, bounds.minEdge, bounds.maxEdge);
        thumbEl.style.width = `${clamped.width.toFixed(2)}px`;
        thumbEl.style.transform = `translate3d(${clamped.x.toFixed(2)}px, 0, 0)`;
      } else {
        thumbEl.style.width = `${Math.max(0, width).toFixed(2)}px`;
        thumbEl.style.transform = `translate3d(${x.toFixed(2)}px, 0, 0) scaleX(${stretch.toFixed(4)})`;
      }
    },
    [getTrackBounds],
  );

  const snapToActive = useCallback(() => {
    if (!enabled || activeIndex < 0 || activeIndex >= itemCount) {
      return false;
    }
    const activeEl = itemRefs.current[activeIndex];
    if (!activeEl) {
      return false;
    }
    const x = activeEl.offsetLeft;
    const width = activeEl.offsetWidth;
    const top = activeEl.offsetTop;
    const height = activeEl.offsetHeight;
    if (width <= 0 || height <= 0) {
      return false;
    }
    stopAnimation();
    targetRef.current = { x, width, top, height };
    xSpringRef.current = { position: x, velocity: 0 };
    wSpringRef.current = { position: width, velocity: 0 };
    applyThumbGeometry(x, width, top, height, 1);
    hasSnappedInitialRef.current = true;
    setThumbReady(true);
    return true;
  }, [activeIndex, applyThumbGeometry, enabled, itemCount, stopAnimation]);

  const setItemRef = useCallback(
    (index: number) => (el: HTMLButtonElement | null) => {
      itemRefs.current[index] = el;
    },
    [],
  );

  useLayoutEffect(() => {
    itemRefs.current.length = itemCount;
    if (!enabled || activeIndex < 0 || activeIndex >= itemCount) {
      stopAnimation();
      hasSnappedInitialRef.current = false;
      setThumbReady(false);
      return;
    }

    const activeEl = itemRefs.current[activeIndex];
    const thumbEl = thumbRef.current;
    if (!activeEl || !thumbEl) {
      return;
    }
    const targetX = activeEl.offsetLeft;
    const targetW = activeEl.offsetWidth;
    const targetTop = activeEl.offsetTop;
    const targetHeight = activeEl.offsetHeight;

    if (targetW <= 0 || targetHeight <= 0) {
      return;
    }

    targetRef.current = { x: targetX, width: targetW, top: targetTop, height: targetHeight };

    const isHidden = typeof document !== 'undefined' && document.hidden;
    if (!hasSnappedInitialRef.current || prefersReducedMotion() || isHidden) {
      xSpringRef.current = { position: targetX, velocity: 0 };
      wSpringRef.current = { position: targetW, velocity: 0 };
      applyThumbGeometry(targetX, targetW, targetTop, targetHeight, 1);
      hasSnappedInitialRef.current = true;
      setThumbReady(true);
      stopAnimation();
      return;
    }

    setThumbReady(true);

    if (
      isSpringSettled(xSpringRef.current, targetX) &&
      isSpringSettled(wSpringRef.current, targetW)
    ) {
      applyThumbGeometry(targetX, targetW, targetTop, targetHeight, 1);
      return;
    }

    if (rafIdRef.current !== null || typeof window === 'undefined') {
      return;
    }

    const tick = (nowMs: number) => {
      const prevMs = lastFrameMsRef.current ?? nowMs - 16.67;
      lastFrameMsRef.current = nowMs;
      const dtSeconds = Math.max(0.001, (nowMs - prevMs) / 1000);
      const { x, width, top, height } = targetRef.current;

      if (prefersReducedMotion() || (typeof document !== 'undefined' && document.hidden)) {
        xSpringRef.current = { position: x, velocity: 0 };
        wSpringRef.current = { position: width, velocity: 0 };
        applyThumbGeometry(x, width, top, height, 1);
        rafIdRef.current = null;
        lastFrameMsRef.current = null;
        return;
      }

      const nextX = stepSpring1D(xSpringRef.current, x, dtSeconds, SLIDER_POSITION_SPRING);
      const nextW = stepSpring1D(wSpringRef.current, width, dtSeconds, SLIDER_WIDTH_SPRING);
      xSpringRef.current = nextX;
      wSpringRef.current = nextW;

      const xSettled = isSpringSettled(nextX, x);
      const wSettled = isSpringSettled(nextW, width);

      if (xSettled && wSettled) {
        xSpringRef.current = { position: x, velocity: 0 };
        wSpringRef.current = { position: width, velocity: 0 };
        applyThumbGeometry(x, width, top, height, 1);
        rafIdRef.current = null;
        lastFrameMsRef.current = null;
        return;
      }

      const stretch = computeVelocityStretch(nextX.velocity);
      applyThumbGeometry(nextX.position, nextW.position, top, height, stretch);
      rafIdRef.current = window.requestAnimationFrame(tick);
    };

    lastFrameMsRef.current = typeof performance !== 'undefined' ? performance.now() : null;
    rafIdRef.current = window.requestAnimationFrame(tick);
  }, [activeIndex, applyThumbGeometry, enabled, itemCount, stopAnimation]);

  // Keep thumb aligned if layout geometry changes (font size, responsive resize, tab activation)
  useEffect(() => {
    if (!enabled) {
      return undefined;
    }
    const container = containerRef.current;
    const activeEl = activeIndex >= 0 ? itemRefs.current[activeIndex] : null;

    const handleGeometrySync = () => {
      if (rafIdRef.current !== null) {
        // Update live animation target smoothly on resize if currently animating
        if (activeEl && activeEl.offsetWidth > 0 && activeEl.offsetHeight > 0) {
          targetRef.current = {
            x: activeEl.offsetLeft,
            width: activeEl.offsetWidth,
            top: activeEl.offsetTop,
            height: activeEl.offsetHeight,
          };
        }
        return;
      }
      snapToActive();
    };

    let ro: ResizeObserver | null = null;
    if (typeof ResizeObserver !== 'undefined') {
      ro = new ResizeObserver(handleGeometrySync);
      if (container) {
        ro.observe(container);
      }
      if (activeEl) {
        ro.observe(activeEl);
      }
    }

    const handleVisibility = () => {
      if (typeof document !== 'undefined' && document.hidden) {
        snapToActive();
      }
    };

    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', handleVisibility);
    }

    return () => {
      ro?.disconnect();
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', handleVisibility);
      }
    };
  }, [activeIndex, enabled, itemCount, snapToActive]);

  useEffect(() => () => stopAnimation(), [stopAnimation]);

  return {
    containerRef,
    thumbRef,
    setItemRef,
    thumbReady,
  };
}
