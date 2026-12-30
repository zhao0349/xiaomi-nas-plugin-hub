import { useEffect, useId, useLayoutEffect, useRef, type FocusEvent, type KeyboardEvent, type RefObject } from 'react';
import { isTransientModalLayerTop, registerTransientModalLayer } from '../components/useModalKeyboardFocus';
import { tabbableControls } from './modalStack';

const ITEM_SELECTOR = 'button[role="menuitem"], button[role="menuitemradio"], button[role="menuitemcheckbox"]';

// Keep the CSS placement when it fits, then flip or scroll only the popover.
function fitMenu(menu: HTMLElement, wrap: HTMLElement) {
  const view = wrap.ownerDocument.defaultView;
  if (!view) return;
  const rect = wrap.getBoundingClientRect();
  let top = 0, bottom = view.innerHeight;
  for (let parent = wrap.parentElement; parent; parent = parent.parentElement) {
    if (/^(auto|scroll|hidden|clip)$/.test(view.getComputedStyle(parent).overflowY)) {
      const bounds = parent.getBoundingClientRect();
      top = Math.max(top, bounds.top);
      bottom = Math.min(bottom, bounds.bottom);
    }
  }
  if (!wrap.closest('.hg-topbar, [role="dialog"]')) {
    const bar = (wrap.getRootNode() as Document | ShadowRoot).querySelector('.hg-topbar');
    if (bar) top = Math.max(top, bar.getBoundingClientRect().bottom);
  }
  const above = rect.top - top - 8, below = bottom - rect.bottom - 8;
  const fullHeight = menu.scrollHeight + menu.offsetHeight - menu.clientHeight;
  const preferUp = menu.classList.contains('hg-card-menu-popover');
  const up = (preferUp ? above : below) >= fullHeight ? preferUp : above > below;
  menu.style.top = up ? 'auto' : 'calc(100% + 8px)';
  menu.style.bottom = up ? 'calc(100% + 8px)' : 'auto';
  menu.style.maxHeight = Math.max(0, up ? above : below) + 'px';
}

function focusItem(item: HTMLButtonElement | undefined) {
  if (!item) return;
  item.focus({ preventScroll: true });
  const menu = item.closest<HTMLElement>('[role="menu"]');
  if (!menu) return;
  const box = menu.getBoundingClientRect(), row = item.getBoundingClientRect();
  if (row.top < box.top) menu.scrollTop -= box.top - row.top;
  else if (row.bottom > box.bottom) menu.scrollTop += row.bottom - box.bottom;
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
    if (!open || !element || !menu) return;
    fitMenu(menu, element);
    focusEdge(initialEdge.current);
    initialEdge.current = 'first';
    const resize = () => fitMenu(menu, element);
    const view = menu.ownerDocument.defaultView;
    view?.addEventListener('resize', resize);
    return () => view?.removeEventListener('resize', resize);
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
