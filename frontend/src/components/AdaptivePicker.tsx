import React, { useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  type AdaptivePickerOption,
  cancelMobilePickerDraft,
  computeDesktopPopoverLayout,
  confirmMobilePickerDraft,
  openMobilePickerDraft,
  stepWheelIndex,
  updateMobilePickerDraft,
} from '../lib/pluginWorkbenches';
import { HyperGlassIcon } from './HyperGlassIcon';
import {
  MobilePickerSheet,
  resolvePickerPortalTarget,
  type PortalOriginLike,
} from './MobilePickerSheet';
import { WheelColumn, WheelGroup } from './WheelPicker';
import { isTransientModalLayerTop, registerTransientModalLayer } from './useModalKeyboardFocus';

export { resolvePickerPortalTarget, type PortalOriginLike };

export interface AdaptivePickerProps<T extends string = string> {
  id?: string;
  label?: string;
  sheetTitle: string;
  variant: 'wheel' | 'dual-line';
  options: readonly AdaptivePickerOption<T>[];
  value: T;
  onChange: (nextValue: T) => void;
  disabled?: boolean;
  className?: string;
  testId?: string;
  triggerLabel?: React.ReactNode;
  ariaLabel?: string;
  optionAccessory?: (value: T, selectMobileDraft?: () => void) => React.ReactNode;
  onOpen?: (event: React.SyntheticEvent<HTMLButtonElement>, mobile: boolean) => void;
  onClose?: () => void;
  mobileLayer?: (sheet: React.ReactNode) => React.ReactNode;
  desktopPosition?: { open: boolean; flip: boolean; availableHeight: number };
}

export function useMobilePicker(): boolean {
  const query = '(max-width: 639px), (pointer: coarse)';
  const [isMobile, setIsMobile] = useState(() =>
    typeof window !== 'undefined' && window.matchMedia(query).matches);

  useEffect(() => {
    const media = window.matchMedia(query);
    const update = () => setIsMobile(media.matches);
    update();
    media.addEventListener('change', update);
    return () => media.removeEventListener('change', update);
  }, []);

  return isMobile;
}

export function AdaptivePicker<T extends string = string>({
  id,
  label,
  sheetTitle,
  variant,
  options,
  value,
  onChange,
  disabled = false,
  className = '',
  testId,
  optionAccessory,
  triggerLabel,
  ariaLabel,
  onOpen,
  onClose,
  mobileLayer,
  desktopPosition,
}: AdaptivePickerProps<T>): React.ReactElement {
  const generatedId = useId();
  const triggerId = id ?? `hg-picker-${generatedId}`;
  const isMobile = useMobilePicker();

  const containerRef = useRef<HTMLDivElement | null>(null);
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const popoverRef = useRef<HTMLDivElement | null>(null);

  const [desktopOpen, setDesktopOpen] = useState(false);
  const [flipUpward, setFlipUpward] = useState(false);
  const [popoverPortalTarget, setPopoverPortalTarget] = useState<Element | DocumentFragment | null>(null);
  const [inModalBackdrop, setInModalBackdrop] = useState(false);
  const [popoverStyle, setPopoverStyle] = useState<React.CSSProperties>({});
  const [mobileSheetMounted, setMobileSheetMounted] = useState(false);
  const [highlightedIndex, setHighlightedIndex] = useState<number>(() =>
    Math.max(
      0,
      options.findIndex((item) => item.value === value),
    ),
  );

  const [mobileDraft, setMobileDraft] = useState(() => ({
    isOpen: false,
    committedValue: value,
    draftValue: value,
  }));
  const lastOpenDraftRef = useRef(mobileDraft.draftValue);
  if (mobileDraft.isOpen) {
    lastOpenDraftRef.current = mobileDraft.draftValue;
  }
  const visibleMobileDraftValue = mobileDraft.isOpen ? mobileDraft.draftValue : lastOpenDraftRef.current;

  useEffect(() => {
    setMobileDraft((prev) => ({
      ...prev,
      committedValue: value,
      draftValue: prev.isOpen ? prev.draftValue : value,
    }));
    const idx = options.findIndex((item) => item.value === value);
    if (idx >= 0) {
      setHighlightedIndex(idx);
    }
  }, [value, options]);

  useEffect(() => {
    if (isMobile) {
      setDesktopOpen(false);
    } else {
      setMobileDraft((prev) => (prev.isOpen ? cancelMobilePickerDraft(prev) : prev));
      setMobileSheetMounted(false);
    }
  }, [isMobile]);

  // Close desktop popover on outside click (ShadowRoot & Portal safe) and capture Escape before parent modals
  useEffect(() => {
    if (!desktopOpen || isMobile) {
      return;
    }
    const popoverLayerId = `picker-popover-${triggerId}`;
    const unregisterPopoverLayer = registerTransientModalLayer(popoverLayerId);
    const rootNode = (containerRef.current?.getRootNode?.() ??
      (typeof document !== 'undefined' ? document : null)) as Document | ShadowRoot | null;
    const isInsidePicker = (event: Event) => {
      const path = typeof event.composedPath === 'function' ? event.composedPath() : [];
      const container = containerRef.current;
      const popover = popoverRef.current;
      const hitContainer = Boolean(
        container &&
          (path.includes(container) || (event.target instanceof Node && container.contains(event.target))),
      );
      const hitPopover = Boolean(
        popover &&
          (path.includes(popover) || (event.target instanceof Node && popover.contains(event.target))),
      );
      return hitContainer || hitPopover;
    };
    const handleRootMouseDown = (event: Event) => {
      if (!isInsidePicker(event)) {
        setDesktopOpen(false);
      }
    };
    const handleHostDocMouseDown = (event: Event) => {
      const path = typeof event.composedPath === 'function' ? event.composedPath() : [];
      if (typeof ShadowRoot !== 'undefined' && rootNode instanceof ShadowRoot && path.includes(rootNode.host)) {
        return;
      }
      if (!isInsidePicker(event)) {
        setDesktopOpen(false);
      }
    };
    const handleCaptureKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && isTransientModalLayerTop(popoverLayerId)) {
        event.preventDefault();
        event.stopPropagation();
        setDesktopOpen(false);
        triggerRef.current?.focus();
      }
    };
    rootNode?.addEventListener('mousedown', handleRootMouseDown, true);
    const ownerDoc =
      typeof ShadowRoot !== 'undefined' && rootNode instanceof ShadowRoot ? rootNode.ownerDocument : null;
    ownerDoc?.addEventListener('mousedown', handleHostDocMouseDown, true);
    if (typeof window !== 'undefined') {
      window.addEventListener('keydown', handleCaptureKeyDown, true);
    }
    return () => {
      unregisterPopoverLayer();
      rootNode?.removeEventListener('mousedown', handleRootMouseDown, true);
      ownerDoc?.removeEventListener('mousedown', handleHostDocMouseDown, true);
      if (typeof window !== 'undefined') {
        window.removeEventListener('keydown', handleCaptureKeyDown, true);
      }
    };
  }, [desktopOpen, isMobile, triggerId]);

  const desktopAvailableCap = desktopPosition?.availableHeight;
  const hasOptionAccessory = Boolean(optionAccessory);
  useLayoutEffect(() => {
    if (!desktopOpen || isMobile) {
      setPopoverPortalTarget(null);
      setInModalBackdrop(false);
      setPopoverStyle({});
      return;
    }
    const triggerEl = triggerRef.current;
    const containerEl = containerRef.current;
    if (!triggerEl || !containerEl || typeof window === 'undefined') {
      return;
    }
    const modalBackdrop = containerEl.closest?.('.hg-modal-backdrop') as HTMLElement | null;
    const portalTarget = modalBackdrop ?? resolvePickerPortalTarget(containerEl);
    setPopoverPortalTarget(portalTarget);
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
          minWidth: hasOptionAccessory ? 0 : 240,
          preferredMaxHeight: 290,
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

      const cappedHeight =
        typeof desktopAvailableCap === 'number' && Number.isFinite(desktopAvailableCap)
          ? Math.max(0, Math.min(layout.maxHeight, desktopAvailableCap))
          : layout.maxHeight;

      setFlipUpward(layout.flipUpward);
      setPopoverStyle({
        left: `${layout.left}px`,
        width: `${layout.width}px`,
        top: layout.top !== null ? `${layout.top}px` : 'auto',
        bottom: layout.bottom !== null ? `${layout.bottom}px` : 'auto',
        maxHeight: `${cappedHeight}px`,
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
  }, [desktopAvailableCap, desktopOpen, hasOptionAccessory, isMobile]);

  const selectedOption = useMemo(
    () => options.find((item) => item.value === value) ?? options[0],
    [options, value],
  );

  const wheelOptions = useMemo(
    () => options.map((option) => ({ value: option.value, label: option.label })),
    [options],
  );

  const isOpen = desktopOpen || mobileDraft.isOpen || (isMobile && mobileSheetMounted);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  const wasOpenRef = useRef(false);
  useEffect(() => {
    if (desktopOpen && desktopPosition?.open === false) {
      const popoverEl = popoverRef.current;
      const rootNode = (popoverEl?.getRootNode?.() ??
        containerRef.current?.getRootNode?.() ??
        (typeof document !== 'undefined' ? document : null)) as Document | ShadowRoot | null;
      const activeEl =
        ((rootNode && 'activeElement' in rootNode ? rootNode.activeElement : null) ??
          (typeof document !== 'undefined' ? document.activeElement : null)) as Element | null;
      const focusInsidePopover = Boolean(popoverEl && activeEl && popoverEl.contains(activeEl));
      setDesktopOpen(false);
      if (focusInsidePopover) {
        triggerRef.current?.focus({ preventScroll: true });
      }
    }
  }, [desktopOpen, desktopPosition?.open]);
  useEffect(() => {
    if (wasOpenRef.current && !isOpen) {
      onCloseRef.current?.();
    }
    wasOpenRef.current = isOpen;
  }, [isOpen]);

  const handleTriggerClick = (event: React.MouseEvent<HTMLButtonElement>) => {
    if (disabled) {
      return;
    }
    if (isMobile) {
      onOpen?.(event, true);
      setMobileSheetMounted(true);
      setMobileDraft(openMobilePickerDraft(value));
      return;
    }
    if (!desktopOpen) {
      onOpen?.(event, false);
    }
    setDesktopOpen((prev) => !prev);
  };

  const handleDesktopKeyDown = (event: React.KeyboardEvent<HTMLButtonElement>) => {
    if (disabled) {
      return;
    }
    if (isMobile) {
      return;
    }
    if (!desktopOpen) {
      if (event.key === 'ArrowDown' || event.key === 'ArrowUp' || event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        onOpen?.(event, false);
        setDesktopOpen(true);
      }
      return;
    }
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      setDesktopOpen(false);
      triggerRef.current?.focus();
    } else if (event.key === 'Tab' && !event.shiftKey && hasOptionAccessory && popoverRef.current) {
      const firstControl = popoverRef.current.querySelector<HTMLElement>(
        'button:not([disabled]), [tabindex]:not([tabindex="-1"])',
      );
      if (firstControl) {
        event.preventDefault();
        firstControl.focus();
      }
    } else if (event.key === 'ArrowDown') {
      event.preventDefault();
      setHighlightedIndex((prev) => stepWheelIndex(options.length, prev, 1));
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      setHighlightedIndex((prev) => stepWheelIndex(options.length, prev, -1));
    } else if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      const target = options[highlightedIndex];
      if (target) {
        onChange(target.value);
        setDesktopOpen(false);
        triggerRef.current?.focus();
      }
    }
  };

  const handleMobileCancel = () => {
    setMobileDraft((prev) => cancelMobilePickerDraft(prev));
  };

  const handleMobileConfirm = () => {
    const confirmed = confirmMobilePickerDraft(mobileDraft);
    setMobileDraft(confirmed);
    onChange(confirmed.committedValue);
  };

  const handlePopoverKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    if (disabled) {
      return;
    }
    const target = event.target as HTMLElement | null;
    if (target?.closest('.hg-segmented, [role="radiogroup"]')) {
      return;
    }
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      setHighlightedIndex((prev) => stepWheelIndex(options.length, prev, 1));
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      setHighlightedIndex((prev) => stepWheelIndex(options.length, prev, -1));
    }
  };

  const desktopPopoverNode =
    !isMobile && desktopOpen ? (
      <div
        ref={popoverRef}
        role={optionAccessory ? 'group' : 'listbox'}
        aria-label={sheetTitle}
        className={`hg-picker-popover is-portaled${variant === 'dual-line' ? ' is-dual-line' : ''}${
          inModalBackdrop ? ' in-modal-backdrop' : ''
        }${flipUpward ? ' is-flipped-up' : ''}`}
        style={popoverStyle}
        onKeyDown={handlePopoverKeyDown}
        data-testid={testId ? `${testId}-popover` : undefined}
      >
        {options.map((option, idx) => {
          const isSelected = option.value === value;
          const isHighlighted = idx === highlightedIndex;
          const button = (
            <button
              key={option.value}
              type="button"
              disabled={disabled}
              role={optionAccessory ? undefined : 'option'}
              aria-pressed={optionAccessory ? isSelected : undefined}
              aria-selected={optionAccessory ? undefined : isSelected}
              className={`hg-picker-option ${variant === 'dual-line' ? 'is-dual-line' : ''} ${
                isSelected ? 'is-selected' : ''
              } ${isHighlighted ? 'is-highlighted' : ''}`}
              onMouseEnter={() => setHighlightedIndex(idx)}
              onClick={() => {
                onChange(option.value);
                setDesktopOpen(false);
                triggerRef.current?.focus();
              }}
              data-testid={testId ? `${testId}-option-${option.value}` : undefined}
            >
              <div className="hg-picker-option-text">
                <span className="hg-picker-option-primary">{option.label}</span>
                {option.description ? (
                  <span className="hg-picker-option-secondary">{option.description}</span>
                ) : null}
              </div>
              {isSelected ? (
                <span className="hg-picker-option-check" aria-hidden="true">
                  ✓
                </span>
              ) : null}
            </button>
          );
          const accessory = optionAccessory?.(option.value);
          return accessory ? (
            <div key={option.value} className="hg-picker-with-accessory">
              {button}
              {accessory}
            </div>
          ) : (
            button
          );
        })}
      </div>
    ) : null;

  return (
    <div
      ref={containerRef}
      className={`hg-adaptive-picker ${variant === 'dual-line' ? 'is-dual-line' : 'is-wheel'}${isOpen ? ' is-open' : ''}${className ? ` ${className}` : ''}`}
      data-testid={testId}
    >
      {label ? (
        <label className="hg-picker-label" htmlFor={triggerId}>
          {label}
        </label>
      ) : null}

      <button
        ref={triggerRef}
        id={triggerId}
        type="button"
        disabled={disabled}
        className={`hg-picker-trigger ${desktopOpen || mobileDraft.isOpen ? 'is-open' : ''}`}
        aria-haspopup={optionAccessory ? (isMobile ? 'dialog' : undefined) : 'listbox'}
        aria-expanded={desktopOpen || mobileDraft.isOpen}
        aria-label={ariaLabel}
        onClick={handleTriggerClick}
        onKeyDown={handleDesktopKeyDown}
        data-testid={testId ? `${testId}-trigger` : undefined}
      >
        <span className="hg-picker-trigger-copy">
          <span className="hg-picker-trigger-primary">{triggerLabel ?? selectedOption?.label ?? '请选择'}</span>
          {variant === 'dual-line' && selectedOption?.description ? (
            <span className="hg-picker-trigger-secondary">{selectedOption.description}</span>
          ) : null}
        </span>
        <HyperGlassIcon name="chevron-down" size={16} className="hg-picker-chevron" />
      </button>

      {/* Desktop Anchored Frosted Popover (Portaled to escape modal overflow & backdrop-filter panels) */}
      {desktopPopoverNode
        ? popoverPortalTarget
          ? createPortal(desktopPopoverNode, popoverPortalTarget)
          : desktopPopoverNode
        : null}

      {/* Mobile Bottom Sheet Portaled Out of Backdrop-Filter Panels (§3.2) */}
      {isMobile ? (
        <MobilePickerSheet
          isOpen={mobileDraft.isOpen && !disabled}
          title={sheetTitle}
          portalOriginRef={containerRef}
          triggerRef={triggerRef}
          mobileLayer={mobileLayer}
          layerId={`picker-sheet-${triggerId}`}
          testId={testId}
          onCancel={handleMobileCancel}
          onConfirm={handleMobileConfirm}
          onAfterClose={() => setMobileSheetMounted(false)}
        >
          {variant === 'wheel' ? (
            <WheelGroup testId={testId ? `${testId}-wheel` : undefined}>
              <WheelColumn<T>
                options={wheelOptions}
                value={visibleMobileDraftValue}
                onChange={(nextValue) =>
                  setMobileDraft((prev) => updateMobilePickerDraft(prev, nextValue))
                }
                ariaLabel={sheetTitle}
                autoFocus
                itemTestIdPrefix={testId ? `${testId}-wheel-item-` : undefined}
                onConfirmKey={() => {
                  handleMobileConfirm();
                  triggerRef.current?.focus({ preventScroll: true });
                }}
              />
            </WheelGroup>
          ) : (
            <div
              className="hg-sheet-dualline-list"
              role={optionAccessory ? 'group' : 'listbox'}
              aria-label={sheetTitle}
              data-testid={testId ? `${testId}-dualline-list` : undefined}
            >
              {options.map((option) => {
                const isDraftSelected = option.value === visibleMobileDraftValue;
                const button = (
                  <button
                    key={option.value}
                    type="button"
                    disabled={disabled}
                    role={optionAccessory ? undefined : 'option'}
                    aria-pressed={optionAccessory ? isDraftSelected : undefined}
                    aria-selected={optionAccessory ? undefined : isDraftSelected}
                    className={`hg-sheet-dualline-item ${isDraftSelected ? 'is-selected' : ''}`}
                    onClick={() =>
                      setMobileDraft((prev) => updateMobilePickerDraft(prev, option.value))
                    }
                    data-testid={testId ? `${testId}-sheet-option-${option.value}` : undefined}
                  >
                    <div className="hg-sheet-dualline-copy">
                      <span className="hg-sheet-dualline-primary">{option.label}</span>
                      {option.description ? (
                        <span className="hg-sheet-dualline-secondary">{option.description}</span>
                      ) : null}
                    </div>
                    {isDraftSelected ? (
                      <span className="hg-sheet-dualline-check" aria-hidden="true">
                        ✓
                      </span>
                    ) : null}
                  </button>
                );
                const accessory = optionAccessory?.(option.value, () =>
                  setMobileDraft((prev) => updateMobilePickerDraft(prev, option.value)),
                );
                return accessory ? (
                  <div key={option.value} className="hg-picker-with-accessory">
                    {button}
                    {accessory}
                  </div>
                ) : (
                  button
                );
              })}
            </div>
          )}
        </MobilePickerSheet>
      ) : null}
    </div>
  );
}
