import { Fragment, useEffect, useId, useLayoutEffect, useRef, useState, type MouseEvent } from 'react';
import { createPortal } from 'react-dom';
import { resolvePickerPortalTarget } from './AdaptivePicker';
import { useModalKeyboardFocus } from './useModalKeyboardFocus';
import { stepWheelIndex } from '../lib/pluginWorkbenches';

const units = ['小时', '分钟', '秒钟'];
const counts = [24, 60, 60];
const rowHeight = 40;
const pad = (n: number) => String(n).padStart(2, '0');
const split = (text: string, count: number) => units.slice(0, count).map((_, i) => text.split(':')[i] ?? '');
const valid = (text: string, i: number) => /^\d{1,2}$/.test(text) && Number(text) < counts[i];
const serialize = (parts: string[]) => parts.every(valid) ? parts.map(part => pad(Number(part))).join(':') : '';
const chosen = (wheel: HTMLElement, count: number) => stepWheelIndex(count, 0, Math.round(wheel.scrollTop / rowHeight));

interface TimePickerProps {
  label: string;
  value: string;
  onChange: (value: string) => void;
  showSeconds?: boolean;
  disabled?: boolean;
  id?: string;
  className?: string;
  testId?: string;
}

function TimeWheel({ index, initial }: { index: number; initial: number }) {
  const wheel = useRef<HTMLDivElement>(null);
  const id = useId();
  const [active, setActive] = useState(initial);
  const count = counts[index];
  useLayoutEffect(() => {
    if (wheel.current) wheel.current.scrollTop = initial * rowHeight;
  }, [initial]);
  return <div className="hg-time-column">
    <span className="hg-time-unit" aria-hidden="true">{units[index]}</span>
    <div className="hg-time-wheel-frame">
      <span className="hg-wheel-lens" aria-hidden="true" />
      <div className="hg-time-wheel" role="listbox" aria-label={units[index]} tabIndex={0}
        ref={wheel} data-autofocus={index === 0 || undefined} aria-activedescendant={id + '-' + active}
        onScroll={e => setActive(chosen(e.currentTarget, count))}
        onKeyDown={e => {
          const el = e.currentTarget, current = chosen(el, count);
          let next: number;
          switch (e.key) {
            case 'ArrowDown': next = stepWheelIndex(count, current, 1); break;
            case 'ArrowUp': next = stepWheelIndex(count, current, -1); break;
            case 'Home': next = 0; break;
            case 'End': next = count - 1; break;
            default: return;
          }
          e.preventDefault(); el.scrollTop = next * rowHeight;
        }}>
        {Array.from({ length: count }, (_, n) => <div key={n} id={id + '-' + n} role="option"
          aria-selected={n === active}
          className={'hg-wheel-row ' + (n === active ? 'is-center' : 'distance-' + Math.min(2, Math.abs(n - active)))}
          onClick={() => { if (wheel.current) wheel.current.scrollTop = n * rowHeight; }}>{pad(n)}</div>)}
      </div>
    </div>
  </div>;
}

interface Surface {
  target: Element | DocumentFragment;
  ancestors: HTMLElement[];
  initial: number[];
}

export function TimePicker({ label, value, onChange, showSeconds = false, disabled = false, id, className = '', testId }: TimePickerProps) {
  const uniqueId = useId(), groupId = id ?? uniqueId;
  const count = showSeconds ? 3 : 2;
  const [parts, setParts] = useState(() => split(value, count));
  const [surface, setSurface] = useState<Surface | null>(null);
  const field = useRef<HTMLDivElement>(null), trigger = useRef<HTMLButtonElement>(null);
  const layer = useRef<HTMLDivElement>(null), dialog = useRef<HTMLElement>(null);
  const open = !!surface && !disabled;
  const { restoreTriggerFocus } = useModalKeyboardFocus({
    layerId: uniqueId, isOpen: open, dialogRef: dialog, triggerRef: trigger, onCancel: () => setSurface(null),
  });
  useEffect(() => {
    setParts(previous => previous.length === count && serialize(previous) === value ? previous : split(value, count));
  }, [count, value]);
  useEffect(() => { if (disabled) setSurface(null); }, [disabled]);

  function update(next: string[]) {
    setParts(next); onChange(serialize(next));
  }
  function changePart(index: number, text: string) {
    update(parts.map((part, i) => i === index ? text : part));
  }
  function show(event: MouseEvent<HTMLButtonElement>) {
    const target = resolvePickerPortalTarget(event.currentTarget);
    if (!target || !field.current) return;
    // The browser's composed path also includes the Windows workbench outside a market ShadowRoot.
    const path = event.nativeEvent.composedPath();
    const ancestors = path.slice(path.indexOf(field.current) + 1).filter((node): node is HTMLElement =>
      (node as Node).nodeType === 1 && (getComputedStyle(node as Element).overflowX !== 'visible'
        || getComputedStyle(node as Element).overflowY !== 'visible'));
    setSurface({ target, ancestors, initial: parts.map((part, i) =>
      /^\d{1,2}$/.test(part) && Number(part) < counts[i] ? Number(part) : 0) });
  }
  function close() { setSurface(null); restoreTriggerFocus(); }
  function confirm() {
    if (!dialog.current) return;
    const next = Array.from(dialog.current.querySelectorAll<HTMLElement>('[role=listbox]'), (wheel, i) => pad(chosen(wheel, counts[i])));
    update(next); close();
  }

  useLayoutEffect(() => {
    if (!open || !surface || !layer.current || !field.current) return;
    const plane = layer.current, input = field.current, viewport = window.visualViewport;
    const { ancestors } = surface;
    function place() {
      const rect = plane.getBoundingClientRect(), a = input.getBoundingClientRect();
      const sx = rect.width / plane.offsetWidth || 1, sy = rect.height / plane.offsetHeight || 1;
      let left = Math.max(rect.left, viewport?.offsetLeft ?? 0), top = Math.max(rect.top, viewport?.offsetTop ?? 0);
      let right = Math.min(rect.right, (viewport?.offsetLeft ?? 0) + (viewport?.width ?? window.innerWidth));
      let bottom = Math.min(rect.bottom, (viewport?.offsetTop ?? 0) + (viewport?.height ?? window.innerHeight));
      for (const p of ancestors) {
        const r = p.getBoundingClientRect(), style = getComputedStyle(p);
        const x = r.width / p.offsetWidth || 1, y = r.height / p.offsetHeight || 1;
        if (style.overflowX !== 'visible') { left = Math.max(left, r.left + p.clientLeft * x); right = Math.min(right, r.left + (p.clientLeft + p.clientWidth) * x); }
        if (style.overflowY !== 'visible') { top = Math.max(top, r.top + p.clientTop * y); bottom = Math.min(bottom, r.top + (p.clientTop + p.clientHeight) * y); }
      }
      const width = Math.max(0, (right - left) / sx), height = Math.max(0, (bottom - top) / sy);
      const below = (bottom - a.bottom) / sy - 6, above = (a.top - top) / sy - 6;
      const mobile = width < 640 || window.matchMedia('(pointer: coarse)').matches;
      const floating = mobile || Math.max(above, below) < 240;
      const flip = below < 310 && above > below;
      const space = Math.max(0, floating ? height - 16 : flip ? above : below);
      plane.dataset.mobile = String(mobile); plane.dataset.floating = String(floating);
      plane.dataset.flip = String(!floating && flip);
      const vars: Record<string, number> = {
        left: (left - rect.left) / sx, top: (top - rect.top) / sy, width, height,
        x: Math.max(4, Math.min((a.left - left) / sx, width - 264 - 4)),
        y: flip ? (bottom - a.top) / sy + 6 : (a.bottom - top) / sy + 6,
        space, 'rows-height': space >= 312 ? 200 : space >= 232 ? 120 : Math.max(40, space - 112),
      };
      for (const [name, size] of Object.entries(vars)) plane.style.setProperty('--hg-time-' + name, size + 'px');
    }
    place();
    const observer = new ResizeObserver(place); observer.observe(input); observer.observe(plane);
    for (const p of ancestors) { observer.observe(p); p.addEventListener('scroll', place, { passive: true }); }
    window.addEventListener('resize', place); window.addEventListener('scroll', place);
    viewport?.addEventListener('resize', place); viewport?.addEventListener('scroll', place);
    return () => {
      observer.disconnect();
      for (const p of ancestors) p.removeEventListener('scroll', place);
      window.removeEventListener('resize', place); window.removeEventListener('scroll', place);
      viewport?.removeEventListener('resize', place); viewport?.removeEventListener('scroll', place);
    };
  }, [open, surface]);

  return <div className={'hg-time-picker ' + className} data-testid={testId} role="group" aria-labelledby={groupId + '-label'}>
    <label id={groupId + '-label'} htmlFor={groupId + '-0'}>{label}</label>
    <div className="hg-time-field" ref={field} data-disabled={disabled || undefined}>
      {parts.map((part, i) => <Fragment key={i}>
        {i > 0 && <span className="hg-time-colon" aria-hidden="true">:</span>}
        <input type="text" id={groupId + '-' + i} inputMode="numeric" autoComplete="off" maxLength={2}
          aria-label={label + units[i]} value={part} placeholder="--" disabled={disabled}
          aria-invalid={part.length > 0 && !valid(part, i) || undefined}
          onFocus={e => e.currentTarget.select()} onClick={e => e.currentTarget.select()}
          onChange={e => {
            const text = e.currentTarget.value;
            changePart(i, text);
            if (text.length === 2 && valid(text, i)) field.current?.querySelectorAll('input')[i + 1]?.focus();
          }}
          onBlur={e => { if (/^\d$/.test(e.currentTarget.value)) changePart(i, pad(Number(e.currentTarget.value))); }} />
      </Fragment>)}
      <button type="button" className="hg-time-trigger" ref={trigger} aria-label={'选择' + label + '时间'}
        aria-expanded={open} aria-haspopup="dialog" aria-controls={open ? groupId + '-dialog' : undefined}
        data-testid={testId && testId + '-trigger'} disabled={disabled} onClick={show}>
        <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 6.5v5.8l3.7 2.2"/></svg>
      </button>
    </div>
    {open && surface && createPortal(<div ref={layer} className="hg-time-layer">
      <div className="hg-time-available" onClick={e => { if (e.target === e.currentTarget) close(); }}>
        <section className="hg-time-dialog" ref={dialog} role="dialog" aria-modal="true"
          id={groupId + '-dialog'} aria-label={'选择' + label + '时间'} data-testid={testId && testId + '-dialog'}
          onKeyDown={e => { if (e.key === 'Enter' && (e.target as HTMLElement).getAttribute('role') === 'listbox') { e.preventDefault(); confirm(); } }}>
          <strong className="hg-time-title">选择{label}时间</strong>
          <div className="hg-time-wheels">{surface.initial.map((n, i) => <TimeWheel key={i} index={i} initial={n} />)}</div>
          <button type="button" className="hg-btn hg-btn-sm hg-time-cancel" onClick={close}>取消</button>
          <button type="button" className="hg-btn hg-btn-sm hg-btn-primary hg-time-confirm" onClick={confirm}>确定</button>
        </section>
      </div>
    </div>, surface.target)}
  </div>;
}
