import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type SyntheticEvent } from 'react';
import { createPortal } from 'react-dom';

import { usePickerPosition } from '../../components/usePickerPosition';
import { useMobilePicker } from '../../components/AdaptivePicker';
import { usePopoverPresence } from '../../components/AnimatedPopover';
import { MobilePickerSheet } from '../../components/MobilePickerSheet';
import { WheelColumn, WheelGroup } from '../../components/WheelPicker';
import { NvrDialogLayer, nvrDialogSurface, type NvrDialogSurface } from './NvrDialogLayer';
import { HyperGlassCheckbox } from '../../components/HyperGlassCheckbox';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';
import { isTransientModalLayerTop, registerTransientModalLayer } from '../../components/useModalKeyboardFocus';

export interface RecordingFilter {
  deviceYear: number;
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
  return { deviceYear: +parts.year, year: +parts.year, month: +parts.month, day: +parts.day, hour: +parts.hour, minute: +parts.minute,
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
  const { anchor, open, show: positionPicker, hide, flip, availableHeight, portalTarget, portalStyle } = usePickerPosition(224, true);
  const { rendered: popoverRendered, closing: popoverClosing, handleAnimationEnd } = usePopoverPresence(open && !disabled, list);
  const [highlight, setHighlight] = useState<number | null>(null);
  const valueRef = useRef(value);
  valueRef.current = value;
  const clamp = (n: number) => Math.max(min, Math.min(max, n));

  useEffect(() => { setDraft(pad(value)); }, [value]);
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
      const path = event.composedPath();
      if (path.includes(element) || (list.current && path.includes(list.current))) return;
      input.current?.blur();
      hide();
    };
    const root = element.getRootNode();
    root.addEventListener('pointerdown', dismissOutside, true);
    const outsideHost = (event: Event) => {
      if (root instanceof ShadowRoot && !event.composedPath().includes(root.host)) dismissOutside(event);
    };
    const handleCaptureEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && isTransientModalLayerTop(id)) {
        event.preventDefault();
        event.stopPropagation();
        setDraft(pad(valueRef.current));
        hide();
        setHighlight(null);
        input.current?.focus({ preventScroll: true });
      }
    };
    if (root instanceof ShadowRoot) root.ownerDocument.addEventListener('pointerdown', outsideHost, true);
    if (typeof window !== 'undefined') window.addEventListener('keydown', handleCaptureEscape, true);
    return () => {
      unregister();
      root.removeEventListener('pointerdown', dismissOutside, true);
      if (root instanceof ShadowRoot) root.ownerDocument.removeEventListener('pointerdown', outsideHost, true);
      if (typeof window !== 'undefined') window.removeEventListener('keydown', handleCaptureEscape, true);
    };
  }, [open, id, hide]);
  function show(event: SyntheticEvent) {
    setHighlight(null);
    positionPicker(event);
  }
  function commit(n: number) {
    setDraft(pad(n));
    hide();
    setHighlight(null);
    if (n !== value) onChange(n);
  }
  function typedValue() {
    const num = Number(draft);
    return /^\d+$/.test(draft) && num >= min && num <= max ? num : value;
  }

  const options = popoverRendered && <div ref={list} id={popoverClosing ? undefined : id}
    role={popoverClosing ? 'presentation' : 'listbox'}
    aria-label={popoverClosing ? undefined : '选择' + label}
    aria-hidden={popoverClosing ? 'true' : undefined}
    inert={popoverClosing || undefined}
    tabIndex={popoverClosing ? undefined : -1}
    style={{ ...(portalTarget && portalStyle), maxHeight: availableHeight }}
    className={'hg-picker-popover nvr-date-options' + (flip ? ' is-flipped-up' : '') + (popoverClosing ? ' is-closing' : '')}
    onMouseDown={popoverClosing ? undefined : e => e.preventDefault()}
    onAnimationEnd={handleAnimationEnd}>
    {Array.from({ length: max - min + 1 }, (_, i) => min + i).map(n =>
      <button type="button" role="option" id={id + '-' + n} key={n} tabIndex={-1} aria-selected={value === n}
        className={'hg-picker-option' + (value === n ? ' is-selected' : '') + (highlight === n ? ' is-highlighted' : '')}
        onClick={() => { commit(n); input.current?.focus(); }}>{pad(n)}</button>)}
  </div>;
  return <div ref={anchor} className="nvr-date-combo" onBlur={e => {
    if (!e.currentTarget.contains(e.relatedTarget) && !list.current?.contains(e.relatedTarget)) {
      commit(typedValue());
    }
  }}>
    <input ref={input} className="hg-text-input hg-tabular-nums nvr-keyboard-field" aria-label={label}
      role="combobox" aria-autocomplete="none" aria-expanded={open} aria-controls={open ? id : undefined}
      aria-activedescendant={open ? id + '-' + (highlight ?? value) : undefined}
      inputMode="numeric" autoComplete="off" value={draft} disabled={disabled}
      onFocus={e => e.currentTarget.select()} onClick={e => { if (!open) show(e); }}
      onChange={e => { setDraft(e.target.value); setHighlight(null); }}
      onKeyDown={e => {
        if (e.key === 'Escape') {
          if (open) { e.preventDefault(); e.stopPropagation(); }
          setDraft(pad(value)); hide(); setHighlight(null);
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
        input.current?.focus(); if (open) hide(); else show(e);
      }}><HyperGlassIcon name="chevron-down" size={14} /></button>
    {portalTarget ? createPortal(options, portalTarget) : options}
  </div>;
}

interface NumberPickerProps {
  label: string; value: number; min: number; max: number; disabled?: boolean; onChange: (v: number) => void;
}

function MobileNumberPicker(props: NumberPickerProps) {
  const { label, value, min, max, disabled, onChange } = props;
  const id = useId();
  const [surface, setSurface] = useState<NvrDialogSurface | null>(null);
  const [sheetOpen, setSheetOpen] = useState(false);
  const [pending, setPending] = useState(value);
  const trigger = useRef<HTMLButtonElement>(null);

  const options = useMemo(
    () =>
      Array.from({ length: max - min + 1 }, (_, i) => {
        const n = min + i;
        return { value: String(n), label: pad(n) };
      }),
    [min, max],
  );

  useEffect(() => {
    if (disabled) {
      setSheetOpen(false);
    }
  }, [disabled]);

  const confirmPending = () => {
    onChange(pending);
    setSheetOpen(false);
  };

  return (
    <>
      <button
        ref={trigger}
        type="button"
        className={`hg-picker-trigger nvr-wheel-trigger hg-tabular-nums${sheetOpen && surface !== null ? ' is-open' : ''}`}
        aria-label={label}
        aria-haspopup="dialog"
        aria-expanded={sheetOpen && surface !== null}
        disabled={disabled}
        onClick={(e) => {
          setPending(value);
          setSurface(nvrDialogSurface(e));
          setSheetOpen(true);
        }}
      >
        <span>{pad(value)}</span>
        <HyperGlassIcon name="chevron-down" size={14} className="nvr-wheel-chevron" />
      </button>
      <MobilePickerSheet
        isOpen={sheetOpen && surface !== null && !disabled}
        title={'选择' + label}
        portalOriginRef={trigger}
        triggerRef={trigger}
        layerId={id}
        mobileLayer={(sheet) => (surface ? <NvrDialogLayer surface={surface} sheet>{sheet}</NvrDialogLayer> : null)}
        onCancel={() => setSheetOpen(false)}
        onConfirm={confirmPending}
        onAfterClose={() => setSurface(null)}
      >
        <WheelGroup>
          <WheelColumn
            options={options}
            value={String(pending)}
            onChange={(next) => setPending(Number(next))}
            ariaLabel={label}
            autoFocus
            tabularNums
            onConfirmKey={() => {
              confirmPending();
              trigger.current?.focus({ preventScroll: true });
            }}
          />
        </WheelGroup>
      </MobilePickerSheet>
    </>
  );
}

export function useNvrNumberPicker() {
  return useMobilePicker() ? MobileNumberPicker : DesktopNumberPicker;
}

export function RecordingFilters({ value, onChange, dateOnly = false }: {
  value: RecordingFilter; onChange: (v: RecordingFilter) => void; dateOnly?: boolean;
}) {
  const NumberPicker = useNvrNumberPicker();
  const limits: Record<Field, [number, number]> = { year: [1970, value.deviceYear],
    month: [1, 12], day: [1, daysInMonth(value.year, value.month)], hour: [0, 23], minute: [0, 59] };
  const visibleFields = dateOnly ? fields.slice(0, 3) : fields;
  return <div className="nvr-archive-filters">{visibleFields.map(([field, label]) => {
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
