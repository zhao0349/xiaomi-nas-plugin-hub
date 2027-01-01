import { useCallback, useEffect, useRef, useState, type MutableRefObject, type RefObject } from 'react';
import { computeScrollTargetTop, prefersReducedMotion } from './pluginWorkbenches';

export const WARNING_BANNER_ARRIVE_ANIMATION_NAME = 'hg-warn-banner-arrive';
export const WARNING_BANNER_HIGHLIGHT_FALLBACK_MS = 1350;

export interface StickyHeaderElementLike {
  getBoundingClientRect: () => { height: number };
}

export interface StickyHeaderRootLike {
  querySelector: (selector: string) => StickyHeaderElementLike | null;
}

export interface ScrollContainerElementLike extends StickyHeaderRootLike {
  scrollTop: number;
  getBoundingClientRect: () => { top: number };
  scrollTo?: (options: { top: number; behavior: ScrollBehavior }) => void;
}

export interface BannerAnimationEventLike {
  target: unknown;
  animationName: string;
}

export interface BannerElementLike {
  focus: (options?: FocusOptions) => void;
  getBoundingClientRect: () => { top: number };
  closest: (selector: string) => ScrollContainerElementLike | StickyHeaderRootLike | null;
  addEventListener: (type: 'animationend', listener: (event: BannerAnimationEventLike) => void) => void;
  removeEventListener: (
    type: 'animationend',
    listener: (event: BannerAnimationEventLike) => void,
  ) => void;
}

export interface BannerRevealWindowAdapter {
  requestAnimationFrame: (callback: FrameRequestCallback) => number;
  cancelAnimationFrame: (id: number) => void;
  setTimeout: (callback: () => void, delayMs: number) => number;
  clearTimeout: (timerId: number) => void;
  getComputedStyle?: (element: StickyHeaderElementLike) => { position?: string } | null;
  scrollY?: number;
  pageYOffset?: number;
  scrollTo: {
    (options: ScrollToOptions): void;
    (x: number, y: number): void;
  };
}

export interface BannerRevealDocumentAdapter {
  documentElement?: { scrollTop?: number } | null;
}

export interface BannerScrollOptions {
  scrollContainerSelector: string;
  gapPx: number;
  stickyHeaderSelector?: string;
  fallbackToWindow?: boolean;
  windowStickyHeaderRootSelector?: string;
}

export function measureStickyHeaderHeight(
  root: StickyHeaderRootLike | null | undefined,
  stickyHeaderSelector: string | undefined,
  getComputedStyle?: BannerRevealWindowAdapter['getComputedStyle'],
): number {
  if (!root || !stickyHeaderSelector) {
    return 0;
  }
  const header = root.querySelector(stickyHeaderSelector);
  if (!header) {
    return 0;
  }
  const pos = getComputedStyle?.(header)?.position;
  if (pos && pos !== 'sticky' && pos !== 'fixed') {
    return 0;
  }
  return header.getBoundingClientRect().height;
}

export function scrollBannerIntoView(
  bannerEl: BannerElementLike,
  options: BannerScrollOptions & {
    behavior: ScrollBehavior;
    win?: Pick<BannerRevealWindowAdapter, 'getComputedStyle' | 'scrollY' | 'pageYOffset' | 'scrollTo'>;
    doc?: BannerRevealDocumentAdapter | null;
  },
): number | null {
  const {
    scrollContainerSelector,
    gapPx,
    stickyHeaderSelector,
    fallbackToWindow = false,
    windowStickyHeaderRootSelector,
    behavior,
    win = window as unknown as BannerRevealWindowAdapter,
    doc = typeof document !== 'undefined' ? document : null,
  } = options;

  const scrollContainer = bannerEl.closest(scrollContainerSelector) as ScrollContainerElementLike | null;
  if (scrollContainer) {
    const targetTop = computeScrollTargetTop({
      elementTop: bannerEl.getBoundingClientRect().top,
      containerTop: scrollContainer.getBoundingClientRect().top,
      currentScrollTop: scrollContainer.scrollTop,
      stickyHeaderHeight: measureStickyHeaderHeight(
        scrollContainer,
        stickyHeaderSelector,
        win.getComputedStyle,
      ),
      gapPx,
    });
    if (typeof scrollContainer.scrollTo === 'function') {
      try {
        scrollContainer.scrollTo({ top: targetTop, behavior });
      } catch {
        scrollContainer.scrollTop = targetTop;
      }
    } else {
      scrollContainer.scrollTop = targetTop;
    }
    return targetTop;
  }

  if (!fallbackToWindow) {
    return null;
  }

  const currentY = win.scrollY ?? win.pageYOffset ?? doc?.documentElement?.scrollTop ?? 0;
  const stickyRoot = windowStickyHeaderRootSelector
    ? (bannerEl.closest(windowStickyHeaderRootSelector) as StickyHeaderRootLike | null)
    : null;
  const targetTop = computeScrollTargetTop({
    elementTop: bannerEl.getBoundingClientRect().top,
    containerTop: 0,
    currentScrollTop: currentY,
    stickyHeaderHeight: measureStickyHeaderHeight(
      stickyRoot,
      stickyHeaderSelector,
      win.getComputedStyle,
    ),
    gapPx,
  });
  try {
    win.scrollTo({ top: targetTop, behavior });
  } catch {
    win.scrollTo(0, targetTop);
  }
  return targetTop;
}

export interface ScheduleWarningBannerRevealOptions extends BannerScrollOptions {
  bannerRef: RefObject<BannerElementLike | null>;
  revealSeq: number;
  lastHandledRevealSeqRef: MutableRefObject<number>;
  setHighlighted: (next: boolean) => void;
  isReducedMotion?: () => boolean;
  win?: BannerRevealWindowAdapter;
  doc?: BannerRevealDocumentAdapter | null;
}

export function scheduleWarningBannerReveal(
  options: ScheduleWarningBannerRevealOptions,
): () => void {
  const {
    bannerRef,
    revealSeq,
    lastHandledRevealSeqRef,
    setHighlighted,
    scrollContainerSelector,
    gapPx,
    stickyHeaderSelector,
    fallbackToWindow = false,
    windowStickyHeaderRootSelector,
    isReducedMotion = prefersReducedMotion,
    win = window as unknown as BannerRevealWindowAdapter,
    doc = typeof document !== 'undefined' ? document : null,
  } = options;

  let cancelled = false;
  let highlightTimer: number | null = null;
  let cleanupAnimListener: (() => void) | null = null;

  const rafId = win.requestAnimationFrame(() => {
    if (cancelled) {
      return;
    }
    const bannerEl = bannerRef.current;
    if (!bannerEl) {
      return;
    }
    // Mark consumed only when rAF actually executes so cancelled/remounted setups do not drop the scroll.
    lastHandledRevealSeqRef.current = revealSeq;
    // Focus with preventScroll before measuring/scrolling so scrollTo always has the final say on position.
    try {
      bannerEl.focus({ preventScroll: true });
    } catch {
      // Do not fall back to parameterless focus(), which may cause an abrupt jump.
    }
    const reducedMotion = isReducedMotion();
    const behavior: ScrollBehavior = reducedMotion ? 'auto' : 'smooth';
    scrollBannerIntoView(bannerEl, {
      scrollContainerSelector,
      gapPx,
      stickyHeaderSelector,
      fallbackToWindow,
      windowStickyHeaderRootSelector,
      behavior,
      win,
      doc,
    });
    if (!reducedMotion) {
      setHighlighted(true);
      const finishHighlight = () => {
        if (highlightTimer !== null) {
          win.clearTimeout(highlightTimer);
          highlightTimer = null;
        }
        cleanupAnimListener?.();
        cleanupAnimListener = null;
        setHighlighted(false);
      };
      const onAnimEnd = (event: BannerAnimationEventLike) => {
        if (
          event.target === bannerEl &&
          event.animationName === WARNING_BANNER_ARRIVE_ANIMATION_NAME
        ) {
          finishHighlight();
        }
      };
      bannerEl.addEventListener('animationend', onAnimEnd);
      cleanupAnimListener = () => bannerEl.removeEventListener('animationend', onAnimEnd);
      highlightTimer = win.setTimeout(finishHighlight, WARNING_BANNER_HIGHLIGHT_FALLBACK_MS);
    }
  });

  return () => {
    cancelled = true;
    win.cancelAnimationFrame(rafId);
    cleanupAnimListener?.();
    if (highlightTimer !== null) {
      win.clearTimeout(highlightTimer);
    }
    setHighlighted(false);
  };
}

export interface UseWarningBannerRevealOptions extends BannerScrollOptions {
  bannerRef: RefObject<HTMLElement | null>;
  revealSeq: number;
  enabled: boolean;
}

export interface UseWarningBannerRevealResult {
  highlighted: boolean;
  reset: () => void;
}

/**
 * Reveals a pending SSH approval warning banner by focusing it with preventScroll,
 * smoothly scrolling its scroll container (or window fallback) into view, and driving
 * the arrival highlight animation with animationend + 1350ms fallback cleanup.
 */
export function useWarningBannerReveal({
  bannerRef,
  revealSeq,
  enabled,
  scrollContainerSelector,
  gapPx,
  stickyHeaderSelector,
  fallbackToWindow = false,
  windowStickyHeaderRootSelector,
}: UseWarningBannerRevealOptions): UseWarningBannerRevealResult {
  const lastHandledRevealSeqRef = useRef(0);
  const [highlighted, setHighlighted] = useState(false);

  const reset = useCallback(() => {
    lastHandledRevealSeqRef.current = 0;
    setHighlighted(false);
  }, []);

  useEffect(() => {
    if (
      revealSeq <= 0 ||
      revealSeq === lastHandledRevealSeqRef.current ||
      !enabled ||
      typeof window === 'undefined'
    ) {
      return undefined;
    }
    return scheduleWarningBannerReveal({
      bannerRef: bannerRef as RefObject<BannerElementLike | null>,
      revealSeq,
      lastHandledRevealSeqRef,
      setHighlighted,
      scrollContainerSelector,
      gapPx,
      stickyHeaderSelector,
      fallbackToWindow,
      windowStickyHeaderRootSelector,
    });
  }, [
    bannerRef,
    enabled,
    fallbackToWindow,
    gapPx,
    revealSeq,
    scrollContainerSelector,
    stickyHeaderSelector,
    windowStickyHeaderRootSelector,
  ]);

  return { highlighted, reset };
}
