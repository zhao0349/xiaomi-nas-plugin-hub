import React, { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useSlidingThumb } from '../lib/useSlidingThumb';
import { AdaptivePicker } from './AdaptivePicker';
import { HyperGlassIcon } from './HyperGlassIcon';
import './SegmentedControl.css';

const COMPACT_STACK_QUERY = '(max-width: 480px)';

export interface SegmentedOption {
  id: string;
  label: string;
  count?: number;
  testId?: string;
}

export function segmentedTabId(idPrefix: string, optionId: string): string {
  return `${idPrefix}-tab-${optionId}`;
}

export function segmentedPanelId(idPrefix: string, optionId: string): string {
  return `${idPrefix}-panel-${optionId}`;
}

interface SegmentedControlBaseProps {
  options: ReadonlyArray<SegmentedOption>;
  value: string;
  onChange: (nextId: string) => void;
  ariaLabel: string;
  layout?: 'auto' | 'equal';
  wrapOnCompact?: boolean;
  className?: string;
  dataTestId?: string;
  /**
   * Collapse into an AdaptivePicker bottom sheet on mobile viewports (< 640px)
   * when option count exceeds this threshold. Defaults to 5 (Category I 2-5 item rule).
   * Pass 0 to disable collapsing.
   */
  mobileCollapseThreshold?: number;
  /** Optional custom title for the mobile AdaptivePicker sheet (defaults to ariaLabel). */
  mobilePickerTitle?: string;
}

const NARROW_MOBILE_QUERY = '(max-width: 639px)';
const SCROLL_EPSILON_PX = 2;
const AUTO_SCROLL_EDGE_PAD_PX = 44;

function useNarrowMobileViewport(): boolean {
  const [isNarrow, setIsNarrow] = useState(() =>
    typeof window !== 'undefined' &&
    typeof window.matchMedia === 'function' &&
    window.matchMedia(NARROW_MOBILE_QUERY).matches,
  );

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
      return undefined;
    }
    const media = window.matchMedia(NARROW_MOBILE_QUERY);
    const update = () => setIsNarrow(media.matches);
    update();
    media.addEventListener('change', update);
    return () => media.removeEventListener('change', update);
  }, []);

  return isNarrow;
}

function prefersReducedMotion(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return false;
  }
  try {
    return window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  } catch {
    return false;
  }
}

export type SegmentedControlProps =
  | (SegmentedControlBaseProps & {
      role?: 'radiogroup';
      idPrefix?: string;
    })
  | (SegmentedControlBaseProps & {
      role: 'tablist';
      idPrefix: string;
    });

export interface SegmentedTabPanelProps {
  idPrefix: string;
  optionId: string;
  className?: string;
  hidden?: boolean;
  dataTestId?: string;
  children?: React.ReactNode;
}

export const SegmentedTabPanel: React.FC<SegmentedTabPanelProps> = ({
  idPrefix,
  optionId,
  className,
  hidden,
  dataTestId,
  children,
}) => (
  <div
    role="tabpanel"
    id={segmentedPanelId(idPrefix, optionId)}
    aria-labelledby={segmentedTabId(idPrefix, optionId)}
    className={className}
    hidden={hidden}
    data-testid={dataTestId}
  >
    {children}
  </div>
);

export const SegmentedControl: React.FC<SegmentedControlProps> = ({
  options,
  value,
  onChange,
  ariaLabel,
  role = 'radiogroup',
  idPrefix,
  layout = 'auto',
  wrapOnCompact = false,
  className,
  dataTestId,
  mobileCollapseThreshold = 5,
  mobilePickerTitle,
}) => {
  const fallbackPrefix = useId().replace(/:/g, '');
  const resolvedPrefix = idPrefix || fallbackPrefix;
  const isNarrowMobile = useNarrowMobileViewport();
  const collapseToPicker =
    isNarrowMobile && mobileCollapseThreshold > 0 && options.length > mobileCollapseThreshold;

  const buttonRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const hasMountedValueRef = useRef(false);
  const [canScrollLeft, setCanScrollLeft] = useState(false);
  const [canScrollRight, setCanScrollRight] = useState(false);

  const activeIndex = options.findIndex((opt) => opt.id === value);
  const canCompactStack = layout === 'equal' && wrapOnCompact;
  const [isCompactViewport, setIsCompactViewport] = useState<boolean>(() => {
    if (!canCompactStack || typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
      return false;
    }
    return window.matchMedia(COMPACT_STACK_QUERY).matches;
  });

  useEffect(() => {
    if (!canCompactStack || typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
      setIsCompactViewport(false);
      return undefined;
    }
    const mql = window.matchMedia(COMPACT_STACK_QUERY);
    const sync = () => setIsCompactViewport(mql.matches);
    sync();
    if (typeof mql.addEventListener === 'function') {
      mql.addEventListener('change', sync);
      return () => mql.removeEventListener('change', sync);
    }
    mql.addListener(sync);
    return () => mql.removeListener(sync);
  }, [canCompactStack]);

  const isStacked = canCompactStack && isCompactViewport;
  const disableHorizontalScroll = collapseToPicker || layout === 'equal';
  const { containerRef, thumbRef, setItemRef, thumbReady } = useSlidingThumb({
    activeIndex,
    itemCount: options.length,
    enabled: !isStacked && !collapseToPicker,
  });

  const syncScrollOverflow = useCallback(() => {
    const el = containerRef.current;
    if (!el || disableHorizontalScroll) {
      setCanScrollLeft(false);
      setCanScrollRight(false);
      return;
    }
    const maxScrollLeft = el.scrollWidth - el.clientWidth;
    const nextLeft = el.scrollLeft > SCROLL_EPSILON_PX;
    const nextRight = maxScrollLeft > SCROLL_EPSILON_PX && el.scrollLeft < maxScrollLeft - SCROLL_EPSILON_PX;
    setCanScrollLeft((prev) => (prev === nextLeft ? prev : nextLeft));
    setCanScrollRight((prev) => (prev === nextRight ? prev : nextRight));
  }, [containerRef, disableHorizontalScroll]);

  useLayoutEffect(() => {
    if (disableHorizontalScroll) {
      setCanScrollLeft(false);
      setCanScrollRight(false);
      return undefined;
    }
    const el = containerRef.current;
    if (!el) {
      return undefined;
    }

    syncScrollOverflow();
    el.addEventListener('scroll', syncScrollOverflow, { passive: true });

    let ro: ResizeObserver | null = null;
    if (typeof ResizeObserver !== 'undefined') {
      ro = new ResizeObserver(syncScrollOverflow);
      ro.observe(el);
      for (const btn of buttonRefs.current) {
        if (btn) {
          ro.observe(btn);
        }
      }
    }

    return () => {
      el.removeEventListener('scroll', syncScrollOverflow);
      ro?.disconnect();
    };
  }, [containerRef, disableHorizontalScroll, options, syncScrollOverflow]);

  useEffect(() => {
    if (disableHorizontalScroll) {
      hasMountedValueRef.current = false;
      return;
    }
    const el = containerRef.current;
    const activeBtn = activeIndex >= 0 ? buttonRefs.current[activeIndex] : null;
    if (!el || !activeBtn) {
      return;
    }
    if (el.scrollWidth <= el.clientWidth + SCROLL_EPSILON_PX) {
      hasMountedValueRef.current = true;
      return;
    }

    const itemLeft = activeBtn.offsetLeft;
    const itemRight = itemLeft + activeBtn.offsetWidth;
    const viewLeft = el.scrollLeft;
    const viewRight = viewLeft + el.clientWidth;
    const maxScrollLeft = Math.max(0, el.scrollWidth - el.clientWidth);

    let targetScrollLeft: number | null = null;
    if (itemLeft < viewLeft + AUTO_SCROLL_EDGE_PAD_PX) {
      targetScrollLeft = Math.max(0, itemLeft - AUTO_SCROLL_EDGE_PAD_PX);
    } else if (itemRight > viewRight - AUTO_SCROLL_EDGE_PAD_PX) {
      targetScrollLeft = Math.min(maxScrollLeft, itemRight - el.clientWidth + AUTO_SCROLL_EDGE_PAD_PX);
    }

    if (targetScrollLeft !== null && Math.abs(targetScrollLeft - viewLeft) > 1) {
      const smooth = hasMountedValueRef.current && !prefersReducedMotion();
      el.scrollTo({
        left: targetScrollLeft,
        behavior: smooth ? 'smooth' : 'auto',
      });
    }
    hasMountedValueRef.current = true;
  }, [activeIndex, containerRef, disableHorizontalScroll, value]);

  const pickerOptions = useMemo(
    () =>
      options.map((opt) => ({
        value: opt.id,
        label: typeof opt.count === 'number' ? `${opt.label} (${opt.count})` : opt.label,
      })),
    [options],
  );

  if (collapseToPicker) {
    const selectedOpt = options.find((opt) => opt.id === value) ?? options[0];
    const selectedLabel = selectedOpt
      ? typeof selectedOpt.count === 'number'
        ? `${selectedOpt.label} ${selectedOpt.count}`
        : selectedOpt.label
      : undefined;
    return (
      <AdaptivePicker
        sheetTitle={mobilePickerTitle ?? ariaLabel}
        variant="dual-line"
        options={pickerOptions}
        value={selectedOpt?.id ?? value}
        onChange={onChange}
        ariaLabel={selectedLabel ? `${ariaLabel}：${selectedLabel}` : ariaLabel}
        className={`hg-segmented-picker${className ? ` ${className}` : ''}`}
        testId={dataTestId}
        triggerLabel={
          selectedOpt ? (
            <span className="hg-segmented-picker-trigger">
              <span className="hg-segmented-picker-label">{selectedOpt.label}</span>
              {typeof selectedOpt.count === 'number' && (
                <span className="hg-segmented-count tabular-nums">{selectedOpt.count}</span>
              )}
            </span>
          ) : undefined
        }
      />
    );
  }

  const handleScrollStep = (direction: -1 | 1) => {
    const el = containerRef.current;
    if (!el) {
      return;
    }
    const delta = Math.max(120, Math.round(el.clientWidth * 0.6)) * direction;
    el.scrollBy({
      left: delta,
      behavior: prefersReducedMotion() ? 'auto' : 'smooth',
    });
  };

  const handleKeyDown = (event: React.KeyboardEvent<HTMLButtonElement>, index: number) => {
    if (options.length === 0) {
      return;
    }
    let nextIndex = -1;
    if (event.key === 'ArrowRight' || (role === 'radiogroup' && event.key === 'ArrowDown')) {
      nextIndex = (index + 1) % options.length;
    } else if (event.key === 'ArrowLeft' || (role === 'radiogroup' && event.key === 'ArrowUp')) {
      nextIndex = (index - 1 + options.length) % options.length;
    } else if (event.key === 'Home') {
      nextIndex = 0;
    } else if (event.key === 'End') {
      nextIndex = options.length - 1;
    }
    if (nextIndex >= 0) {
      event.preventDefault();
      event.stopPropagation();
      const targetOpt = options[nextIndex];
      onChange(targetOpt.id);
      buttonRefs.current[nextIndex]?.focus();
    }
  };

  const isRadio = role === 'radiogroup';
  const wrapClasses = ['hg-segmented-wrap'];
  if (layout === 'equal') {
    wrapClasses.push('is-equal');
  }
  if (canScrollLeft) {
    wrapClasses.push('can-scroll-left');
  }
  if (canScrollRight) {
    wrapClasses.push('can-scroll-right');
  }
  if (className) {
    wrapClasses.push(className);
  }

  const containerClasses = ['hg-segmented'];
  if (layout === 'equal') {
    containerClasses.push('is-equal');
    if (wrapOnCompact) {
      containerClasses.push('is-wrap-compact');
    }
  }
  if (thumbReady) {
    containerClasses.push('has-sliding-thumb');
  }
  const containerStyle = layout === 'equal'
    ? ({ '--hg-segmented-cols': Math.max(1, options.length) } as React.CSSProperties)
    : undefined;

  return (
    <div
      className={wrapClasses.join(' ')}
      data-scroll-left={canScrollLeft ? 'true' : 'false'}
      data-scroll-right={canScrollRight ? 'true' : 'false'}
    >
      <div
        ref={containerRef}
        className={containerClasses.join(' ')}
        style={containerStyle}
        role={role}
        aria-label={ariaLabel}
        data-testid={dataTestId}
      >
        <span ref={thumbRef} className="hg-sliding-thumb hg-segmented-thumb" aria-hidden="true" />
        {options.map((opt, idx) => {
          const selected = opt.id === value;
          const bindThumbItem = setItemRef(idx);
          return (
            <button
              key={opt.id}
              ref={(el) => {
                buttonRefs.current[idx] = el;
                bindThumbItem(el);
              }}
              type="button"
              id={isRadio ? undefined : segmentedTabId(resolvedPrefix, opt.id)}
              role={isRadio ? 'radio' : 'tab'}
              aria-selected={isRadio ? undefined : selected}
              aria-controls={isRadio ? undefined : segmentedPanelId(resolvedPrefix, opt.id)}
              aria-checked={isRadio ? selected : undefined}
              tabIndex={selected || (activeIndex < 0 && idx === 0) ? 0 : -1}
              className={`hg-segmented-item${selected ? ' is-selected is-active' : ''}`}
              data-testid={opt.testId}
              onClick={() => onChange(opt.id)}
              onKeyDown={(e) => handleKeyDown(e, idx)}
            >
              <span className="hg-segmented-label">{opt.label}</span>
              {typeof opt.count === 'number' && (
                <span className="hg-segmented-count tabular-nums">{opt.count}</span>
              )}
            </button>
          );
        })}
      </div>

      {canScrollLeft && (
        <div className="hg-segmented-edge is-left">
          <button
            type="button"
            tabIndex={-1}
            className="hg-segmented-cue-btn"
            aria-label="向左查看更多标签"
            onClick={() => handleScrollStep(-1)}
          >
            <span className="hg-segmented-cue-pill" aria-hidden="true">
              <HyperGlassIcon name="chevron-right" size={14} className="hg-segmented-cue-icon is-left" />
            </span>
          </button>
        </div>
      )}

      {canScrollRight && (
        <div className="hg-segmented-edge is-right">
          <button
            type="button"
            tabIndex={-1}
            className="hg-segmented-cue-btn"
            aria-label="向右查看更多标签"
            onClick={() => handleScrollStep(1)}
          >
            <span className="hg-segmented-cue-pill" aria-hidden="true">
              <HyperGlassIcon name="chevron-right" size={14} className="hg-segmented-cue-icon" />
            </span>
          </button>
        </div>
      )}
    </div>
  );
};
