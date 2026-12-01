import { useEffect, useId, useLayoutEffect, useRef, useState, type SyntheticEvent } from 'react';

import { createPortal } from 'react-dom';
import { resolvePickerPortalTarget } from '../../components/AdaptivePicker';
import { HyperGlassCheckbox } from '../../components/HyperGlassCheckbox';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';
import { acquireModalScrollLock, resolveScrollLockTarget } from '../../lib/modalScrollLock';
import { registerTransientModalLayer, useModalKeyboardFocus } from '../../components/useModalKeyboardFocus';

export interface RecordingFilter {
  year: number;
  month: number;
  day: number;
  hour: number;
  minute: number;
  useHour: boolean;
  useMinute: boolean;
}

export const pad = (value: number) => String(value).padStart(2, '0');
export function filterDate(filter: RecordingFilter) {
  return [filter.year, pad(filter.month), pad(filter.day)].join('-');
}
export function initialRecordingFilter(zone?: string | null): RecordingFilter {
  const options: Intl.DateTimeFormatOptions = { year: 'numeric', month: 'numeric', day: 'numeric',
    hour: 'numeric', minute: 'numeric', hourCycle: 'h23' };
  let format: Intl.DateTimeFormat;
  try { format = new Intl.DateTimeFormat('en-GB', { ...options, timeZone: zone || undefined }); }
  catch { format = new Intl.DateTimeFormat('en-GB', options); }
  const parts = Object.fromEntries(format.formatToParts(new Date()).map(p => [p.type, p.value]));
  return { year: +parts.year, month: +parts.month, day: +parts.day, hour: +parts.hour, minute: +parts.minute,
    useHour: true, useMinute: false };
}
const daysInMonth = (year: number, month: number) => new Date(Date.UTC(year, month, 0)).getUTCDate();
type Field = 'year' | 'month' | 'day' | 'hour' | 'minute';
const fields: [Field, string][] = [['year', '年'], ['month', '月'], ['day', '日'], ['hour', '时'], ['minute', '分']];

function DesktopNumberPicker({ label, value, min, max, disabled, onChange }: NumberPickerProps) {
  const id = useId();
  const input = useRef<HTMLInputElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const [draft, setDraft] = useState(pad(value));
  const [clipParents, setClipParents] = useState<HTMLElement[] | null>(null);
  const open = clipParents !== null;
  const [flip, setFlip] = useState(false);
  const [availableHeight, setAvailableHeight] = useState(224);
  const [highlight, setHighlight] = useState<number | null>(null);
  const clamp = (n: number) => Math.max(min, Math.min(max, n));

  useEffect(() => { setDraft(pad(value)); }, [value]);
  useLayoutEffect(() => {
    const anchor = input.current?.parentElement;
    if (!clipParents || !anchor) return;
    const update = () => {
      let top = 0;
      let bottom = window.innerHeight;
      for (const parent of clipParents) {
        const rect = parent.getBoundingClientRect();
        const scale = rect.height / parent.offsetHeight || 1;
        const innerTop = rect.top + parent.clientTop * scale;
        top = Math.max(top, innerTop);
        bottom = Math.min(bottom, innerTop + parent.clientHeight * scale);
      }
      const rect = anchor.getBoundingClientRect();
      if (rect.bottom <= top || rect.top >= bottom) {
        setClipParents(null);
        return;
      }
      const scale = rect.height / anchor.offsetHeight || 1;
      const above = (rect.top - top) / scale - 8;
      const below = (bottom - rect.bottom) / scale - 8;
      const upward = below < 224 && above > below;
      setFlip(upward);
      setAvailableHeight(Math.max(0, Math.min(224, upward ? above : below)));
    };
    update();
    const observer = new ResizeObserver(update);
    observer.observe(anchor);
    for (const parent of clipParents) {
      observer.observe(parent);
      parent.addEventListener('scroll', update, { passive: true });
    }
    window.addEventListener('scroll', update, { passive: true });
    window.addEventListener('resize', update);
    return () => {
      observer.disconnect();
      for (const parent of clipParents) parent.removeEventListener('scroll', update);
      window.removeEventListener('scroll', update);
      window.removeEventListener('resize', update);
    };
  }, [clipParents]);

  useLayoutEffect(() => {
    const box = list.current;
    const option = box?.children[(highlight ?? value) - min] as HTMLElement | undefined;
    if (!box || !option) return;
    const top = option.offsetTop;
    const bottom = top + option.offsetHeight;
    if (highlight === null) box.scrollTop = top - (box.clientHeight - option.offsetHeight) / 2;
    else if (top < box.scrollTop) box.scrollTop = top;
    else if (bottom > box.scrollTop + box.clientHeight) box.scrollTop = bottom - box.clientHeight;
  }, [open, availableHeight, highlight, min, value]);

  useEffect(() => {
    const element = input.current?.parentElement;
    if (!open || !element) return;
    const unregister = registerTransientModalLayer(id);
    const dismissOutside = (event: Event) => {
      if (event.composedPath().includes(element)) return;
      input.current?.blur();
      setClipParents(null);
    };
    const root = element.getRootNode();
    root.addEventListener('pointerdown', dismissOutside, true);
    const outsideHost = (event: Event) => {
      if (root instanceof ShadowRoot && !event.composedPath().includes(root.host)) dismissOutside(event);
    };
    if (root instanceof ShadowRoot) root.ownerDocument.addEventListener('pointerdown', outsideHost, true);
    return () => {
      unregister();
      root.removeEventListener('pointerdown', dismissOutside, true);
      if (root instanceof ShadowRoot) root.ownerDocument.removeEventListener('pointerdown', outsideHost, true);
    };
  }, [open, id]);
  function show(event: SyntheticEvent) {
    const path = event.nativeEvent.composedPath();
    // The native event path includes scroll containers outside the market's ShadowRoot.
    const parents = path.slice(path.indexOf(event.currentTarget) + 1).filter((node): node is HTMLElement =>
      (node as Node).nodeType === 1 && getComputedStyle(node as Element).overflowY !== 'visible');
    setHighlight(null);
    setClipParents(parents);
  }
  function commit(n: number) {
    setDraft(pad(n));
    setClipParents(null);
    setHighlight(null);
    if (n !== value) onChange(n);
  }
  function typedValue() {
    const num = Number(draft);
    return /^\d+$/.test(draft) && num >= min && num <= max ? num : value;
  }

  return <div className="nvr-date-combo" onBlur={e => {
    if (!e.currentTarget.contains(e.relatedTarget)) commit(typedValue());
  }}>
    <input ref={input} className="hg-text-input hg-tabular nvr-keyboard-field" aria-label={label}
      role="combobox" aria-autocomplete="none" aria-expanded={open} aria-controls={open ? id : undefined}
      aria-activedescendant={open ? id + '-' + (highlight ?? value) : undefined}
      inputMode="numeric" autoComplete="off" value={draft} disabled={disabled}
      onFocus={e => e.currentTarget.select()} onClick={e => { if (!open) show(e); }}
      onChange={e => { setDraft(e.target.value); setHighlight(null); }}
      onKeyDown={e => {
        if (e.key === 'Escape') {
          if (open) { e.preventDefault(); e.stopPropagation(); }
          setDraft(pad(value)); setClipParents(null); setHighlight(null);
        } else if (e.key === 'Enter') {
          e.preventDefault(); commit(highlight ?? typedValue());
        } else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
          e.preventDefault();
          if (!open) show(e);
          else setHighlight(clamp((highlight ?? typedValue()) + (e.key === 'ArrowDown' ? 1 : -1)));
        } else if (open && (e.key === 'PageDown' || e.key === 'PageUp')) {
          e.preventDefault(); setHighlight(clamp((highlight ?? typedValue()) + (e.key === 'PageDown' ? 5 : -5)));
        } else if (open && (e.key === 'Home' || e.key === 'End') && !e.shiftKey) {
          e.preventDefault(); setHighlight(e.key === 'Home' ? min : max);
        }
      }} />
    <button type="button" className="nvr-date-toggle" tabIndex={-1} aria-label={'选择' + label}
      aria-haspopup="listbox" aria-expanded={open} disabled={disabled}
      onMouseDown={e => e.preventDefault()} onClick={e => {
        input.current?.focus(); if (open) setClipParents(null); else show(e);
      }}><HyperGlassIcon name="chevron-down" size={14} /></button>
    {open && !disabled && <div ref={list} id={id} role="listbox" aria-label={'选择' + label} tabIndex={-1}
      style={{ maxHeight: availableHeight }} className={'hg-picker-popover nvr-date-options' + (flip ? ' is-flipped-up' : '')}
      onMouseDown={e => e.preventDefault()}>
      {Array.from({ length: max - min + 1 }, (_, i) => min + i).map(n =>
        <button type="button" role="option" id={id + '-' + n} key={n} tabIndex={-1} aria-selected={value === n}
          className={'hg-picker-option' + (value === n ? ' is-selected' : '') + (highlight === n ? ' is-highlighted' : '')}
          onClick={() => { commit(n); input.current?.focus(); }}>{pad(n)}</button>)}
    </div>}
  </div>;
}

interface NumberPickerProps {
  label: string; value: number; min: number; max: number; disabled?: boolean; onChange: (v: number) => void;
}

function MobileNumberPicker(props: NumberPickerProps) {
  const { label, value, min, max, disabled, onChange } = props;
  const id = useId();
  const [open, setOpen] = useState(false);
  const [pending, setPending] = useState(value);
  const wheel = useRef<HTMLDivElement>(null);
  const sheet = useRef<HTMLElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const { restoreTriggerFocus } = useModalKeyboardFocus({ layerId: id, isOpen: open, dialogRef: sheet,
    triggerRef: trigger, onCancel: () => setOpen(false) });
  useLayoutEffect(() => {
    if (open && wheel.current) wheel.current.scrollTop = (value - min) * 40;
  }, [open, min, value]);
  useEffect(() => {
    if (open) return acquireModalScrollLock(resolveScrollLockTarget(trigger.current));
  }, [open]);
  function close() { setOpen(false); restoreTriggerFocus(); }
  const modal = open && <div className="hg-picker-sheet-backdrop nvr-wheel-overlay" onClick={close}>
    <section ref={sheet} className="hg-picker-sheet nvr-wheel-sheet" role="dialog" aria-modal="true" aria-label={'选择' + label}
      onClick={e => e.stopPropagation()}>
      <div className="hg-picker-sheet-topbar nvr-wheel-toolbar"><button type="button" className="hg-picker-sheet-action is-cancel" onClick={close}>取消</button>
        <strong className="hg-picker-sheet-title">选择{label}</strong><button type="button" className="hg-picker-sheet-action is-confirm" onClick={() => {
          if (wheel.current) onChange(Math.min(max, Math.max(min, min + Math.round(wheel.current.scrollTop / 40))));
          close();
        }}>确认</button></div>
      <div className="nvr-wheel-frame"><span className="hg-wheel-lens" aria-hidden="true" /><div ref={wheel} className="nvr-number-wheel" role="listbox" aria-label={label}
        tabIndex={0} data-autofocus="true" aria-activedescendant={id + '-' + pending}
        onScroll={e => setPending(Math.min(max, Math.max(min, min + Math.round(e.currentTarget.scrollTop / 40))))}
        onKeyDown={e => {
          if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
            e.preventDefault(); e.currentTarget.scrollTop += e.key === 'ArrowDown' ? 40 : -40;
          }
        }}>
        {Array.from({ length: max - min + 1 }, (_, i) => min + i).map(n =>
          <div key={n} id={id + '-' + n} role="option" aria-selected={n === pending}
            className={'hg-wheel-row ' + (n === pending ? 'is-center' : 'distance-' + Math.min(2, Math.abs(n - pending)))}
            onClick={() => { if (wheel.current) wheel.current.scrollTop = (n - min) * 40; }}>{pad(n)}</div>)}
      </div></div>
    </section>
  </div>;
  const portal = modal && resolvePickerPortalTarget(trigger.current);
  return <>
    <button ref={trigger} type="button" className="hg-btn nvr-wheel-trigger hg-tabular" aria-label={label}
      aria-haspopup="dialog" aria-expanded={open} disabled={disabled}
      onClick={() => { setPending(value); setOpen(true); }}>{pad(value)}</button>
    {modal && (portal ? createPortal(modal, portal) : modal)}
  </>;
}

export function RecordingFilters({ value, onChange }: { value: RecordingFilter; onChange: (v: RecordingFilter) => void }) {
  const [mobile, setMobile] = useState(() => typeof window !== 'undefined' && window.innerWidth < 640);
  useEffect(() => {
    const update = () => setMobile(window.innerWidth < 640);
    window.addEventListener('resize', update);
    return () => window.removeEventListener('resize', update);
  }, []);
  const NumberPicker = mobile ? MobileNumberPicker : DesktopNumberPicker;
  const limits: Record<Field, [number, number]> = { year: [1970, Math.max(new Date().getFullYear(), value.year)],
    month: [1, 12], day: [1, daysInMonth(value.year, value.month)], hour: [0, 23], minute: [0, 59] };
  return <div className="nvr-archive-filters">{fields.map(([field, label]) => {
    const enabled = field === 'hour' ? value.useHour : field === 'minute' ? value.useMinute : true;
    return <div className="nvr-date-part" key={field}>
      {(field === 'hour' || field === 'minute') && <HyperGlassCheckbox className="nvr-date-check"
        label={'按' + (field === 'hour' ? '小时' : '分钟') + '筛选'}
        checked={enabled} disabled={field === 'minute' && !value.useHour} onChange={checked => onChange(field === 'hour'
          ? { ...value, useHour: checked, useMinute: checked && value.useMinute }
          : { ...value, useMinute: checked })} />}
      <div className="nvr-date-field"><NumberPicker label={label} value={value[field]} min={limits[field][0]} max={limits[field][1]} disabled={!enabled}
        onChange={n => { const next = { ...value, [field]: n }; next.day = Math.min(next.day, daysInMonth(next.year, next.month)); onChange(next); }} /></div>
      <span>{label}</span>
    </div>;
  })}</div>;
}
