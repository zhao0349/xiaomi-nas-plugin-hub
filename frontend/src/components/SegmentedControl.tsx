import React, { useEffect, useId, useRef, useState } from 'react';
import { useSlidingThumb } from '../lib/useSlidingThumb';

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
}) => {
  const fallbackPrefix = useId().replace(/:/g, '');
  const resolvedPrefix = idPrefix || fallbackPrefix;
  const buttonRefs = useRef<Array<HTMLButtonElement | null>>([]);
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
  const { containerRef, thumbRef, setItemRef, thumbReady } = useSlidingThumb({
    activeIndex,
    itemCount: options.length,
    enabled: !isStacked,
  });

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
  if (className) {
    containerClasses.push(className);
  }
  const containerStyle = layout === 'equal'
    ? ({ '--hg-segmented-cols': Math.max(1, options.length) } as React.CSSProperties)
    : undefined;

  return (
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
  );
};
