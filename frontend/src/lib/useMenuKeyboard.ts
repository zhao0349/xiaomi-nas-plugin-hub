import { useEffect, useId, useLayoutEffect, useRef, type FocusEvent, type KeyboardEvent, type RefObject } from 'react';
import { isTransientModalLayerTop, registerTransientModalLayer } from '../components/useModalKeyboardFocus';
import { tabbableControls } from './modalStack';

const ITEM_SELECTOR = 'button[role="menuitem"], button[role="menuitemradio"], button[role="menuitemcheckbox"]';

function ancestorsOf(wrap: HTMLElement) {
  const result: HTMLElement[] = [];
  for (let node: Element | null = wrap; node;) {
    node = node.assignedSlot ?? node.parentElement ?? (node.getRootNode() as ShadowRoot).host;
    if (node instanceof HTMLElement) result.push(node);
  }
  return result;
}

// Keep the CSS placement when it fits, then flip or scroll only the popover.
function fitMenu(menu: HTMLElement, wrap: HTMLElement, ancestors: HTMLElement[], view: Window) {
  const rect = wrap.getBoundingClientRect();
  const viewport = view.visualViewport;
  let top = viewport?.offsetTop ?? 0, bottom = top + (viewport?.height ?? view.innerHeight);
  for (const parent of ancestors) {
    if (parent.offsetHeight && view.getComputedStyle(parent).overflowY !== 'visible') {
      const bounds = parent.getBoundingClientRect();
      const scale = bounds.height / parent.offsetHeight;
      const innerTop = bounds.top + parent.clientTop * scale;
      top = Math.max(top, innerTop);
      bottom = Math.min(bottom, innerTop + parent.clientHeight * scale);
    }
  }
  if (!wrap.closest('.hg-topbar, [role="dialog"]')) {
    const bar = (wrap.getRootNode() as Document | ShadowRoot).querySelector('.hg-topbar');
    if (bar) top = Math.max(top, bar.getBoundingClientRect().bottom);
  }
  const scale = rect.height / wrap.offsetHeight || 1;
  const above = (rect.top - top) / scale - 8, below = (bottom - rect.bottom) / scale - 8;
  const fullHeight = menu.scrollHeight + menu.offsetHeight - menu.clientHeight;
  const preferUp = menu.classList.contains('hg-card-menu-popover');
  const up = (preferUp ? above : below) >= fullHeight ? preferUp : above > below;
  menu.style.top = up ? 'auto' : 'calc(100% + 8px)';
  menu.style.bottom = up ? 'calc(100% + 8px)' : 'auto';
  menu.style.transformOrigin = up ? 'bottom right' : 'top right';
  menu.style.maxHeight = Math.max(0, up ? above : below) + 'px';
}

function focusItem(item: HTMLButtonElement | undefined) {
  if (!item) return;
  item.focus({ preventScroll: true });
  const menu = item.closest<HTMLElement>('[role="menu"]');
  if (menu) revealItem(menu, item);
}

function revealItem(menu: HTMLElement, item: Element) {
  const box = menu.getBoundingClientRect(), row = item.getBoundingClientRect();
  const scale = box.height / menu.offsetHeight || 1;
  const top = box.top + menu.clientTop * scale, bottom = top + menu.clientHeight * scale;
  if (row.top < top) menu.scrollTop -= (top - row.top) / scale;
  else if (row.bottom > bottom) menu.scrollTop += (row.bottom - bottom) / scale;
}

/** Non-modal, button-triggered action menus. Pointer opening and outside dismissal
 * continue to work normally; only the trigger participates in sequential Tab order. */
export function useMenuKeyboard(
  open: boolean,
  setOpen: (next: boolean) => void,
  wrap: RefObject<HTMLDivElement | null>,
) {
  const layerId = `action-menu-${useId()}`;
  const initialEdge = useRef<'first' | 'last'>('first');
  const trigger = () => wrap.current?.querySelector<HTMLButtonElement>('button[aria-haspopup="menu"]');
  const items = () => Array.from(wrap.current?.querySelectorAll<HTMLButtonElement>(ITEM_SELECTOR) ?? [])
    .filter(item => !item.disabled && item.getAttribute('aria-disabled') !== 'true');
  const focusEdge = (edge: 'first' | 'last') => {
    const enabled = items();
    focusItem(enabled[edge === 'first' ? 0 : enabled.length - 1]);
  };

  useLayoutEffect(() => {
    const element = wrap.current;
    const menu = element?.querySelector<HTMLElement>('[role="menu"]');
    const view = menu?.ownerDocument.defaultView;
    if (!open || !element || !menu || !view) return;
    const ancestors = ancestorsOf(element);
    fitMenu(menu, element, ancestors, view);
    focusEdge(initialEdge.current);
    initialEdge.current = 'first';
    let frame = 0;
    const schedule = () => {
      if (frame) return;
      frame = view.requestAnimationFrame(() => {
        frame = 0;
        fitMenu(menu, element, ancestors, view);
        const active = (menu.getRootNode() as Document | ShadowRoot).activeElement;
        if (active && menu.contains(active)) revealItem(menu, active);
      });
    };
    const scrollTargets: EventTarget[] = [...ancestors, view];
    if (view.visualViewport) scrollTargets.push(view.visualViewport);
    for (const target of scrollTargets) target.addEventListener('scroll', schedule, { passive: true });
    view.addEventListener('resize', schedule);
    view.visualViewport?.addEventListener('resize', schedule);
    return () => {
      view.cancelAnimationFrame(frame);
      for (const target of scrollTargets) target.removeEventListener('scroll', schedule);
      view.removeEventListener('resize', schedule);
      view.visualViewport?.removeEventListener('resize', schedule);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- focusEdge reads wrap.current directly; effect is intentionally keyed on open and wrap.
  }, [open, wrap]);

  useEffect(() => {
    if (!open || !wrap.current) return;
    const doc = wrap.current.ownerDocument;
    const unregister = registerTransientModalLayer(layerId);
    const outside = (event: PointerEvent) => {
      const element = wrap.current;
      const path = typeof event.composedPath === 'function' ? event.composedPath() : [];
      if (element && !path.includes(element) &&
          !element.contains(event.target as Node | null)) {
        setOpen(false);
      }
    };
    const escape = (event: globalThis.KeyboardEvent) => {
      if (event.key !== 'Escape' || !isTransientModalLayerTop(layerId)) return;
      event.preventDefault();
      event.stopPropagation();
      trigger()?.focus({ preventScroll: true });
      setOpen(false);
    };
    doc.addEventListener('pointerdown', outside, true);
    doc.defaultView?.addEventListener('keydown', escape, true);
    return () => {
      unregister();
      doc.removeEventListener('pointerdown', outside, true);
      doc.defaultView?.removeEventListener('keydown', escape, true);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- trigger reads wrap.current directly; effect is intentionally keyed on open, setOpen, wrap, and layerId.
  }, [open, setOpen, wrap, layerId]);

  const close = () => {
    // Restore focus before removing the item (and before an action opens a dialog).
    trigger()?.focus({ preventScroll: true });
    setOpen(false);
  };
  const show = (edge: 'first' | 'last') => {
    if (open) focusEdge(edge);
    else {
      initialEdge.current = edge;
      setOpen(true);
    }
  };

  return {
    toggle: () => open ? close() : show('first'),
    close,
    onTriggerKeyDown: (event: KeyboardEvent<HTMLButtonElement>) => {
      if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault();
        event.stopPropagation();
        show(event.key === 'ArrowDown' ? 'first' : 'last');
      } else if (open && event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        close();
      }
    },
    onMenuKeyDown: (event: KeyboardEvent<HTMLDivElement>) => {
      if (event.key === 'Escape' || event.key === 'Tab') {
        if (event.key === 'Escape') {
          event.preventDefault();
          event.stopPropagation();
        }
        // Leaving Tab unhandled after restoring the trigger lets the browser
        // continue to the next/previous control. At a containing modal edge,
        // wrap once: its focus trap is suspended while this transient menu is open.
        const button = trigger();
        const dialog = button?.closest<HTMLElement>('[role="dialog"]');
        const tabbables = dialog ? tabbableControls(dialog) : [];
        const edge = event.key === 'Tab' && button && dialog
          && button === tabbables[event.shiftKey ? 0 : tabbables.length - 1];
        close();
        if (edge && tabbables.length) {
          event.preventDefault();
          tabbables[event.shiftKey ? tabbables.length - 1 : 0].focus({ preventScroll: true });
        }
        return;
      }
      let enabled = items();
      // The Hub theme controls are a horizontal group within the menu.
      const target = event.target as HTMLButtonElement;
      if ((event.key === 'ArrowRight' || event.key === 'ArrowLeft') && target.getAttribute('role') === 'menuitemradio') {
        const group = target.closest('[role="group"]');
        if (group) enabled = enabled.filter(item => group.contains(item));
      }
      if (!enabled.length) return;
      const index = enabled.indexOf(target);
      let next: number;
      switch (event.key) {
        case 'ArrowRight':
          if (target.getAttribute('role') !== 'menuitemradio') return;
          next = (index + 1) % enabled.length; break;
        case 'ArrowDown': next = (index + 1) % enabled.length; break;
        case 'ArrowLeft':
          if (target.getAttribute('role') !== 'menuitemradio') return;
          next = index < 0 ? enabled.length - 1 : (index - 1 + enabled.length) % enabled.length; break;
        case 'ArrowUp': next = index < 0 ? enabled.length - 1 : (index - 1 + enabled.length) % enabled.length; break;
        case 'Home': next = 0; break;
        case 'End': next = enabled.length - 1; break;
        default: return;
      }
      event.preventDefault();
      event.stopPropagation();
      focusItem(enabled[next]);
    },
    onBlur: (event: FocusEvent<HTMLDivElement>) => {
      if (open && !event.currentTarget.contains(event.relatedTarget as Node | null)) {
        setOpen(false);
      }
    },
  };
}
