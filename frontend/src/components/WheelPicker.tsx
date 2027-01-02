import React, { useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { prefersReducedMotion } from '../lib/commonUtils';
import { findEnabledPickerIndex, stepWheelIndex } from '../lib/pluginWorkbenches';

export const WHEEL_ROW_HEIGHT = 40;

export function resolveWheelIndexFromScrollTop(
  scrollTop: number,
  count: number,
  rowHeight = WHEEL_ROW_HEIGHT,
): number {
  if (count <= 0 || !Number.isFinite(scrollTop) || !Number.isFinite(rowHeight) || rowHeight <= 0) {
    return 0;
  }
  return stepWheelIndex(count, 0, Math.round(scrollTop / rowHeight));
}

export function resolveWheelRowDistance(rowIndex: number, activeIndex: number): 0 | 1 | 2 {
  return Math.min(2, Math.abs(rowIndex - activeIndex)) as 0 | 1 | 2;
}

export interface WheelOption<T extends string = string> {
  value: T;
  label: string;
  disabled?: boolean;
}

export interface WheelGroupProps {
  children: React.ReactNode;
  unitLabels?: readonly string[];
  compact?: boolean;
  className?: string;
  testId?: string;
}

/**
 * Shared scroll-snap wheel stage with a single full-width selection lens
 * spanning one or multiple synchronized wheel columns.
 */
export function WheelGroup({
  children,
  unitLabels,
  compact = false,
  className = '',
  testId,
}: WheelGroupProps): React.ReactElement {
  const hasUnits = Boolean(unitLabels && unitLabels.length > 0);
  return (
    <div
      className={`hg-wheel-viewport${compact ? ' is-compact' : ''}${hasUnits ? ' has-units' : ''}${
        className ? ` ${className}` : ''
      }`}
      data-testid={testId}
    >
      {hasUnits ? (
        <div className="hg-wheel-units" aria-hidden="true">
          {unitLabels!.map((unit) => (
            <span key={unit} className="hg-wheel-unit">
              {unit}
            </span>
          ))}
        </div>
      ) : null}
      <div className="hg-wheel-stage">
        <div className="hg-wheel-lens" aria-hidden="true" />
        <div className="hg-wheel-columns">{children}</div>
      </div>
    </div>
  );
}

export interface WheelColumnProps<T extends string = string> {
  options: readonly WheelOption<T>[];
  value: T;
  onChange: (nextValue: T) => void;
  ariaLabel: string;
  disabled?: boolean;
  autoFocus?: boolean;
  tabularNums?: boolean;
  className?: string;
  testId?: string;
  itemTestIdPrefix?: string;
  onConfirmKey?: () => void;
}

/**
 * Bounded native scroll-snap wheel column with anti-jitter scroll tracking,
 * click-to-center smooth scrolling, and keyboard navigation.
 */
export function WheelColumn<T extends string = string>({
  options,
  value,
  onChange,
  ariaLabel,
  disabled = false,
  autoFocus = false,
  tabularNums = false,
  className = '',
  testId,
  itemTestIdPrefix,
  onConfirmKey,
}: WheelColumnProps<T>): React.ReactElement {
  const listboxId = useId();
  const listRef = useRef<HTMLDivElement | null>(null);
  const rawSelectedIndex = options.findIndex((item) => item.value === value);
  const selectedIndex = rawSelectedIndex >= 0 ? rawSelectedIndex : 0;

  const [activeIndex, setActiveIndex] = useState(selectedIndex);
  const activeIndexRef = useRef(selectedIndex);
  const lastScrolledIndexRef = useRef(-1);
  const programmaticTargetRef = useRef<number | null>(null);
  const programmaticTimerRef = useRef<number | null>(null);
  const optionsRef = useRef(options);
  optionsRef.current = options;
  const onChangeRef = useRef(onChange);
  onChangeRef.current = onChange;

  const clearProgrammaticTarget = () => {
    programmaticTargetRef.current = null;
    if (programmaticTimerRef.current !== null && typeof window !== 'undefined') {
      window.clearTimeout(programmaticTimerRef.current);
      programmaticTimerRef.current = null;
    }
  };

  useEffect(() => clearProgrammaticTarget, []);

  const scrollToIndex = (index: number, smooth: boolean) => {
    const el = listRef.current;
    if (!el) {
      return;
    }
    const clamped = stepWheelIndex(optionsRef.current.length, 0, index);
    const targetTop = clamped * WHEEL_ROW_HEIGHT;
    if (!smooth || prefersReducedMotion() || typeof el.scrollTo !== 'function') {
      clearProgrammaticTarget();
      el.scrollTop = targetTop;
      return;
    }
    if (Math.abs(el.scrollTop - targetTop) <= 1.5) {
      clearProgrammaticTarget();
      return;
    }
    clearProgrammaticTarget();
    programmaticTargetRef.current = clamped;
    if (typeof window !== 'undefined') {
      programmaticTimerRef.current = window.setTimeout(() => {
        programmaticTargetRef.current = null;
        programmaticTimerRef.current = null;
      }, 1200);
    }
    el.scrollTo({ top: targetTop, behavior: 'smooth' });
  };

  useEffect(() => {
    const el = listRef.current;
    if (!el) {
      return;
    }
    const handleScrollEnd = () => {
      const wasProgrammatic = programmaticTargetRef.current !== null;
      clearProgrammaticTarget();
      if (disabled || optionsRef.current.length === 0) {
        return;
      }
      const settledIdx = resolveWheelIndexFromScrollTop(el.scrollTop, optionsRef.current.length);
      const settledOpt = optionsRef.current[settledIdx];
      if (settledOpt?.disabled) {
        // Let the gesture pass disabled rows; only recenter after it actually
        // stops. Scrolling back to the last accepted row isn't a new choice.
        const accepted = activeIndexRef.current;
        if (optionsRef.current[accepted] && !optionsRef.current[accepted].disabled) {
          el.scrollTop = accepted * WHEEL_ROW_HEIGHT;
        }
        return;
      }
      if (wasProgrammatic && settledOpt && settledIdx !== activeIndexRef.current) {
        activeIndexRef.current = settledIdx;
        lastScrolledIndexRef.current = settledIdx;
        setActiveIndex(settledIdx);
        onChangeRef.current(settledOpt.value);
      }
    };
    el.addEventListener('scrollend', handleScrollEnd);
    return () => el.removeEventListener('scrollend', handleScrollEnd);
  }, [disabled]);

  useLayoutEffect(() => {
    const el = listRef.current;
    if (!el) {
      return;
    }
    el.scrollTop = selectedIndex * WHEEL_ROW_HEIGHT;
    activeIndexRef.current = selectedIndex;
    lastScrolledIndexRef.current = selectedIndex;
    setActiveIndex(selectedIndex);
    // Align synchronously on initial mount only; subsequent updates animate smoothly below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (lastScrolledIndexRef.current === -1 || selectedIndex === lastScrolledIndexRef.current) {
      return;
    }
    activeIndexRef.current = selectedIndex;
    lastScrolledIndexRef.current = selectedIndex;
    setActiveIndex(selectedIndex);
    scrollToIndex(selectedIndex, true);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Only re-sync wheel scroll position when selectedIndex changes.
  }, [selectedIndex]);

  const commitIndex = (nextIndex: number, smoothScroll: boolean) => {
    if (disabled || options.length === 0) {
      return;
    }
    const clamped = stepWheelIndex(options.length, 0, nextIndex);
    const opt = options[clamped];
    if (!opt || opt.disabled) {
      return;
    }
    activeIndexRef.current = clamped;
    lastScrolledIndexRef.current = clamped;
    setActiveIndex(clamped);
    scrollToIndex(clamped, smoothScroll);
    if (opt.value !== value) {
      onChangeRef.current(opt.value);
    }
  };

  const handleScroll = (event: React.UIEvent<HTMLDivElement>) => {
    const el = event.currentTarget;
    if (disabled || options.length === 0) {
      return;
    }
    const target = programmaticTargetRef.current;
    if (target !== null) {
      if (Math.abs(el.scrollTop - target * WHEEL_ROW_HEIGHT) <= 1.5) {
        clearProgrammaticTarget();
      }
      return;
    }
    const nextIdx = resolveWheelIndexFromScrollTop(el.scrollTop, options.length);
    if (nextIdx === activeIndexRef.current) {
      return;
    }
    const opt = options[nextIdx];
    if (!opt || opt.disabled) {
      return;
    }
    activeIndexRef.current = nextIdx;
    lastScrolledIndexRef.current = nextIdx;
    setActiveIndex(nextIdx);
    if (opt.value !== value) {
      onChangeRef.current(opt.value);
    }
  };

  const handleKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    if (disabled || options.length === 0) {
      return;
    }
    let nextIndex = -1;
    switch (event.key) {
      case 'ArrowDown':
      case 'ArrowUp': {
        const direction = event.key === 'ArrowDown' ? 1 : -1;
        nextIndex = findEnabledPickerIndex(options, activeIndexRef.current + direction, direction);
        break;
      }
      case 'PageDown':
      case 'PageUp': {
        const direction = event.key === 'PageDown' ? 1 : -1;
        const target = stepWheelIndex(options.length, activeIndexRef.current, 5 * direction);
        nextIndex = findEnabledPickerIndex(options, target, direction);
        if (nextIndex < 0) nextIndex = findEnabledPickerIndex(options, target, direction === 1 ? -1 : 1);
        break;
      }
      case 'Home':
        nextIndex = findEnabledPickerIndex(options, 0, 1);
        break;
      case 'End':
        nextIndex = findEnabledPickerIndex(options, options.length - 1, -1);
        break;
      case 'Enter':
        if (onConfirmKey && !options[activeIndexRef.current]?.disabled) {
          event.preventDefault();
          onConfirmKey();
        }
        return;
      default:
        return;
    }
    event.preventDefault();
    // Keyboard choices take effect immediately, even when reversing direction before the next frame.
    if (nextIndex >= 0) commitIndex(nextIndex, false);
  };

  const activeOptionId = options[activeIndex] ? `${listboxId}-opt-${activeIndex}` : undefined;

  return (
    <div
      ref={listRef}
      id={listboxId}
      role="listbox"
      aria-label={ariaLabel}
      aria-disabled={disabled || undefined}
      aria-activedescendant={activeOptionId}
      tabIndex={disabled ? -1 : 0}
      data-autofocus={autoFocus && !disabled ? 'true' : undefined}
      data-testid={testId}
      className={`hg-wheel-column${disabled ? ' is-disabled' : ''}${tabularNums ? ' hg-tabular-nums' : ''}${
        className ? ` ${className}` : ''
      }`}
      onScroll={handleScroll}
      onTouchMove={clearProgrammaticTarget}
      onWheel={clearProgrammaticTarget}
      onKeyDown={handleKeyDown}
    >
      {options.map((option, idx) => {
        const isCenter = idx === activeIndex;
        const distance = resolveWheelRowDistance(idx, activeIndex);
        const rowDisabled = disabled || Boolean(option.disabled);
        return (
          <div
            key={option.value}
            id={`${listboxId}-opt-${idx}`}
            role="option"
            aria-selected={isCenter}
            aria-disabled={rowDisabled || undefined}
            className={`hg-wheel-row distance-${distance}${isCenter ? ' is-center' : ''}${
              rowDisabled ? ' is-disabled' : ''
            }`}
            data-testid={itemTestIdPrefix ? `${itemTestIdPrefix}${option.value}` : undefined}
            onClick={() => commitIndex(idx, true)}
          >
            <span className="hg-wheel-row-label">{option.label}</span>
          </div>
        );
      })}
    </div>
  );
}
