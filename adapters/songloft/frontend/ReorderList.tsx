import { useEffect, useLayoutEffect, useRef, useState, type PointerEvent, type ReactNode } from 'react';
import { HyperGlassIcon } from '../../../frontend/src/components/HyperGlassIcon';
import { isFocusLost } from '../../../frontend/src/lib/modalStack';

export interface Move {
  songId: number;
  beforeId?: number;
  afterId?: number;
}

export type ReorderControl = 'up' | 'down' | 'grip';

export function resolveReorderFocusTarget(
  control: ReorderControl,
  index: number,
  total: number,
): ReorderControl {
  if (total < 2 || index < 0 || index >= total) {
    return 'grip';
  }
  if (control === 'up') {
    return index === 0 ? 'down' : 'up';
  }
  if (control === 'down') {
    return index === total - 1 ? 'up' : 'down';
  }
  return 'grip';
}

export function formatReorderAnnouncement(
  title: string,
  toIndex: number,
  total: number,
  filtered = false,
): string {
  if (total <= 0 || toIndex < 0 || toIndex >= total) {
    return '';
  }
  if (filtered) {
    return `《${title}》已移至当前搜索结果第 ${toIndex + 1} 位，共 ${total} 条结果`;
  }
  return `已将《${title}》移至第 ${toIndex + 1} 位，共 ${total} 首`;
}

export function shouldRestoreReorderFocus(target: HTMLElement): boolean {
  const doc = target.ownerDocument;
  const root = target.getRootNode() as Document | ShadowRoot;
  if (isFocusLost(root, doc)) {
    return true;
  }
  const active = ('activeElement' in root ? root.activeElement : null) ?? doc.activeElement;
  return Boolean(
    active
    && 'disabled' in active
    && Boolean((active as HTMLButtonElement).disabled),
  );
}

interface Props<T extends { id: number; title: string }> {
  items: T[];
  editing: boolean;
  disabled: boolean;
  filtered?: boolean;
  isActive?: (item: T) => boolean;
  render: (item: T, index: number) => ReactNode;
  onMove: (move: Move) => void;
}

function scrollParent(node: HTMLElement): HTMLElement {
  let parent = node.parentElement;
  while (parent) {
    if (/(auto|scroll|overlay)/.test(getComputedStyle(parent).overflowY) && parent.scrollHeight > parent.clientHeight) return parent;
    const root = parent.getRootNode();
    parent = parent.parentElement || (root instanceof ShadowRoot ? root.host as HTMLElement : null);
  }
  return document.scrollingElement as HTMLElement;
}

export function ReorderList<T extends { id: number; title: string }>({ items, editing, disabled, filtered = false, isActive, render, onMove }: Props<T>) {
  const list = useRef<HTMLUListElement>(null);
  const drag = useRef<{ pointer: number; move: (y: number) => void; finish: (save: boolean) => void } | null>(null);
  const pendingFocus = useRef<{ songId: number; control: ReorderControl } | null>(null);
  const pendingAnnouncement = useRef<{ songId: number; title: string; to: number } | null>(null);
  const [announcement, setAnnouncement] = useState('');
  useEffect(() => () => drag.current?.finish(false), [editing, items]);
  useEffect(() => { if (disabled) drag.current?.finish(false); }, [disabled]);
  useEffect(() => {
    if (!editing) {
      pendingFocus.current = null;
      pendingAnnouncement.current = null;
      setAnnouncement('');
    }
  }, [editing]);
  useLayoutEffect(() => {
    if (disabled) return;
    const pending = pendingAnnouncement.current;
    if (pending) {
      pendingAnnouncement.current = null;
      const currentIndex = items.findIndex(item => item.id === pending.songId);
      if (currentIndex === pending.to) {
        setAnnouncement(formatReorderAnnouncement(pending.title, currentIndex, items.length, filtered));
      } else {
        setAnnouncement('');
      }
    }
    const focusState = pendingFocus.current;
    if (!focusState) return;
    pendingFocus.current = null;
    const container = list.current;
    if (!container || !editing) return;
    const currentIndex = items.findIndex(item => item.id === focusState.songId);
    if (currentIndex === -1) return;
    const targetControl = resolveReorderFocusTarget(focusState.control, currentIndex, items.length);
    const row = container.children[currentIndex] as HTMLElement | undefined;
    const target = row?.querySelector<HTMLButtonElement>(`button[data-reorder-control="${targetControl}"]`)
      ?? row?.querySelector<HTMLButtonElement>('button[data-reorder-control="grip"]');
    if (!target || !target.isConnected || target.disabled) return;
    if (shouldRestoreReorderFocus(target)) {
      target.focus();
    }
  }, [disabled, editing, filtered, items]);

  function move(from: number, to: number, focusControl?: ReorderControl) {
    if (disabled || to === from || !items[from] || !items[to]) return;
    const item = items[from];
    if (focusControl) {
      pendingFocus.current = { songId: item.id, control: focusControl };
    }
    pendingAnnouncement.current = { songId: item.id, title: item.title, to };
    setAnnouncement('');
    onMove({
      songId: item.id, ...(to > from ? { afterId: items[to].id } : { beforeId: items[to].id }),
    });
  }

  function start(event: PointerEvent<HTMLButtonElement>, from: number) {
    const container = list.current;
    if (!container || disabled || event.button !== 0 || !event.isPrimary || drag.current) return;
    event.preventDefault();
    const handle = event.currentTarget;
    handle.focus({ preventScroll: true });
    const pointer = event.pointerId;
    const rows = Array.from(container.children) as HTMLElement[];
    const positions = rows.map(row => row.getBoundingClientRect());
    const active = positions[from];
    const initialTop = container.getBoundingClientRect().top;
    const startY = event.clientY;
    const scroller = scrollParent(container);
    let currentY = startY;
    let target = from;
    let frame = 0;

    function paint() {
      const delta = currentY - startY + initialTop - container!.getBoundingClientRect().top;
      const shift = Math.min(positions[positions.length - 1].bottom - active.bottom, Math.max(positions[0].top - active.top, delta));
      const center = active.top + active.height / 2 + delta;
      // The closing gap and insertion point are measured against the original rows.
      target = positions.reduce((count, rect, index) => {
        const midpoint = rect.top + rect.height / 2;
        const passed = index < from ? center > midpoint + 1 : index > from && center >= midpoint - 1;
        return count + Number(passed);
      }, 0);
      rows.forEach((row, index) => {
        let y = index === from ? shift : 0;
        if (index > from && index <= target) y = -active.height;
        if (index < from && index >= target) y = active.height;
        row.style.transform = y ? `translateY(${y}px)` : '';
      });
    }
    function scroll() {
      const bounds = scroller === document.scrollingElement ? { top: 0, bottom: window.innerHeight } : scroller.getBoundingClientRect();
      const top = Math.max(0, bounds.top);
      const bottom = Math.min(window.innerHeight, bounds.bottom);
      const edge = Math.min(64, (bottom - top) / 4);
      const near = currentY < top + edge ? -(top + edge - currentY) : Math.max(0, currentY - bottom + edge);
      if (near) {
        scroller.scrollTop += Math.sign(near) * Math.ceil(16 * Math.min(1, Math.abs(near) / edge) ** 2);
        paint();
      }
      frame = requestAnimationFrame(scroll);
    }
    function finish(save: boolean) {
      drag.current = null;
      cancelAnimationFrame(frame);
      container!.classList.remove('sl-reordering');
      rows[from].classList.remove('sl-dragging');
      rows.forEach(row => { row.style.transform = ''; });
      try {
        if (handle.hasPointerCapture?.(pointer)) handle.releasePointerCapture(pointer);
      } catch {
        /* Ignore if browser already released capture. */
      }
      if (save) move(from, target, 'grip');
    }
    try {
      handle.setPointerCapture(pointer);
    } catch {
      return;
    }
    container.classList.add('sl-reordering');
    rows[from].classList.add('sl-dragging');
    drag.current = { pointer, move(y) { currentY = y; paint(); }, finish };
    frame = requestAnimationFrame(scroll);
  }

  return <>
    <ul className="sl-tracks sl-sortable" ref={list}>{items.map((item, index) => {
      const active = isActive?.(item) ?? false;
      return <li key={item.id} className={active ? 'sl-track-active' : undefined} aria-current={active ? 'true' : undefined}>
        {render(item, index)}
        {editing && <div className="sl-reorder-controls">
          <button type="button" className="sl-move-btn" data-reorder-control="up"
            disabled={disabled || index === 0}
            aria-label={`上移《${item.title}》`} title="上移一位"
            onClick={() => move(index, index - 1, 'up')}>
            <HyperGlassIcon name="chevron-up" size={16} />
          </button>
          <button type="button" className="sl-move-btn" data-reorder-control="down"
            disabled={disabled || index === items.length - 1}
            aria-label={`下移《${item.title}》`} title="下移一位"
            onClick={() => move(index, index + 1, 'down')}>
            <HyperGlassIcon name="chevron-down" size={16} />
          </button>
          <button type="button" className="sl-grip" data-reorder-control="grip" disabled={disabled || items.length < 2}
            aria-label={`调整《${item.title}》的顺序`} title="拖动调整顺序，也可用上下方向键"
            onPointerDown={event => start(event, index)}
            onPointerMove={event => { if (drag.current?.pointer === event.pointerId) drag.current.move(event.clientY); }}
            onPointerUp={event => { if (drag.current?.pointer === event.pointerId) { drag.current.move(event.clientY); drag.current.finish(true); } }}
            onPointerCancel={event => { if (drag.current?.pointer === event.pointerId) drag.current.finish(false); }}
            onLostPointerCapture={event => { if (drag.current?.pointer === event.pointerId) drag.current.finish(false); }}
            onKeyDown={event => {
              if (event.key === 'Escape') drag.current?.finish(false);
              if (drag.current || (event.key !== 'ArrowUp' && event.key !== 'ArrowDown')) return;
              event.preventDefault();
              const to = index + (event.key === 'ArrowUp' ? -1 : 1);
              if (items[to]) move(index, to, 'grip');
            }}><HyperGlassIcon name="menu-lines" size={19} /></button>
        </div>}
      </li>;
    })}</ul>
    <p className="hg-sr-only" role="status" aria-live="polite" aria-atomic="true">{announcement}</p>
  </>;
}
