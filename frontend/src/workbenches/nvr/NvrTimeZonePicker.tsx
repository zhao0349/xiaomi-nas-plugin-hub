import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { resolvePickerPortalTarget, useMobilePicker } from '../../components/AdaptivePicker';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';
import { MobilePickerSheet } from '../../components/MobilePickerSheet';
import {
  isTransientModalLayerTop,
  registerTransientModalLayer,
} from '../../components/useModalKeyboardFocus';
import { computeDesktopPopoverLayout } from '../../lib/pluginWorkbenches';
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
  const [flipUpward, setFlipUpward] = useState(false);
  const [portalTarget, setPortalTarget] = useState<Element | DocumentFragment | null>(null);
  const [inModalBackdrop, setInModalBackdrop] = useState(false);
  const [popoverStyle, setPopoverStyle] = useState<React.CSSProperties>({});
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

  useLayoutEffect(() => {
    if (!isMobile && desktopOpen) {
      searchInput.current?.focus({ preventScroll: true });
    }
  }, [desktopOpen, isMobile]);

  const closeDesktop = useCallback((restoreFocus = true) => {
    setDesktopOpen(false);
    if (restoreFocus) {
      trigger.current?.focus({ preventScroll: true });
    }
  }, []);

  useEffect(() => {
    if (!desktopOpen || isMobile) return;
    const unregister = registerTransientModalLayer(popoverLayerId);
    const root = (containerRef.current?.getRootNode?.() ??
      (typeof document !== 'undefined' ? document : null)) as Document | ShadowRoot | null;
    const isInside = (event: Event) => {
      const path = typeof event.composedPath === 'function' ? event.composedPath() : [];
      const container = containerRef.current;
      const popover = popoverRef.current;
      const hitContainer = Boolean(
        container && (path.includes(container) || (event.target instanceof Node && container.contains(event.target))),
      );
      const hitPopover = Boolean(
        popover && (path.includes(popover) || (event.target instanceof Node && popover.contains(event.target))),
      );
      return hitContainer || hitPopover;
    };
    const handleRootPointerDown = (event: Event) => {
      if (!isInside(event)) {
        closeDesktop(false);
      }
    };
    const handleHostDocPointerDown = (event: Event) => {
      const path = typeof event.composedPath === 'function' ? event.composedPath() : [];
      if (typeof ShadowRoot !== 'undefined' && root instanceof ShadowRoot && path.includes(root.host)) {
        return;
      }
      if (!isInside(event)) {
        closeDesktop(false);
      }
    };
    const handleCaptureKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && isTransientModalLayerTop(popoverLayerId)) {
        event.preventDefault();
        event.stopPropagation();
        closeDesktop(true);
      }
    };
    root?.addEventListener('pointerdown', handleRootPointerDown, true);
    const ownerDoc = typeof ShadowRoot !== 'undefined' && root instanceof ShadowRoot ? root.ownerDocument : null;
    ownerDoc?.addEventListener('pointerdown', handleHostDocPointerDown, true);
    if (typeof window !== 'undefined') {
      window.addEventListener('keydown', handleCaptureKeyDown, true);
    }
    return () => {
      unregister();
      root?.removeEventListener('pointerdown', handleRootPointerDown, true);
      ownerDoc?.removeEventListener('pointerdown', handleHostDocPointerDown, true);
      if (typeof window !== 'undefined') {
        window.removeEventListener('keydown', handleCaptureKeyDown, true);
      }
    };
  }, [closeDesktop, desktopOpen, isMobile, popoverLayerId]);

  useLayoutEffect(() => {
    if (!desktopOpen || isMobile) {
      setPortalTarget(null);
      setInModalBackdrop(false);
      setPopoverStyle({});
      return;
    }
    const triggerEl = trigger.current;
    const containerEl = containerRef.current;
    if (!triggerEl || !containerEl || typeof window === 'undefined') {
      return;
    }
    const modalBackdrop = containerEl.closest?.('.hg-modal-backdrop') as HTMLElement | null;
    const target = modalBackdrop ?? resolvePickerPortalTarget(containerEl);
    setPortalTarget(target);
    setInModalBackdrop(Boolean(modalBackdrop));

    const clipAncestors: HTMLElement[] = [];
    let cursor: Node | null = containerEl.parentNode;
    while (cursor) {
      if (cursor instanceof Element) {
        if (cursor !== document.documentElement && cursor !== document.body) {
          const style = getComputedStyle(cursor);
          if (style.overflowX !== 'visible' || style.overflowY !== 'visible') {
            clipAncestors.push(cursor as HTMLElement);
          }
        }
        cursor = cursor.parentNode;
      } else if (typeof ShadowRoot !== 'undefined' && cursor instanceof ShadowRoot) {
        cursor = cursor.host;
      } else {
        cursor = cursor.parentNode;
      }
    }

    const viewport = window.visualViewport;
    let seenOnscreen = false;
    const updatePosition = () => {
      const vpLeft = viewport?.offsetLeft ?? 0;
      const vpTop = viewport?.offsetTop ?? 0;
      const vpRight = vpLeft + (viewport?.width ?? window.innerWidth);
      const vpBottom = vpTop + (viewport?.height ?? window.innerHeight);

      let clipLeft = vpLeft;
      let clipTop = vpTop;
      let clipRight = vpRight;
      let clipBottom = vpBottom;

      let placeLeft = vpLeft;
      let placeTop = vpTop;
      let placeRight = vpRight;
      let placeBottom = vpBottom;

      for (const ancestor of clipAncestors) {
        const rect = ancestor.getBoundingClientRect();
        const style = getComputedStyle(ancestor);
        const sx = rect.width / ancestor.offsetWidth || 1;
        const sy = rect.height / ancestor.offsetHeight || 1;
        const innerLeft = rect.left + ancestor.clientLeft * sx;
        const innerRight = innerLeft + ancestor.clientWidth * sx;
        const innerTop = rect.top + ancestor.clientTop * sy;
        const innerBottom = innerTop + ancestor.clientHeight * sy;

        if (style.overflowX !== 'visible') {
          clipLeft = Math.max(clipLeft, innerLeft);
          clipRight = Math.min(clipRight, innerRight);
        }
        if (style.overflowY !== 'visible') {
          clipTop = Math.max(clipTop, innerTop);
          clipBottom = Math.min(clipBottom, innerBottom);
        }

        if (modalBackdrop && !modalBackdrop.contains(ancestor) && ancestor !== modalBackdrop) {
          if (style.overflowX !== 'visible') {
            placeLeft = Math.max(placeLeft, innerLeft);
            placeRight = Math.min(placeRight, innerRight);
          }
          if (style.overflowY !== 'visible') {
            placeTop = Math.max(placeTop, innerTop);
            placeBottom = Math.min(placeBottom, innerBottom);
          }
        }
      }

      if (!modalBackdrop) {
        const shellRoot =
          (containerEl.closest('.hg-app-shell') as ParentNode | null) ??
          (containerEl.getRootNode() instanceof ShadowRoot
            ? (containerEl.getRootNode() as ShadowRoot)
            : containerEl.ownerDocument);
        const topbars = shellRoot?.querySelectorAll<HTMLElement>('.hg-topbar') ?? [];
        const triggerRectPreview = triggerEl.getBoundingClientRect();
        for (const bar of topbars) {
          if (bar.contains(containerEl) || bar.closest('[hidden]') || bar.offsetHeight <= 0) {
            continue;
          }
          if (getComputedStyle(bar).position !== 'sticky') {
            continue;
          }
          const barRect = bar.getBoundingClientRect();
          if (
            barRect.bottom > clipTop &&
            barRect.top <= clipTop + 8 &&
            barRect.right > triggerRectPreview.left &&
            barRect.left < triggerRectPreview.right
          ) {
            clipTop = Math.max(clipTop, barRect.bottom);
            placeTop = Math.max(placeTop, barRect.bottom);
          }
        }
      }

      let containerCoords = {
        left: 0,
        top: 0,
        right: window.innerWidth,
        bottom: window.innerHeight,
        scaleX: 1,
        scaleY: 1,
      };
      if (modalBackdrop) {
        const mb = modalBackdrop.getBoundingClientRect();
        placeLeft = Math.max(placeLeft, mb.left);
        placeTop = Math.max(placeTop, mb.top);
        placeRight = Math.min(placeRight, mb.right);
        placeBottom = Math.min(placeBottom, mb.bottom);
        containerCoords = {
          left: mb.left,
          top: mb.top,
          right: mb.right,
          bottom: mb.bottom,
          scaleX: mb.width / modalBackdrop.offsetWidth || 1,
          scaleY: mb.height / modalBackdrop.offsetHeight || 1,
        };
      }

      const trigRect = triggerEl.getBoundingClientRect();
      const layout = computeDesktopPopoverLayout(
        {
          left: trigRect.left,
          top: trigRect.top,
          right: trigRect.right,
          bottom: trigRect.bottom,
          width: trigRect.width,
          height: trigRect.height,
        },
        { left: clipLeft, top: clipTop, right: clipRight, bottom: clipBottom },
        { left: placeLeft, top: placeTop, right: placeRight, bottom: placeBottom },
        {
          minWidth: 280,
          preferredMaxHeight: 288,
          container: containerCoords,
        },
      );

      if (layout.offscreen) {
        if (seenOnscreen) {
          setDesktopOpen(false);
          return;
        }
      } else {
        seenOnscreen = true;
      }

      setFlipUpward(layout.flipUpward);
      setPopoverStyle({
        left: `${layout.left}px`,
        width: `${layout.width}px`,
        top: layout.top !== null ? `${layout.top}px` : 'auto',
        bottom: layout.bottom !== null ? `${layout.bottom}px` : 'auto',
        maxHeight: `${layout.maxHeight}px`,
      });
    };

    updatePosition();
    const observer = new ResizeObserver(updatePosition);
    observer.observe(triggerEl);
    for (const ancestor of clipAncestors) {
      observer.observe(ancestor);
      ancestor.addEventListener('scroll', updatePosition, { passive: true });
    }
    window.addEventListener('scroll', updatePosition, { passive: true });
    window.addEventListener('resize', updatePosition);
    viewport?.addEventListener('resize', updatePosition);
    viewport?.addEventListener('scroll', updatePosition);
    return () => {
      observer.disconnect();
      for (const ancestor of clipAncestors) {
        ancestor.removeEventListener('scroll', updatePosition);
      }
      window.removeEventListener('scroll', updatePosition);
      window.removeEventListener('resize', updatePosition);
      viewport?.removeEventListener('resize', updatePosition);
      viewport?.removeEventListener('scroll', updatePosition);
    };
  }, [desktopOpen, isMobile]);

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

  const desktopPopover = !isMobile && desktopOpen ? (
    <div
      ref={popoverRef}
      style={popoverStyle}
      className={`hg-picker-popover is-portaled nvr-zone-picker${
        inModalBackdrop ? ' in-modal-backdrop' : ''
      }${flipUpward ? ' is-flipped-up' : ''}`}
      data-testid="nvr-time-zone-popover"
      onKeyDown={e => {
        if (e.key === 'Escape') {
          e.preventDefault();
          e.stopPropagation();
          closeDesktop(true);
        }
      }}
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
          className={`hg-btn nvr-zone-trigger${isExpanded ? ' is-open' : ''}`}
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
