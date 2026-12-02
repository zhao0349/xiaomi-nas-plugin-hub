import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';
import { workbenchApiGet, type WorkbenchRuntimeContext } from '../../lib/workbenchClient';
import { usePickerPosition } from '../../components/usePickerPosition';

function demoZones() {
  const intl = Intl as typeof Intl & { supportedValuesOf?: (key: 'timeZone') => string[] };
  const fixed = Array.from({ length: 27 }, (_, i) => i - 14)
    .map(n => n === 0 ? 'Etc/GMT' : 'Etc/GMT' + (n > 0 ? '+' : '') + n);
  return [...new Set([...(intl.supportedValuesOf?.('timeZone') ?? ['Asia/Shanghai', 'Europe/London', 'America/New_York']),
    'UTC', 'Etc/UTC', ...fixed])].sort();
}

function zoneOffset(zone: string) {
  if (!zone) return '';
  try {
    const name = new Intl.DateTimeFormat('en', {
      timeZone: zone, timeZoneName: 'longOffset' as Intl.DateTimeFormatOptions['timeZoneName'],
    }).formatToParts().find(p => p.type === 'timeZoneName')?.value;
    return name === 'GMT' ? 'UTC+00:00' : name?.replace(/^GMT/, 'UTC') ?? '';
  } catch { return ''; }
}

export function NvrTimeZonePicker({ value, onChange, demo, ctx }: {
  value: string; onChange: (zone: string) => void; demo: boolean; ctx: WorkbenchRuntimeContext | null;
}) {
  const [zones, setZones] = useState<string[]>([]);
  const [error, setError] = useState('');
  const [attempt, setAttempt] = useState(0);
  const { anchor, open, show, hide, flip, availableHeight } = usePickerPosition(288);
  const [search, setSearch] = useState('');
  const [pendingIndex, setHighlight] = useState<number | null>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const searchInput = useRef<HTMLInputElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const offsets = useMemo(() => new Map(zones.map(zone => [zone, zoneOffset(zone)])), [zones]);
  const query = search.trim().toLowerCase();
  const parts = /^(?:utc|gmt)?([+-])(\d{1,2})(?::?(\d{2}))?$/.exec(query);
  const offsetQuery = parts && 'UTC' + parts[1] + parts[2].padStart(2, '0') + (parts[3] ? ':' + parts[3] : '');
  const matches = zones.filter(zone => offsetQuery ? offsets.get(zone)?.startsWith(offsetQuery)
    : zone.toLowerCase().includes(query) || offsets.get(zone)?.toLowerCase().includes(query));
  const highlight = pendingIndex ?? Math.max(0, matches.indexOf(value));

  useLayoutEffect(() => {
    if (open) searchInput.current?.focus({ preventScroll: true });
  }, [open]);
  useEffect(() => {
    const element = anchor.current;
    if (!open || !element) return;
    const root = element.getRootNode();
    const outside = (event: Event) => {
      if (!event.composedPath().includes(element)) hide();
    };
    const outsideHost = (event: Event) => {
      if (root instanceof ShadowRoot && !event.composedPath().includes(root.host)) hide();
    };
    root.addEventListener('pointerdown', outside, true);
    if (root instanceof ShadowRoot) root.ownerDocument.addEventListener('pointerdown', outsideHost, true);
    return () => {
      root.removeEventListener('pointerdown', outside, true);
      if (root instanceof ShadowRoot) root.ownerDocument.removeEventListener('pointerdown', outsideHost, true);
    };
  }, [anchor, hide, open]);
  useEffect(() => {
    if (demo) { setZones(demoZones()); return; }
    if (!ctx) return;
    const request = new AbortController();
    setError('');
    void workbenchApiGet<{ timeZones: string[] }>(ctx, '/api/storage/time-zones', { signal: request.signal }).then(r => {
      if (request.signal.aborted) return;
      if (r.ok && r.data) setZones(r.data.timeZones);
      else setError(r.error || '读取录像时区列表失败');
    });
    return () => request.abort();
  }, [ctx, demo, attempt]);
  useLayoutEffect(() => {
    if (open && list.current) {
      const box = list.current;
      const item = box.children[highlight] as HTMLElement | undefined;
      if (item && item.offsetTop < box.scrollTop) box.scrollTop = item.offsetTop;
      else if (item && item.offsetTop + item.offsetHeight > box.scrollTop + box.clientHeight)
        box.scrollTop = item.offsetTop + item.offsetHeight - box.clientHeight;
    }
  }, [highlight, open, availableHeight, matches.length, search]);

  function close() { hide(); trigger.current?.focus({ preventScroll: true }); }
  function choose(zone: string) { onChange(zone); close(); }
  return <div className="nvr-time-zone" onBlur={e => {
    if (e.relatedTarget && !e.currentTarget.contains(e.relatedTarget)) hide();
  }}>
    <label className="hg-field-label" htmlFor="nvr-device-time-zone">录像时区</label>
    <div ref={anchor} className="nvr-zone-anchor">
      <button type="button" ref={trigger} id="nvr-device-time-zone" className="hg-btn nvr-zone-trigger"
        aria-haspopup="listbox" aria-expanded={open} aria-controls={open ? 'nvr-time-zone-options' : undefined} onClick={e => {
          if (open) { close(); return; }
          setSearch(''); setHighlight(null); show(e);
        }}>
        <span>{value || '正在读取…'} {zoneOffset(value)}</span><HyperGlassIcon name="chevron-down" size={15} />
      </button>
      {open && <div className={'hg-picker-popover nvr-zone-picker' + (flip ? ' is-flipped-up' : '')}
        style={{ maxHeight: availableHeight }} onKeyDown={e => {
          if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(); }
        }}>
        <input ref={searchInput} type="search" id="nvr-time-zone-search" className="hg-text-input" role="combobox"
          aria-label="搜索录像时区" placeholder="搜索时区或偏移，例如 UTC+8" autoComplete="off"
          aria-expanded="true" aria-controls="nvr-time-zone-options"
          aria-activedescendant={matches[highlight] ? 'nvr-zone-' + highlight : undefined}
          value={search} onChange={e => { setSearch(e.target.value); setHighlight(0); }} onKeyDown={e => {
            if (e.key === 'Enter') { e.preventDefault(); if (matches[highlight]) choose(matches[highlight]); }
            else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
              e.preventDefault();
              setHighlight(Math.max(0, Math.min(matches.length - 1, highlight + (e.key === 'ArrowDown' ? 1 : -1))));
            }
          }} />
        <div ref={list} id="nvr-time-zone-options" role="listbox" aria-label="录像时区" className="nvr-zone-list">
          {matches.map((zone, i) => <button type="button" role="option" id={'nvr-zone-' + i} key={zone} tabIndex={-1}
            className={'hg-picker-option' + (i === highlight ? ' is-highlighted' : '')} aria-selected={zone === value}
            onMouseDown={e => e.preventDefault()} onClick={() => choose(zone)}>
            <span>{zone}</span><span className="nvr-zone-offset">{offsets.get(zone)}</span>
          </button>)}
        </div>
        {error ? <div role="alert" className="hg-nvr-banner is-error">{error}
          <button type="button" className="hg-btn hg-btn-sm" onClick={() => setAttempt(n => n + 1)}>重试</button></div>
          : !matches.length && <p className="hg-field-hint">{zones.length ? '没有匹配的时区' : '正在读取时区…'}</p>}
      </div>}
    </div>
  </div>;
}
