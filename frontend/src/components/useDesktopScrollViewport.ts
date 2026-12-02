import { useEffect, type RefObject } from 'react';
import {
  computeDesktopScrollViewportHeight,
  type FrontendHostChannel,
} from '../lib/navigation';

function composedParent(el: HTMLElement): HTMLElement | null {
  const parent = el.assignedSlot ?? el.parentElement ?? (el.getRootNode() as ShadowRoot).host;
  return (parent as HTMLElement | undefined) ?? null;
}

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

    const ancestors: HTMLElement[] = [];
    for (let node = composedParent(el); node; node = composedParent(node)) ancestors.push(node);
    const viewport = window.visualViewport;
    const updateHeight = () => {
      const rect = el.getBoundingClientRect();
      const viewportTop = viewport?.offsetTop ?? 0;
      let bottom = viewportTop + (viewport?.height ?? window.innerHeight);
      // The floating desktop window can clip the workbench outside the market's ShadowRoot.
      for (const parent of ancestors) {
        if (getComputedStyle(parent).overflowY === 'visible' || !parent.offsetHeight) continue;
        const bounds = parent.getBoundingClientRect();
        const scale = bounds.height / parent.offsetHeight;
        bottom = Math.min(bottom, bounds.top + (parent.clientTop + parent.clientHeight) * scale);
      }
      const scale = el.offsetHeight ? rect.height / el.offsetHeight : 1;
      const height = computeDesktopScrollViewportHeight(bottom, Math.max(viewportTop, rect.top), scale);
      el.style.setProperty('--hg-desktop-viewport-height', `${height}px`);
    };
    let frame = 0;
    const schedule = () => {
      if (!frame) frame = window.requestAnimationFrame(() => { frame = 0; updateHeight(); });
    };
    updateHeight();
    const observer = new ResizeObserver(schedule);
    for (const parent of ancestors) {
      observer.observe(parent);
      parent.addEventListener('scroll', schedule, { passive: true });
    }
    window.addEventListener('resize', schedule);
    viewport?.addEventListener('resize', schedule);
    viewport?.addEventListener('scroll', schedule);

    return () => {
      window.cancelAnimationFrame(frame);
      observer.disconnect();
      for (const parent of ancestors) parent.removeEventListener('scroll', schedule);
      window.removeEventListener('resize', schedule);
      viewport?.removeEventListener('resize', schedule);
      viewport?.removeEventListener('scroll', schedule);
      el.style.removeProperty('--hg-desktop-viewport-height');
    };
  }, [hostChannel, shellRef]);
}
