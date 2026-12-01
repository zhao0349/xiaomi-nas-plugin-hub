import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react';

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

function NumberPicker({ label, value, min, max, disabled, onChange }: {
  label: string; value: number; min: number; max: number; disabled?: boolean; onChange: (v: number) => void;
}) {
  const id = useId();
  const [draft, setDraft] = useState(pad(value));
  const [open, setOpen] = useState(false);
  const [pending, setPending] = useState(value);
  const wheel = useRef<HTMLDivElement>(null);
  const wheelTrigger = useRef<HTMLButtonElement>(null);
  const options = Array.from({ length: max - min + 1 }, (_, i) => i + min);
  useEffect(() => { setDraft(pad(value)); }, [value]);
  useLayoutEffect(() => {
    if (open && wheel.current) {
      wheel.current.scrollTop = (value - min) * 40;
      wheel.current.focus();
    }
  }, [open, min, value]);
  const accept = (text: string) => {
    const num = Number(text);
    if (/^\d+$/.test(text) && num >= min && num <= max) {
      setDraft(pad(num));
      if (num !== value) onChange(num);
    } else setDraft(pad(value));
  };
  const close = () => { setOpen(false); wheelTrigger.current?.focus(); };
  return <div className="nvr-date-field">
    <input className="hg-text-input hg-tabular nvr-keyboard-field" aria-label={label} list={id}
      inputMode="numeric" autoComplete="off" value={draft} disabled={disabled}
      onChange={e => {
        setDraft(e.target.value);
        if ((e.nativeEvent as InputEvent).inputType === 'insertReplacementText') accept(e.target.value);
      }} onBlur={e => accept(e.target.value)}
      onKeyDown={e => { if (e.key === 'Enter') { e.preventDefault(); e.currentTarget.blur(); } }} />
    <datalist id={id}>{options.map(n => <option key={n} value={pad(n)} />)}</datalist>
    <button ref={wheelTrigger} type="button" className="hg-btn nvr-wheel-trigger hg-tabular" aria-label={label}
      aria-haspopup="dialog" disabled={disabled} onClick={() => { setPending(value); setOpen(true); }}>{pad(value)}</button>
    {open && <div className="nvr-wheel-overlay" onClick={close}>
      <section className="hg-dm-panel nvr-wheel-sheet" role="dialog" aria-modal="true" aria-label={'选择' + label}
        onClick={e => e.stopPropagation()} onKeyDown={e => { if (e.key === 'Escape') close(); }}>
        <div className="nvr-wheel-toolbar"><button className="hg-btn" onClick={close}>取消</button>
          <strong>选择{label}</strong><button className="hg-btn hg-btn-primary" onClick={() => {
            if (wheel.current) onChange(Math.min(max, Math.max(min, min + Math.round(wheel.current.scrollTop / 40))));
            close();
          }}>确定</button></div>
        <div className="nvr-wheel-frame"><div ref={wheel} className="nvr-number-wheel" role="listbox" aria-label={label} tabIndex={0}
          onScroll={e => setPending(min + Math.round(e.currentTarget.scrollTop / 40))}>
          {options.map(n => <button key={n} role="option" aria-selected={n === pending} tabIndex={-1}
            onClick={() => { if (wheel.current) wheel.current.scrollTop = (n - min) * 40; }}>{pad(n)}</button>)}
        </div></div>
      </section>
    </div>}
  </div>;
}

export function RecordingFilters({ value, onChange }: { value: RecordingFilter; onChange: (v: RecordingFilter) => void }) {
  const limits: Record<Field, [number, number]> = { year: [1970, Math.max(new Date().getFullYear(), value.year)],
    month: [1, 12], day: [1, daysInMonth(value.year, value.month)], hour: [0, 23], minute: [0, 59] };
  return <div className="nvr-archive-filters">{fields.map(([field, label]) => {
    const enabled = field === 'hour' ? value.useHour : field === 'minute' ? value.useMinute : true;
    return <div className="nvr-date-part" key={field}>
      {(field === 'hour' || field === 'minute') && <input type="checkbox" aria-label={'按' + (field === 'hour' ? '小时' : '分钟') + '筛选'}
        checked={enabled} disabled={field === 'minute' && !value.useHour} onChange={e => onChange(field === 'hour'
          ? { ...value, useHour: e.target.checked, useMinute: e.target.checked && value.useMinute }
          : { ...value, useMinute: e.target.checked })} />}
      <NumberPicker label={label} value={value[field]} min={limits[field][0]} max={limits[field][1]} disabled={!enabled}
        onChange={n => { const next = { ...value, [field]: n }; next.day = Math.min(next.day, daysInMonth(next.year, next.month)); onChange(next); }} />
      <span>{label}</span>
    </div>;
  })}</div>;
}
