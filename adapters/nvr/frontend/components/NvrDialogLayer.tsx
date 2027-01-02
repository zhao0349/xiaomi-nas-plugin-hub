import { useLayoutEffect, useRef, type ReactNode, type SyntheticEvent } from 'react';
import { createPortal } from 'react-dom';
import { resolvePickerPortalTarget } from '../../../../frontend/src/components/AdaptivePicker';

export interface NvrDialogSurface { target: Element | DocumentFragment; parents: HTMLElement[] }

export function nvrDialogSurface(event: SyntheticEvent<HTMLElement>): NvrDialogSurface | null {
  const target = resolvePickerPortalTarget(event.currentTarget);
  if (!target) return null;
  const path = event.nativeEvent.composedPath();
  const parents = path.slice(Math.max(0, path.indexOf(target))).filter((node): node is HTMLElement =>
    (node as Node).nodeType === 1 && (getComputedStyle(node as Element).overflowX !== 'visible' ||
      getComputedStyle(node as Element).overflowY !== 'visible'));
  return { target, parents };
}

// The Windows host may clip a workbench inside a smaller, movable desktop window.
export function NvrDialogLayer({ surface, children, sheet = false }: {
  surface: NvrDialogSurface; children: ReactNode; sheet?: boolean;
}) {
  const { parents } = surface;
  const layer = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const el = layer.current;
    if (!el) return;
    const viewport = window.visualViewport;
    const position = () => {
      const rect = el.getBoundingClientRect();
      const x = viewport?.offsetLeft ?? 0, y = viewport?.offsetTop ?? 0;
      let left = Math.max(x, rect.left), top = Math.max(y, rect.top);
      let right = Math.min(x + (viewport?.width ?? window.innerWidth), rect.right);
      let bottom = Math.min(y + (viewport?.height ?? window.innerHeight), rect.bottom);
      for (const p of parents) {
        const bounds = p.getBoundingClientRect();
        const css = getComputedStyle(p);
        const sx = bounds.width / p.offsetWidth || 1, sy = bounds.height / p.offsetHeight || 1;
        if (css.overflowX !== 'visible') {
          const x = bounds.left + p.clientLeft * sx;
          left = Math.max(left, x); right = Math.min(right, x + p.clientWidth * sx);
        }
        if (css.overflowY !== 'visible') {
          const y = bounds.top + p.clientTop * sy;
          top = Math.max(top, y); bottom = Math.min(bottom, y + p.clientHeight * sy);
        }
      }
      const sx = rect.width / el.offsetWidth || 1, sy = rect.height / el.offsetHeight || 1;
      el.style.setProperty('--nvr-overlay-x', (left - rect.left) / sx + 'px');
      el.style.setProperty('--nvr-overlay-y', (top - rect.top) / sy + 'px');
      el.style.setProperty('--nvr-overlay-width', Math.max(0, right - left) / sx + 'px');
      el.style.setProperty('--nvr-overlay-height', Math.max(0, bottom - top) / sy + 'px');
    };
    position();
    const observer = new ResizeObserver(position);
    observer.observe(el);
    for (const p of parents) { observer.observe(p); p.addEventListener('scroll', position, { passive: true }); }
    window.addEventListener('resize', position);
    viewport?.addEventListener('resize', position);
    viewport?.addEventListener('scroll', position);
    return () => {
      observer.disconnect(); window.removeEventListener('resize', position);
      viewport?.removeEventListener('resize', position);
      viewport?.removeEventListener('scroll', position);
      for (const p of parents) p.removeEventListener('scroll', position);
    };
  }, [parents]);
  return createPortal(<div className={'nvr-bulk-overlay' + (sheet ? ' nvr-sheet-layer' : '')} ref={layer}>{children}</div>, surface.target);
}
