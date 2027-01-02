import { Fragment, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type MouseEvent } from 'react';
import { createPortal } from 'react-dom';
import {
  TIME_UNITS,
  formatTimeDisplay,
  getTimeMaxHour,
  getTimePartCount,
  isEndOfDayHour,
  isValidTimePart,
  normalizeTimeParts,
  padTimePart,
  resolveTimeWheelInitialParts,
  serializeTimeParts,
  splitTimeParts,
} from '../lib/timePickerState';
import { useMobilePicker } from './AdaptivePicker';
import { usePopoverPresence } from './AnimatedPopover';
import { MobilePickerSheet, resolvePickerPortalTarget } from './MobilePickerSheet';
import { WheelColumn, WheelGroup, type WheelOption } from './WheelPicker';
import { useModalKeyboardFocus } from './useModalKeyboardFocus';

export interface TimePickerProps {
  label: string;
  value: string;
  onChange: (value: string) => void;
  showSeconds?: boolean;
  allowEndOfDay?: boolean;
  disabled?: boolean;
  id?: string;
  className?: string;
  testId?: string;
}

interface DesktopSurface {
  target: Element | DocumentFragment;
  ancestors: HTMLElement[];
  modalBackdrop: HTMLElement | null;
}

function buildNumericWheelOptions(max: number): WheelOption<string>[] {
  return Array.from({ length: max + 1 }, (_, n) => {
    const label = padTimePart(n);
    return { value: label, label };
  });
}

function ClockIcon() {
  return (
    <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" aria-hidden="true">
      <circle cx="12" cy="12" r="9" />
      <path d="M12 6.5v5.8l3.7 2.2" />
    </svg>
  );
}

export function TimePicker({
  label,
  value,
  onChange,
  showSeconds = false,
  allowEndOfDay = false,
  disabled = false,
  id,
  className = '',
  testId,
}: TimePickerProps) {
  const uniqueId = useId();
  const groupId = id ?? uniqueId;
  const isMobile = useMobilePicker();
  const stateOpts = useMemo(
    () => ({ showSeconds, allowEndOfDay }),
    [showSeconds, allowEndOfDay],
  );
  const count = getTimePartCount(showSeconds);
  const activeUnits = useMemo(() => TIME_UNITS.slice(0, count), [count]);

  const [parts, setParts] = useState(() => splitTimeParts(value, showSeconds));
  const [draftParts, setDraftParts] = useState(() =>
    resolveTimeWheelInitialParts(splitTimeParts(value, showSeconds), { showSeconds, allowEndOfDay }),
  );
  const draftPartsRef = useRef(draftParts);
  draftPartsRef.current = draftParts;

  const [mobileOpen, setMobileOpen] = useState(false);
  const [surface, setSurface] = useState<DesktopSurface | null>(null);
  const [desktopActive, setDesktopActive] = useState(false);
  const [desktopCompact, setDesktopCompact] = useState(false);

  const containerRef = useRef<HTMLDivElement>(null);
  const field = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const layer = useRef<HTMLDivElement>(null);
  const dialog = useRef<HTMLElement>(null);

  const desktopOpen = !isMobile && desktopActive && surface !== null && !disabled;
  const {
    rendered: desktopRendered,
    closing: desktopClosing,
    handleAnimationEnd: handleDesktopAnimationEnd,
  } = usePopoverPresence(desktopOpen, dialog);

  useEffect(() => {
    if (!desktopRendered && !desktopActive && surface !== null) {
      setSurface(null);
    }
  }, [desktopRendered, desktopActive, surface]);

  const { restoreTriggerFocus } = useModalKeyboardFocus({
    layerId: `${uniqueId}-desktop`,
    isOpen: desktopOpen,
    dialogRef: dialog,
    triggerRef: trigger,
    onCancel: () => setDesktopActive(false),
  });

  useEffect(() => {
    setParts((previous) =>
      previous.length === count && serializeTimeParts(previous, stateOpts) === value
        ? previous
        : splitTimeParts(value, showSeconds),
    );
  }, [count, value, showSeconds, stateOpts]);

  useEffect(() => {
    if (disabled) {
      setDesktopActive(false);
      setMobileOpen(false);
    }
  }, [disabled]);

  useEffect(() => {
    if (isMobile) {
      setDesktopActive(false);
    } else {
      setMobileOpen(false);
    }
  }, [isMobile]);

  const maxHour = getTimeMaxHour(stateOpts);
  const columnOptions = useMemo(() => {
    const hours = buildNumericWheelOptions(maxHour);
    const sixty = buildNumericWheelOptions(59);
    return showSeconds ? [hours, sixty, sixty] : [hours, sixty];
  }, [maxHour, showSeconds]);

  const update = useCallback(
    (rawNext: string[]) => {
      const normalized = normalizeTimeParts(rawNext, stateOpts);
      setParts(normalized);
      onChange(serializeTimeParts(normalized, stateOpts));
    },
    [onChange, stateOpts],
  );

  function changePart(index: number, text: string) {
    update(parts.map((part, i) => (i === index ? text : part)));
  }

  const handleDraftColumnChange = useCallback(
    (index: number, nextValue: string) => {
      setDraftParts((prev) => {
        const next = normalizeTimeParts(
          prev.map((part, i) => (i === index ? nextValue : part)),
          stateOpts,
        );
        draftPartsRef.current = next;
        return next;
      });
    },
    [stateOpts],
  );

  function openMobile() {
    if (disabled) {
      return;
    }
    const initial = resolveTimeWheelInitialParts(parts, stateOpts);
    draftPartsRef.current = initial;
    setDraftParts(initial);
    setMobileOpen(true);
  }

  function showDesktop(event: MouseEvent<HTMLButtonElement>) {
    if (disabled) {
      return;
    }
    if (desktopActive) {
      setDesktopActive(false);
      return;
    }
    const target = resolvePickerPortalTarget(event.currentTarget);
    if (!target || !field.current) {
      return;
    }
    // The browser's composed path also includes the Windows workbench outside a market ShadowRoot.
    const path = event.nativeEvent.composedPath();
    const modalBackdrop = field.current.closest<HTMLElement>('.hg-modal-backdrop');
    const ancestors = path
      .slice(path.indexOf(field.current) + 1)
      .filter(
        (node): node is HTMLElement =>
          (node as Node).nodeType === 1 &&
          (getComputedStyle(node as Element).overflowX !== 'visible' ||
            getComputedStyle(node as Element).overflowY !== 'visible'),
      );
    const initial = resolveTimeWheelInitialParts(parts, stateOpts);
    draftPartsRef.current = initial;
    setDraftParts(initial);
    setSurface({ target, ancestors, modalBackdrop });
    setDesktopActive(true);
  }

  function closeDesktop() {
    setDesktopActive(false);
    restoreTriggerFocus();
  }

  function confirmDesktop() {
    update(draftPartsRef.current);
    closeDesktop();
  }

  function confirmMobile() {
    update(draftPartsRef.current);
    setMobileOpen(false);
  }

  useLayoutEffect(() => {
    if (!desktopOpen || !surface || !layer.current || !field.current) {
      return;
    }
    const plane = layer.current;
    const input = field.current;
    const viewport = window.visualViewport;
    const { ancestors, modalBackdrop } = surface;
    let seenOnscreen = false;
    function place() {
      const rect = plane.getBoundingClientRect();
      const a = input.getBoundingClientRect();
      const sx = rect.width / plane.offsetWidth || 1;
      const sy = rect.height / plane.offsetHeight || 1;
      let left = Math.max(rect.left, viewport?.offsetLeft ?? 0);
      let top = Math.max(rect.top, viewport?.offsetTop ?? 0);
      let right = Math.min(rect.right, (viewport?.offsetLeft ?? 0) + (viewport?.width ?? window.innerWidth));
      let bottom = Math.min(rect.bottom, (viewport?.offsetTop ?? 0) + (viewport?.height ?? window.innerHeight));
      if (modalBackdrop) {
        const mb = modalBackdrop.getBoundingClientRect();
        left = Math.max(left, mb.left);
        top = Math.max(top, mb.top);
        right = Math.min(right, mb.right);
        bottom = Math.min(bottom, mb.bottom);
      }
      for (const p of ancestors) {
        if (modalBackdrop && modalBackdrop.contains(p)) {
          continue;
        }
        const r = p.getBoundingClientRect();
        const style = getComputedStyle(p);
        const x = r.width / p.offsetWidth || 1;
        const y = r.height / p.offsetHeight || 1;
        if (style.overflowX !== 'visible') {
          left = Math.max(left, r.left + p.clientLeft * x);
          right = Math.min(right, r.left + (p.clientLeft + p.clientWidth) * x);
        }
        if (style.overflowY !== 'visible') {
          top = Math.max(top, r.top + p.clientTop * y);
          bottom = Math.min(bottom, r.top + (p.clientTop + p.clientHeight) * y);
        }
      }
      const width = Math.max(0, (right - left) / sx);
      const height = Math.max(0, (bottom - top) / sy);
      const offscreen = a.bottom <= top || a.top >= bottom || a.right <= left || a.left >= right;
      if (offscreen) {
        if (seenOnscreen) {
          setDesktopActive(false);
          return;
        }
      } else {
        seenOnscreen = true;
      }
      const below = (bottom - a.bottom) / sy - 6;
      const above = (a.top - top) / sy - 6;
      const floating = Math.max(above, below) < 240;
      const flip = below < 310 && above > below;
      const space = Math.max(0, floating ? height - 16 : flip ? above : below);
      plane.dataset.floating = String(floating);
      plane.dataset.flip = String(!floating && flip);
      const dialogWidth = Math.min(264, width - 8);
      const maxX = Math.max(4, width - dialogWidth - 4);
      const rawY = flip ? (bottom - a.top) / sy + 6 : (a.bottom - top) / sy + 6;
      const placedX = Math.max(4, Math.min((a.left - left) / sx, maxX));
      const originX = Math.round(
        Math.min(
          Math.max((a.left + a.width / 2 - left) / sx - placedX, 16),
          Math.max(16, dialogWidth - 16),
        ),
      );
      const vars: Record<string, number> = {
        left: (left - rect.left) / sx,
        top: (top - rect.top) / sy,
        width,
        height,
        x: placedX,
        y: Math.max(4, Math.min(rawY, Math.max(4, height - 4))),
        space,
        'origin-x': originX,
      };
      for (const [name, size] of Object.entries(vars)) {
        plane.style.setProperty('--hg-time-' + name, size + 'px');
      }
      const nextCompact = space < 312;
      setDesktopCompact((prev) => (prev === nextCompact ? prev : nextCompact));
    }
    place();
    const observer = new ResizeObserver(place);
    observer.observe(input);
    observer.observe(plane);
    for (const p of ancestors) {
      observer.observe(p);
      p.addEventListener('scroll', place, { passive: true });
    }
    window.addEventListener('resize', place);
    window.addEventListener('scroll', place);
    viewport?.addEventListener('resize', place);
    viewport?.addEventListener('scroll', place);
    return () => {
      observer.disconnect();
      for (const p of ancestors) {
        p.removeEventListener('scroll', place);
      }
      window.removeEventListener('resize', place);
      window.removeEventListener('scroll', place);
      viewport?.removeEventListener('resize', place);
      viewport?.removeEventListener('scroll', place);
    };
  }, [desktopOpen, surface]);

  const inputMinuteDisabled = disabled || isEndOfDayHour(parts[0], stateOpts);
  const wheelMinuteDisabled = isEndOfDayHour(draftParts[0], stateOpts);
  const displayValue = formatTimeDisplay(parts, showSeconds);

  const renderWheels = (compact: boolean, onConfirmKey: () => void) => (
    <WheelGroup unitLabels={activeUnits} compact={compact} className="hg-time-wheels">
      {Array.from({ length: count }, (_, i) => (
        <WheelColumn
          key={i}
          options={columnOptions[i]}
          value={draftParts[i] ?? '00'}
          onChange={(nextVal) => handleDraftColumnChange(i, nextVal)}
          ariaLabel={TIME_UNITS[i]}
          disabled={i === 1 && wheelMinuteDisabled}
          autoFocus={i === 0}
          tabularNums
          onConfirmKey={onConfirmKey}
        />
      ))}
    </WheelGroup>
  );

  return (
    <div
      ref={containerRef}
      className={'hg-time-picker' + (className ? ' ' + className : '')}
      data-testid={testId}
      role="group"
      aria-labelledby={groupId + '-label'}
    >
      <label id={groupId + '-label'} htmlFor={groupId + '-0'}>
        {label}
      </label>

      {isMobile ? (
        <button
          type="button"
          id={groupId + '-0'}
          ref={trigger}
          className="hg-time-field hg-time-mobile-trigger hg-tabular-nums"
          disabled={disabled}
          aria-haspopup="dialog"
          aria-expanded={mobileOpen}
          aria-label={`${label}时间 ${displayValue}`}
          data-testid={testId ? `${testId}-trigger` : undefined}
          onClick={openMobile}
        >
          <span className="hg-time-mobile-value">{displayValue}</span>
          <span className="hg-time-trigger-icon" aria-hidden="true">
            <ClockIcon />
          </span>
        </button>
      ) : (
        <div className="hg-time-field" ref={field} data-disabled={disabled || undefined}>
          {parts.map((part, i) => {
            const partDisabled = i === 1 ? inputMinuteDisabled : disabled;
            const partInvalid =
              part.length > 0 && !isValidTimePart(part, i, { ...stateOpts, hourText: parts[0] });
            return (
              <Fragment key={i}>
                {i > 0 && (
                  <span className="hg-time-colon" aria-hidden="true">
                    :
                  </span>
                )}
                <input
                  type="text"
                  id={groupId + '-' + i}
                  inputMode="numeric"
                  autoComplete="off"
                  maxLength={2}
                  aria-label={label + activeUnits[i]}
                  value={part}
                  placeholder="--"
                  disabled={partDisabled}
                  aria-invalid={partInvalid || undefined}
                  onFocus={(e) => e.currentTarget.select()}
                  onClick={(e) => e.currentTarget.select()}
                  onChange={(e) => {
                    const text = e.currentTarget.value;
                    changePart(i, text);
                    if (
                      text.length === 2 &&
                      isValidTimePart(text, i, { ...stateOpts, hourText: i === 0 ? text : parts[0] }) &&
                      !(i === 0 && isEndOfDayHour(text, stateOpts))
                    ) {
                      const nextInput = field.current?.querySelectorAll('input')[i + 1];
                      if (nextInput && !nextInput.disabled) {
                        nextInput.focus();
                      }
                    }
                  }}
                  onBlur={(e) => {
                    if (/^\d$/.test(e.currentTarget.value)) {
                      changePart(i, padTimePart(Number(e.currentTarget.value)));
                    }
                  }}
                />
              </Fragment>
            );
          })}
          <button
            type="button"
            className="hg-time-trigger"
            ref={trigger}
            aria-label={'选择' + label + '时间'}
            aria-expanded={desktopOpen}
            aria-haspopup="dialog"
            aria-controls={desktopOpen ? groupId + '-dialog' : undefined}
            data-testid={testId ? `${testId}-trigger` : undefined}
            disabled={disabled}
            onClick={showDesktop}
          >
            <ClockIcon />
          </button>
        </div>
      )}

      {isMobile ? (
        <MobilePickerSheet
          isOpen={mobileOpen && !disabled}
          title={'选择' + label + '时间'}
          portalOriginRef={containerRef}
          triggerRef={trigger}
          layerId={`${uniqueId}-mobile`}
          testId={testId}
          onCancel={() => setMobileOpen(false)}
          onConfirm={confirmMobile}
        >
          {renderWheels(false, () => {
            confirmMobile();
            trigger.current?.focus({ preventScroll: true });
          })}
        </MobilePickerSheet>
      ) : null}

      {desktopRendered && surface
        ? createPortal(
            <div ref={layer} className={`hg-time-layer${desktopClosing ? ' is-closing' : ''}`}>
              <div
                className="hg-time-available"
                onClick={(e) => {
                  if (!desktopClosing && e.target === e.currentTarget) {
                    closeDesktop();
                  }
                }}
              >
                <section
                  className={`hg-time-dialog${desktopClosing ? ' is-closing' : ''}`}
                  ref={dialog}
                  role={desktopClosing ? 'presentation' : 'dialog'}
                  aria-modal={desktopClosing ? undefined : 'true'}
                  aria-hidden={desktopClosing ? 'true' : undefined}
                  inert={desktopClosing || undefined}
                  id={desktopClosing ? undefined : groupId + '-dialog'}
                  aria-label={desktopClosing ? undefined : '选择' + label + '时间'}
                  onAnimationEnd={handleDesktopAnimationEnd}
                  data-testid={testId ? `${testId}-dialog` : undefined}
                >
                  <strong className="hg-time-title">选择{label}时间</strong>
                  {renderWheels(desktopCompact, confirmDesktop)}
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm hg-time-cancel"
                    onClick={closeDesktop}
                  >
                    取消
                  </button>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm hg-btn-primary hg-time-confirm"
                    onClick={confirmDesktop}
                  >
                    确定
                  </button>
                </section>
              </div>
            </div>,
            surface.target,
          )
        : null}
    </div>
  );
}
