import React, { useEffect, useId, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  type AdaptivePickerOption,
  cancelMobilePickerDraft,
  computeWheelViewport,
  confirmMobilePickerDraft,
  openMobilePickerDraft,
  stepWheelIndex,
  updateMobilePickerDraft,
} from '../lib/pluginWorkbenches';
import { acquireModalScrollLock, resolveScrollLockTarget } from '../lib/modalScrollLock';
import { HyperGlassIcon } from './HyperGlassIcon';
import {
  isTransientModalLayerTop,
  registerTransientModalLayer,
  useModalKeyboardFocus,
} from './useModalKeyboardFocus';

export interface PortalOriginLike {
  closest?: (selector: string) => Element | null;
  getRootNode?: () => Node;
  ownerDocument?: { body?: HTMLElement | null } | null;
}

/**
 * Resolves the portal target for mobile bottom sheets so `position: fixed; inset: 0;`
 * escapes card/modal `backdrop-filter` containing blocks while staying inside Shadow DOM
 * roots when plugins run inline under `#managedPluginView.shadowRoot`.
 */
export function resolvePickerPortalTarget(
  origin: PortalOriginLike | null,
): Element | DocumentFragment | null {
  const appShell = origin?.closest?.('.hg-app-shell');
  if (appShell) {
    return appShell;
  }
  const rootNode = origin?.getRootNode?.();
  if (typeof ShadowRoot !== 'undefined' && rootNode instanceof ShadowRoot) {
    return rootNode;
  }
  return origin?.ownerDocument?.body ?? (typeof document !== 'undefined' ? document.body : null);
}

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
  const sheetBackdropRef = useRef<HTMLDivElement | null>(null);
  const sheetRef = useRef<HTMLDivElement | null>(null);
  const touchStartYRef = useRef<number | null>(null);

  const [desktopOpen, setDesktopOpen] = useState(false);
  const [flipUpward, setFlipUpward] = useState(false);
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
    }
  }, [isMobile]);

  // Close desktop popover on outside click (ShadowRoot-safe) and capture Escape before parent modals
  useEffect(() => {
    if (!desktopOpen || isMobile) {
      return;
    }
    const popoverLayerId = `picker-popover-${triggerId}`;
    const unregisterPopoverLayer = registerTransientModalLayer(popoverLayerId);
    const rootNode = (containerRef.current?.getRootNode?.() ??
      (typeof document !== 'undefined' ? document : null)) as Document | ShadowRoot | null;
    const handlePointerDown = (event: Event) => {
      const path = typeof event.composedPath === 'function' ? event.composedPath() : [];
      const container = containerRef.current;
      if (
        container &&
        !path.includes(container) &&
        !(event.target instanceof Node && container.contains(event.target))
      ) {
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
    rootNode?.addEventListener('mousedown', handlePointerDown);
    if (typeof window !== 'undefined') {
      window.addEventListener('keydown', handleCaptureKeyDown, true);
    }
    return () => {
      unregisterPopoverLayer();
      rootNode?.removeEventListener('mousedown', handlePointerDown);
      if (typeof window !== 'undefined') {
        window.removeEventListener('keydown', handleCaptureKeyDown, true);
      }
    };
  }, [desktopOpen, isMobile, triggerId]);

  const selectedOption = useMemo(
    () => options.find((item) => item.value === value) ?? options[0],
    [options, value],
  );

  const draftIndex = useMemo(() => {
    const idx = options.findIndex((item) => item.value === mobileDraft.draftValue);
    return idx >= 0 ? idx : 0;
  }, [options, mobileDraft.draftValue]);

  const wheelSlots = useMemo(
    () => computeWheelViewport(options, draftIndex),
    [options, draftIndex],
  );

  const isOpen = desktopOpen || mobileDraft.isOpen;
  useEffect(() => {
    if (desktopOpen && desktopPosition?.open === false) setDesktopOpen(false);
  }, [desktopOpen, desktopPosition?.open]);
  useEffect(() => {
    if (!isOpen) onClose?.();
  }, [isOpen, onClose]);

  const handleTriggerClick = (event: React.MouseEvent<HTMLButtonElement>) => {
    if (disabled) {
      return;
    }
    if (isMobile) {
      onOpen?.(event, true);
      setMobileDraft(openMobilePickerDraft(value));
      return;
    }
    if (!desktopOpen && triggerRef.current) {
      onOpen?.(event, false);
      const rect = triggerRef.current.getBoundingClientRect();
      const spaceBelow = window.innerHeight - rect.bottom;
      setFlipUpward(spaceBelow < 240 && rect.top > 240);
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

  const { restoreTriggerFocus } = useModalKeyboardFocus({
    layerId: `picker-sheet-${triggerId}`,
    isOpen: isMobile && mobileDraft.isOpen,
    dialogRef: sheetRef,
    triggerRef,
    onCancel: () => {
      setMobileDraft((prev) => cancelMobilePickerDraft(prev));
    },
  });

  useEffect(() => {
    if (!isMobile || !mobileDraft.isOpen || typeof document === 'undefined') {
      return undefined;
    }
    const target = resolveScrollLockTarget(sheetBackdropRef.current ?? containerRef.current);
    return acquireModalScrollLock(target);
  }, [isMobile, mobileDraft.isOpen]);

  const handleMobileCancel = () => {
    setMobileDraft((prev) => cancelMobilePickerDraft(prev));
    restoreTriggerFocus();
  };

  const handleMobileConfirm = () => {
    const confirmed = confirmMobilePickerDraft(mobileDraft);
    setMobileDraft(confirmed);
    onChange(confirmed.committedValue);
    restoreTriggerFocus();
  };

  const handleWheelStep = (delta: number) => {
    const nextIdx = stepWheelIndex(options.length, draftIndex, delta);
    const nextOption = options[nextIdx];
    if (nextOption) {
      setMobileDraft((prev) => updateMobilePickerDraft(prev, nextOption.value));
    }
  };

  const mobileSheet =
    isMobile && mobileDraft.isOpen ? (
      <div
        ref={sheetBackdropRef}
        className={`hg-picker-sheet-backdrop${mobileLayer ? ' hg-custom-picker-layer' : ''}`}
        role="presentation"
        onClick={(e) => {
          e.stopPropagation();
          if (e.target === e.currentTarget) {
            handleMobileCancel();
          }
        }}
        data-testid={testId ? `${testId}-sheet-backdrop` : undefined}
      >
        <div
          ref={sheetRef}
          className="hg-picker-sheet"
          role="dialog"
          aria-modal="true"
          aria-label={sheetTitle}
          data-testid={testId ? `${testId}-sheet` : undefined}
        >
          {/* Single Action Bar at Top ONLY (No duplicate bottom action bar) */}
          <div className="hg-picker-sheet-topbar">
            <button
              type="button"
              className="hg-picker-sheet-action is-cancel"
              data-autofocus="true"
              onClick={handleMobileCancel}
              data-testid={testId ? `${testId}-sheet-cancel` : undefined}
            >
              取消
            </button>
            <span className="hg-picker-sheet-title">{sheetTitle}</span>
            <button
              type="button"
              className="hg-picker-sheet-action is-confirm"
              onClick={handleMobileConfirm}
              data-testid={testId ? `${testId}-sheet-confirm` : undefined}
            >
              确定
            </button>
          </div>

          {variant === 'wheel' ? (
            <div
              className="hg-wheel-viewport"
              onWheel={(e) => {
                e.preventDefault();
                handleWheelStep(e.deltaY > 0 ? 1 : -1);
              }}
              onTouchStart={(e) => {
                touchStartYRef.current = e.touches[0]?.clientY ?? null;
              }}
              onTouchEnd={(e) => {
                if (touchStartYRef.current === null) {
                  return;
                }
                const endY = e.changedTouches[0]?.clientY ?? touchStartYRef.current;
                const deltaY = touchStartYRef.current - endY;
                touchStartYRef.current = null;
                if (Math.abs(deltaY) > 16) {
                  handleWheelStep(deltaY > 0 ? 1 : -1);
                }
              }}
              data-testid={testId ? `${testId}-wheel` : undefined}
            >
              <div className="hg-wheel-lens" aria-hidden="true" />
              {wheelSlots.map((slot) =>
                slot.option ? (
                  <button
                    key={`slot-${slot.offset}`}
                    type="button"
                    className={`hg-wheel-row distance-${slot.distance} ${
                      slot.offset === 0 ? 'is-center' : ''
                    }`}
                    onClick={() => {
                      setMobileDraft((prev) =>
                        updateMobilePickerDraft(prev, slot.option!.value),
                      );
                    }}
                    data-testid={
                      testId ? `${testId}-wheel-item-${slot.option.value}` : undefined
                    }
                  >
                    {slot.option.label}
                  </button>
                ) : (
                  <div
                    key={`slot-${slot.offset}`}
                    className={`hg-wheel-row distance-${slot.distance} is-empty`}
                    aria-hidden="true"
                  >
                    {'\u00A0'}
                  </div>
                ),
              )}
            </div>
          ) : (
            <div
              className="hg-sheet-dualline-list"
              role={optionAccessory ? 'group' : 'listbox'}
              aria-label={sheetTitle}
              data-testid={testId ? `${testId}-dualline-list` : undefined}
            >
              {options.map((option) => {
                const isDraftSelected = option.value === mobileDraft.draftValue;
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
                const accessory = optionAccessory?.(option.value,
                  () => setMobileDraft(prev => updateMobilePickerDraft(prev, option.value)));
                return accessory ? <div key={option.value} className="hg-picker-with-accessory">{button}{accessory}</div> : button;
              })}
            </div>
          )}
        </div>
      </div>
    ) : null;

  const portalTarget = mobileSheet ? resolvePickerPortalTarget(containerRef.current) : null;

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

      {/* Desktop Anchored Frosted Popover */}
      {!isMobile && desktopOpen ? (
        <div
          role={optionAccessory ? 'group' : 'listbox'}
          aria-label={sheetTitle}
          className={`hg-picker-popover ${(desktopPosition?.flip ?? flipUpward) ? 'is-flipped-up' : ''}`}
          style={desktopPosition ? { maxHeight: desktopPosition.availableHeight } : undefined}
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
            return accessory ? <div key={option.value} className="hg-picker-with-accessory">{button}{accessory}</div> : button;
          })}
        </div>
      ) : null}

      {/* Mobile Bottom Sheet Portaled Out of Backdrop-Filter Panels (§3.2) */}
      {mobileSheet ? (mobileLayer ? mobileLayer(mobileSheet) : portalTarget ? createPortal(mobileSheet, portalTarget) : mobileSheet) : null}
    </div>
  );
}
