import { tabbableControls } from '../lib/modalStack';
import React, { useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  type AdaptivePickerOption,
  cancelMobilePickerDraft,
  computeDesktopPopoverLayout,
  confirmMobilePickerDraft,
  findEnabledPickerIndex,
  measureDesktopPopoverContainerCoords,
  openMobilePickerDraft,
  resolveDesktopPopoverFixedContainer,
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
  /** Temporarily unavailable while loading, without dropping keyboard focus. */
  busy?: boolean;
  className?: string;
  testId?: string;
  triggerLabel?: React.ReactNode;
  ariaLabel?: string;
  'aria-labelledby'?: React.AriaAttributes['aria-labelledby'];
  'aria-describedby'?: React.AriaAttributes['aria-describedby'];
  'aria-invalid'?: React.AriaAttributes['aria-invalid'];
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

function activeElement(origin: Element): Element | null {
  const root = origin.getRootNode() as Document | ShadowRoot;
  return root.activeElement ?? origin.ownerDocument.activeElement;
}

function scrollActiveOption(list: HTMLElement, id?: string) {
  if (!id) return;
  const option = (list.getRootNode() as Document | ShadowRoot).getElementById(id);
  if (!option || !list.contains(option)) return;
  const bounds = list.getBoundingClientRect();
  const row = option.getBoundingClientRect();
  if (row.top < bounds.top) list.scrollTop += row.top - bounds.top;
  else if (row.bottom > bounds.bottom) list.scrollTop += row.bottom - bounds.bottom;
}

export function AdaptivePicker<T extends string = string>({
  id,
  label,
  sheetTitle,
  variant,
  options,
  value,
  onChange,
  disabled: nativeDisabled = false,
  busy = false,
  className = '',
  testId,
  optionAccessory,
  triggerLabel,
  ariaLabel,
  'aria-labelledby': ariaLabelledBy,
  'aria-describedby': ariaDescribedBy,
  'aria-invalid': ariaInvalid,
  onOpen,
  onClose,
  mobileLayer,
  desktopPosition,
}: AdaptivePickerProps<T>): React.ReactElement {
  const disabled = nativeDisabled || busy;
  const generatedId = useId();
  const triggerId = id ?? `hg-picker-${generatedId}`;
  const isMobile = useMobilePicker();
  const valueId = `${triggerId}-value`;
  const popoverId = `${triggerId}-popover`;
  const sheetId = `${triggerId}-sheet`;
  const hasOptionAccessory = Boolean(optionAccessory);

  const containerRef = useRef<HTMLDivElement | null>(null);
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const popoverRef = useRef<HTMLDivElement | null>(null);
  const mobileListRef = useRef<HTMLDivElement | null>(null);

  const [desktopOpen, setDesktopOpen] = useState(false);
  const [flipUpward, setFlipUpward] = useState(false);
  const [popoverPortalTarget, setPopoverPortalTarget] = useState<Element | DocumentFragment | null>(null);
  const [inModalBackdrop, setInModalBackdrop] = useState(false);
  const [popoverStyle, setPopoverStyle] = useState<React.CSSProperties>({});
  const [mobileSheetMounted, setMobileSheetMounted] = useState(false);
  const [highlightedValue, setHighlightedValue] = useState<T>(value);
  const firstEnabledIndex = findEnabledPickerIndex(options, 0, 1);
  const selectedEnabledIndex = options.findIndex((option) => option.value === value && !option.disabled);
  const highlightedValueIndex = options.findIndex((option) => option.value === highlightedValue && !option.disabled);
  const highlightedIndex = highlightedValueIndex >= 0 ? highlightedValueIndex
    : selectedEnabledIndex >= 0 ? selectedEnabledIndex : firstEnabledIndex;
  const initialHighlightIndex = (last = false) => selectedEnabledIndex >= 0
    ? selectedEnabledIndex
    : last ? findEnabledPickerIndex(options, options.length - 1, -1) : firstEnabledIndex;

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
  }, [value]);

  useEffect(() => {
    if (isMobile) {
      setDesktopOpen(false);
    } else {
      setMobileDraft((prev) => (prev.isOpen ? cancelMobilePickerDraft(prev) : prev));
      setMobileSheetMounted(false);
    }
  }, [isMobile]);

  useEffect(() => {
    if (disabled) {
      setDesktopOpen(false);
      setMobileDraft((prev) => prev.isOpen ? cancelMobilePickerDraft(prev) : prev);
    }
  }, [disabled]);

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
      const fixedContainer = resolveDesktopPopoverFixedContainer(modalBackdrop, portalTarget);
      if (fixedContainer) {
        const measured = measureDesktopPopoverContainerCoords(fixedContainer);
        placeLeft = Math.max(placeLeft, measured.left);
        placeTop = Math.max(placeTop, measured.top);
        placeRight = Math.min(placeRight, measured.right);
        placeBottom = Math.min(placeBottom, measured.bottom);
        containerCoords = measured;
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
          if (popoverRef.current?.contains(activeElement(popoverRef.current))) {
            triggerRef.current?.focus({ preventScroll: true });
          }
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
    () => options.map((option) => ({ value: option.value, label: option.label, disabled: option.disabled })),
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

  const activeOptionId = highlightedIndex >= 0 ? `${popoverId}-option-${highlightedIndex}` : undefined;
  const mobileDraftIndex = options.findIndex(option => option.value === visibleMobileDraftValue && !option.disabled);
  const mobileActiveId = mobileDraftIndex >= 0 ? `${sheetId}-option-${mobileDraftIndex}` : undefined;

  // Move focus only after the portal has mounted at its final destination.
  // Ordinary selections have one focused listbox; accessory groups retain real button focus.
  useLayoutEffect(() => {
    if (!desktopOpen || isMobile || !popoverPortalTarget || !popoverRef.current) return;
    const popover = popoverRef.current;
    if (hasOptionAccessory) {
      const primary = popover.querySelector<HTMLElement>('.hg-picker-option.is-highlighted:not(:disabled)');
      (primary ?? popover).focus({ preventScroll: true });
    } else {
      popover.focus({ preventScroll: true });
    }
  }, [desktopOpen, hasOptionAccessory, isMobile, popoverPortalTarget]);

  useLayoutEffect(() => {
    if (desktopOpen && popoverPortalTarget && popoverRef.current) {
      scrollActiveOption(popoverRef.current, activeOptionId);
    }
  }, [activeOptionId, desktopOpen, popoverPortalTarget]);

  useLayoutEffect(() => {
    if (mobileDraft.isOpen && mobileListRef.current) {
      scrollActiveOption(mobileListRef.current, mobileActiveId);
    }
  }, [mobileActiveId, mobileDraft.isOpen]);

  const openDesktop = (event: React.SyntheticEvent<HTMLButtonElement>, last = false) => {
    const index = initialHighlightIndex(last);
    setHighlightedValue(options[index]?.value ?? value);
    onOpen?.(event, false);
    setDesktopOpen(true);
  };

  const handleTriggerClick = (event: React.MouseEvent<HTMLButtonElement>) => {
    if (disabled) return;
    if (isMobile) {
      onOpen?.(event, true);
      setMobileSheetMounted(true);
      const draft = openMobilePickerDraft(value);
      setMobileDraft(selectedEnabledIndex < 0 && firstEnabledIndex >= 0
        ? updateMobilePickerDraft(draft, options[firstEnabledIndex].value)
        : draft);
      return;
    }
    if (desktopOpen) {
      setDesktopOpen(false);
    } else {
      openDesktop(event);
    }
  };

  const handleDesktopKeyDown = (event: React.KeyboardEvent<HTMLButtonElement>) => {
    if (disabled || isMobile || desktopOpen) return;
    if (['ArrowDown', 'ArrowUp', 'Enter', ' '].includes(event.key)) {
      event.preventDefault();
      openDesktop(event, event.key === 'ArrowUp');
    }
  };

  const handleMobileCancel = () => {
    setMobileDraft((prev) => cancelMobilePickerDraft(prev));
  };

  const handleMobileConfirm = () => {
    if (disabled || !mobileDraft.isOpen || mobileDraftIndex < 0) return;
    const confirmed = confirmMobilePickerDraft(mobileDraft);
    setMobileDraft(confirmed);
    onChange(confirmed.committedValue);
  };

  const selectDesktop = (index: number) => {
    const option = options[index];
    if (disabled || !option || option.disabled) return;
    setDesktopOpen(false);
    triggerRef.current?.focus({ preventScroll: true });
    onChange(option.value);
  };

  const nextKeyboardIndex = (key: string, index: number) => {
    if (key === 'Home') return firstEnabledIndex;
    if (key === 'End') return findEnabledPickerIndex(options, options.length - 1, -1);
    if (key === 'ArrowDown') return findEnabledPickerIndex(options, index + 1, 1);
    if (key === 'ArrowUp') return findEnabledPickerIndex(options, index < 0 ? options.length - 1 : index - 1, -1);
    return -1;
  };

  const handlePopoverKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    if (disabled) return;
    const target = event.target as HTMLElement;
    if (event.key === 'Tab') {
      if (hasOptionAccessory) {
        const controls = tabbableControls(event.currentTarget);
        const index = controls.indexOf(target);
        if (index >= 0 && (event.shiftKey ? index > 0 : index < controls.length - 1)) return;
      }
      // Popovers are portaled outside their trigger's DOM order. Resume the
      // surrounding form order from the trigger, not the portal position.
      setDesktopOpen(false);
      const trigger = triggerRef.current;
      trigger?.focus({ preventScroll: true });
      const dialog = trigger?.closest<HTMLElement>('[role="dialog"]');
      if (dialog && trigger) {
        // The parent modal skips this Tab because the picker still owns its
        // transient layer. Keep the normal modal Tab wrap in this case.
        const controls = tabbableControls(dialog);
        const index = controls.indexOf(trigger);
        if (index >= 0 && controls.length > 0) {
          event.preventDefault();
          controls[(index + (event.shiftKey ? -1 : 1) + controls.length) % controls.length].focus();
        }
      }
      return;
    }
    // Accessory controls own their own keyboard interaction (e.g. NVR sensitivity radiogroup).
    if (hasOptionAccessory && target !== event.currentTarget && !target.closest('.hg-picker-option')) return;
    if (['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) {
      event.preventDefault();
      const focusedIndex = hasOptionAccessory && target !== event.currentTarget
        ? Number(target.closest<HTMLElement>('[data-picker-index]')?.dataset.pickerIndex ?? highlightedIndex)
        : highlightedIndex;
      const nextIndex = nextKeyboardIndex(event.key, focusedIndex);
      if (nextIndex >= 0) {
        setHighlightedValue(options[nextIndex].value);
        if (hasOptionAccessory) {
          event.currentTarget.querySelector<HTMLElement>(`[data-picker-index="${nextIndex}"]`)?.focus();
        }
      }
    } else if (!hasOptionAccessory && (event.key === 'Enter' || event.key === ' ')) {
      event.preventDefault();
      selectDesktop(highlightedIndex);
    }
  };

  const handleMobileListKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    if (disabled || hasOptionAccessory) return;
    if (['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) {
      event.preventDefault();
      const nextIndex = nextKeyboardIndex(event.key, mobileDraftIndex);
      if (nextIndex >= 0) setMobileDraft((prev) => updateMobilePickerDraft(prev, options[nextIndex].value));
    } else if (event.key === 'Enter') {
      event.preventDefault();
      handleMobileConfirm();
      if (mobileDraftIndex >= 0) triggerRef.current?.focus({ preventScroll: true });
    }
  };

  const OptionElement = hasOptionAccessory ? 'button' : 'div';
  const desktopPopoverNode =
    !isMobile && desktopOpen ? (
      <div
        ref={popoverRef}
        id={popoverId}
        role={hasOptionAccessory ? 'group' : 'listbox'}
        aria-label={sheetTitle}
        aria-activedescendant={hasOptionAccessory ? undefined : activeOptionId}
        tabIndex={-1}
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
            <OptionElement
              key={option.value}
              id={`${popoverId}-option-${idx}`}
              {...(hasOptionAccessory ? { type: 'button' as const, disabled: disabled || option.disabled } : {})}
              role={hasOptionAccessory ? undefined : 'option'}
              aria-disabled={disabled || option.disabled || undefined}
              data-picker-index={idx}
              aria-pressed={optionAccessory ? isSelected : undefined}
              aria-selected={optionAccessory ? undefined : isSelected}
              className={`hg-picker-option ${variant === 'dual-line' ? 'is-dual-line' : ''} ${
                isSelected ? 'is-selected' : ''
              } ${isHighlighted ? 'is-highlighted' : ''}`}
              onPointerMove={event => {
                if (event.pointerType !== 'touch' && !disabled && !option.disabled) setHighlightedValue(option.value);
              }}
              onFocus={() => { if (!disabled && !option.disabled) setHighlightedValue(option.value); }}
              onMouseDown={hasOptionAccessory ? undefined : (event) => event.preventDefault()}
              onClick={() => selectDesktop(idx)}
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
            </OptionElement>
          );
          const accessory = option.disabled ? null : optionAccessory?.(option.value);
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
      onBlur={(event) => {
        const next = event.relatedTarget;
        if (desktopOpen && next instanceof Node && !containerRef.current?.contains(next) && !popoverRef.current?.contains(next)) {
          setDesktopOpen(false);
        }
      }}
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
        disabled={nativeDisabled}
        aria-disabled={busy || undefined}
        aria-busy={busy || undefined}
        className={`hg-picker-trigger ${desktopOpen || mobileDraft.isOpen ? 'is-open' : ''}`}
        aria-haspopup={isMobile ? 'dialog' : hasOptionAccessory ? undefined : 'listbox'}
        aria-expanded={desktopOpen || mobileDraft.isOpen}
        aria-controls={desktopOpen ? popoverId : mobileDraft.isOpen ? sheetId : undefined}
        aria-label={ariaLabel ?? (!label && !id && !ariaLabelledBy ? sheetTitle : undefined)}
        aria-labelledby={ariaLabelledBy}
        aria-describedby={[label || !ariaLabel || ariaLabelledBy ? valueId : undefined, ariaDescribedBy].filter(Boolean).join(' ') || undefined}
        aria-invalid={ariaInvalid}
        onClick={handleTriggerClick}
        onKeyDown={handleDesktopKeyDown}
        data-testid={testId ? `${testId}-trigger` : undefined}
      >
        <span id={valueId} className="hg-picker-trigger-copy">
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
          id={sheetId}
          title={sheetTitle}
          confirmDisabled={disabled || mobileDraftIndex < 0}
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
                  if (mobileDraftIndex >= 0) triggerRef.current?.focus({ preventScroll: true });
                }}
              />
            </WheelGroup>
          ) : (
            <div
              ref={mobileListRef}
              className="hg-sheet-dualline-list"
              role={hasOptionAccessory ? 'group' : 'listbox'}
              aria-label={sheetTitle}
              aria-activedescendant={hasOptionAccessory ? undefined : mobileActiveId}
              tabIndex={hasOptionAccessory ? undefined : 0}
              data-autofocus={hasOptionAccessory ? undefined : 'true'}
              onKeyDown={handleMobileListKeyDown}
              data-testid={testId ? `${testId}-dualline-list` : undefined}
            >
              {options.map((option, idx) => {
                const isDraftSelected = option.value === visibleMobileDraftValue;
                const button = (
                  <OptionElement
                    key={option.value}
                    id={`${sheetId}-option-${idx}`}
                    {...(hasOptionAccessory ? { type: 'button' as const, disabled: disabled || option.disabled } : {})}
                    role={hasOptionAccessory ? undefined : 'option'}
                    aria-disabled={disabled || option.disabled || undefined}
                    aria-pressed={optionAccessory ? isDraftSelected : undefined}
                    aria-selected={optionAccessory ? undefined : isDraftSelected}
                    className={`hg-sheet-dualline-item ${isDraftSelected ? 'is-selected' : ''}`}
                    onClick={() => {
                      if (!disabled && !option.disabled) setMobileDraft((prev) => updateMobilePickerDraft(prev, option.value));
                    }}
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
                  </OptionElement>
                );
                const accessory = option.disabled ? null : optionAccessory?.(option.value, () =>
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
