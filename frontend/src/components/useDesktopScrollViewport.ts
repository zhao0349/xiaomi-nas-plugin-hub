import { useEffect, type RefObject } from 'react';
import {
  computeDesktopScrollViewportHeight,
  type FrontendHostChannel,
} from '../lib/navigation';

/**
 * Maintains `--hg-desktop-viewport-height` on the root `.hg-app-shell` when running
 * inside Xiaomi Smart Storage desktop micro-app so inner content scrolls reliably.
 */
export function useDesktopScrollViewport(
  hostChannel: FrontendHostChannel,
  shellRef: RefObject<HTMLElement | null>,
): void {
  useEffect(() => {
    const el = shellRef.current;
    if (!el || typeof window === 'undefined') {
      return undefined;
    }

    if (hostChannel !== 'desktop_micro_app') {
      el.style.removeProperty('--hg-desktop-viewport-height');
      return undefined;
    }

    const updateHeight = () => {
      const top = typeof el.getBoundingClientRect === 'function' ? el.getBoundingClientRect().top : 0;
      const heightPx = computeDesktopScrollViewportHeight(window.innerHeight, top);
      el.style.setProperty('--hg-desktop-viewport-height', `${heightPx}px`);
    };

    updateHeight();
    const rafId =
      typeof window.requestAnimationFrame === 'function'
        ? window.requestAnimationFrame(updateHeight)
        : 0;
    window.addEventListener('resize', updateHeight, { passive: true });

    const observer =
      typeof ResizeObserver === 'function'
        ? new ResizeObserver(() => {
            updateHeight();
          })
        : null;
    if (observer && typeof document !== 'undefined' && document.documentElement) {
      observer.observe(document.documentElement);
    }

    return () => {
      if (rafId && typeof window.cancelAnimationFrame === 'function') {
        window.cancelAnimationFrame(rafId);
      }
      window.removeEventListener('resize', updateHeight);
      observer?.disconnect();
      el.style.removeProperty('--hg-desktop-viewport-height');
    };
  }, [hostChannel, shellRef]);
}
