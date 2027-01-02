import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useMobilePicker } from '../../components/AdaptivePicker';
import { usePopoverPresence } from '../../components/AnimatedPopover';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';
import { MobilePickerSheet } from '../../components/MobilePickerSheet';
import { useDesktopPopover } from '../../components/useDesktopPopover';
import { workbenchApiGet, type WorkbenchRuntimeContext } from '../../lib/workbenchClient';
import { NvrDialogLayer, nvrDialogSurface, type NvrDialogSurface } from './NvrDialogLayer';

function zoneOffset(zone: string) {
  if (!zone) return '';
  try {
    const name = new Intl.DateTimeFormat('en', {
      timeZone: zone,
      timeZoneName: 'longOffset' as Intl.DateTimeFormatOptions['timeZoneName'],
    }).formatToParts().find(p => p.type === 'timeZoneName')?.value;
    return name === 'GMT' ? 'UTC+00:00' : name?.replace(/^GMT/, 'UTC') ?? '';
  } catch { return ''; }
}

export function NvrTimeZonePicker({ value, onChange, ctx }: {
  value: string; onChange: (zone: string) => void; ctx: WorkbenchRuntimeContext | null;
}) {
  const isMobile = useMobilePicker();
  const pickerId = useId();
  const sheetLayerId = `nvr-tz-sheet-${pickerId}`;
  const popoverLayerId = `nvr-tz-popover-${pickerId}`;
  const [zones, setZones] = useState<string[]>([]);
  const [error, setError] = useState('');
  const [attempt, setAttempt] = useState(0);
  const [desktopOpen, setDesktopOpen] = useState(false);
  const [mobileOpen, setMobileOpen] = useState(false);
  const [surface, setSurface] = useState<NvrDialogSurface | null>(null);
  const [draftZone, setDraftZone] = useState(value);
  const [search, setSearch] = useState('');
  const [pendingIndex, setHighlight] = useState<number | null>(null);
  const containerRef = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const popoverRef = useRef<HTMLDivElement>(null);
  const searchInput = useRef<HTMLInputElement>(null);
  const list = useRef<HTMLDivElement>(null);

  const offsets = useMemo(() => new Map(zones.map(zone => [zone, zoneOffset(zone)])), [zones]);
  const query = search.trim().toLowerCase();
  const parts = /^(?:utc|gmt)?([+-])(\d{1,2})(?::?(\d{2}))?$/.exec(query);
  const offsetQuery = parts && 'UTC' + parts[1] + parts[2].padStart(2, '0') + (parts[3] ? ':' + parts[3] : '');
  const matches = zones.filter(zone => offsetQuery ? offsets.get(zone)?.startsWith(offsetQuery)
    : zone.toLowerCase().includes(query) || offsets.get(zone)?.toLowerCase().includes(query));
  const activeValue = isMobile ? draftZone : value;
  const highlight = pendingIndex ?? Math.max(0, matches.indexOf(activeValue));

  useEffect(() => {
    if (isMobile) {
      setDesktopOpen(false);
    } else {
      setMobileOpen(false);
      setSurface(null);
    }
  }, [isMobile]);

  const closeDesktop = useCallback((restoreFocus = true) => {
    setDesktopOpen(false);
    if (restoreFocus) {
      trigger.current?.focus({ preventScroll: true });
    }
  }, []);

  const {
    rendered: desktopRendered,
    closing: desktopClosing,
    handleAnimationEnd: handlePopoverAnimationEnd,
  } = usePopoverPresence(!isMobile && desktopOpen, popoverRef);

  const { portalTarget, inModalBackdrop, flipUpward, popoverStyle } = useDesktopPopover({
    open: desktopOpen && !isMobile,
    present: desktopRendered,
    layerId: popoverLayerId,
    containerRef,
    triggerRef: trigger,
    popoverRef,
    minWidth: 280,
    preferredMaxHeight: 288,
    outsideEvent: 'pointerdown',
    onOutsideDismiss: () => closeDesktop(false),
    onEscapeDismiss: () => closeDesktop(true),
    onOffscreenDismiss: () => setDesktopOpen(false),
  });

  useLayoutEffect(() => {
    if (desktopOpen && !isMobile && portalTarget) {
      searchInput.current?.focus({ preventScroll: true });
    }
  }, [desktopOpen, isMobile, portalTarget]);

  useEffect(() => {
    if (!ctx) return;
    const request = new AbortController();
    setError('');
    void workbenchApiGet<{ timeZones: string[] }>(ctx, '/api/storage/time-zones', { signal: request.signal }).then(r => {
      if (request.signal.aborted) return;
      if (r.ok && r.data) setZones(r.data.timeZones);
      else setError(r.error || '读取录像时区列表失败');
    });
    return () => request.abort();
  }, [ctx, attempt]);

  useLayoutEffect(() => {
    const box = list.current;
    if ((!desktopOpen && !mobileOpen) || !box) return;
    const item = box.children[highlight] as HTMLElement | undefined;
    if (item && item.offsetTop < box.scrollTop) box.scrollTop = item.offsetTop;
    else if (item && item.offsetTop + item.offsetHeight > box.scrollTop + box.clientHeight)
      box.scrollTop = item.offsetTop + item.offsetHeight - box.clientHeight;
  }, [highlight, desktopOpen, mobileOpen, popoverStyle, matches.length, search]);

  function choose(zone: string) {
    onChange(zone);
    closeDesktop(true);
  }

  const currentOffset = zoneOffset(value);
  const triggerText = value ? `${value}${currentOffset ? ` ${currentOffset}` : ''}` : '正在读取…';
  const isExpanded = isMobile ? mobileOpen && surface !== null : desktopOpen;

  const renderSearchAndList = (mobileMode: boolean) => (
    <>
      <input
        ref={searchInput}
        type="search"
        id="nvr-time-zone-search"
        className="hg-text-input"
        role="combobox"
        aria-label="搜索录像时区"
        placeholder="搜索时区或偏移，例如 UTC+8"
        autoComplete="off"
        aria-expanded="true"
        aria-controls="nvr-time-zone-options"
        aria-activedescendant={matches[highlight] ? 'nvr-zone-' + highlight : undefined}
        value={search}
        onChange={e => {
          setSearch(e.target.value);
          setHighlight(0);
        }}
        onKeyDown={e => {
          if (e.key === 'Enter') {
            e.preventDefault();
            if (matches[highlight]) {
              if (mobileMode) setDraftZone(matches[highlight]);
              else choose(matches[highlight]);
            }
          } else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
            e.preventDefault();
            setHighlight(Math.max(0, Math.min(matches.length - 1, highlight + (e.key === 'ArrowDown' ? 1 : -1))));
          }
        }}
      />
      <div
        ref={list}
        id="nvr-time-zone-options"
        role="listbox"
        aria-label="录像时区"
        className="nvr-zone-list"
      >
        {matches.map((zone, i) => {
          const isSelected = zone === activeValue;
          return (
            <button
              type="button"
              role="option"
              id={'nvr-zone-' + i}
              key={zone}
              tabIndex={mobileMode ? 0 : -1}
              className={
                'hg-picker-option' +
                (isSelected ? ' is-selected' : '') +
                (!mobileMode && i === highlight ? ' is-highlighted' : '')
              }
              aria-selected={isSelected}
              onMouseDown={mobileMode ? undefined : (e => e.preventDefault())}
              onClick={() => {
                if (mobileMode) {
                  setDraftZone(zone);
                  setHighlight(i);
                } else {
                  choose(zone);
                }
              }}
            >
              <span className="nvr-zone-name">{zone}</span>
              <span className="nvr-zone-offset">{offsets.get(zone)}</span>
            </button>
          );
        })}
      </div>
      {error ? (
        <div role="alert" className="hg-nvr-banner is-error">
          <span>{error}</span>
          <button type="button" className="hg-btn hg-btn-sm" onClick={() => setAttempt(n => n + 1)}>
            重试
          </button>
        </div>
      ) : (
        !matches.length && (
          <p className="hg-field-hint">{zones.length ? '没有匹配的时区' : '正在读取时区…'}</p>
        )
      )}
    </>
  );

  const desktopPopover = !isMobile && desktopRendered ? (
    <div
      ref={popoverRef}
      style={popoverStyle}
      className={`hg-picker-popover is-portaled nvr-zone-picker${
        inModalBackdrop ? ' in-modal-backdrop' : ''
      }${flipUpward ? ' is-flipped-up' : ''}${desktopClosing ? ' is-closing' : ''}`}
      aria-hidden={desktopClosing ? 'true' : undefined}
      inert={desktopClosing || undefined}
      data-testid="nvr-time-zone-popover"
      onKeyDown={
        desktopClosing
          ? undefined
          : (e) => {
              if (e.key === 'Escape') {
                e.preventDefault();
                e.stopPropagation();
                closeDesktop(true);
              }
            }
      }
      onAnimationEnd={handlePopoverAnimationEnd}
    >
      {renderSearchAndList(false)}
    </div>
  ) : null;

  return (
    <div
      ref={containerRef}
      className="nvr-time-zone"
      onBlur={e => {
        if (
          !isMobile &&
          e.relatedTarget &&
          !e.currentTarget.contains(e.relatedTarget) &&
          !popoverRef.current?.contains(e.relatedTarget)
        ) {
          closeDesktop(false);
        }
      }}
    >
      <label className="hg-field-label" htmlFor="nvr-device-time-zone">录像时区</label>
      <div className="nvr-zone-anchor">
        <button
          type="button"
          ref={trigger}
          id="nvr-device-time-zone"
          className={`hg-picker-trigger nvr-zone-trigger${isExpanded ? ' is-open' : ''}`}
          title={triggerText}
          aria-haspopup={isMobile ? 'dialog' : 'listbox'}
          aria-expanded={isExpanded}
          aria-controls={!isMobile && desktopOpen ? 'nvr-time-zone-options' : undefined}
          data-testid="nvr-time-zone-trigger"
          onClick={e => {
            if (isMobile) {
              setSearch('');
              setHighlight(null);
              setDraftZone(value);
              setSurface(nvrDialogSurface(e));
              setMobileOpen(true);
              return;
            }
            if (desktopOpen) {
              closeDesktop(true);
              return;
            }
            setSearch('');
            setHighlight(null);
            setDesktopOpen(true);
          }}
        >
          <span className="nvr-zone-trigger-label">{triggerText}</span>
          <HyperGlassIcon name="chevron-down" size={15} className="hg-picker-chevron" />
        </button>

        {desktopPopover
          ? portalTarget
            ? createPortal(desktopPopover, portalTarget)
            : desktopPopover
          : null}

        {isMobile ? (
          <MobilePickerSheet
            isOpen={mobileOpen && surface !== null}
            title="选择录像时区"
            portalOriginRef={trigger}
            triggerRef={trigger}
            layerId={sheetLayerId}
            testId="nvr-time-zone"
            mobileLayer={sheet => (surface ? <NvrDialogLayer surface={surface} sheet>{sheet}</NvrDialogLayer> : null)}
            onCancel={() => setMobileOpen(false)}
            onConfirm={() => {
              if (draftZone) onChange(draftZone);
              setMobileOpen(false);
            }}
            onAfterClose={() => setSurface(null)}
          >
            <div className="nvr-zone-sheet-body">
              {renderSearchAndList(true)}
            </div>
          </MobilePickerSheet>
        ) : null}
      </div>
    </div>
  );
}
