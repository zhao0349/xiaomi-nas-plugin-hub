import React, { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { useSlidingThumb } from '../lib/useSlidingThumb';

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
  className,
  dataTestId,
}) => {
  const fallbackPrefix = useId().replace(/:/g, '');
  const resolvedPrefix = idPrefix || fallbackPrefix;
  const buttonRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const activeIndex = options.findIndex((opt) => opt.id === value);
  const { containerRef, thumbRef, setItemRef, thumbReady } = useSlidingThumb({
    activeIndex,
    itemCount: options.length,
  });
  const [scrollFade, setScrollFade] = useState<{ left: boolean; right: boolean }>({
    left: false,
    right: false,
  });

  const updateScrollFade = useCallback(() => {
    const el = containerRef.current;
    if (!el) {
      return;
    }
    const maxScrollLeft = el.scrollWidth - el.clientWidth;
    if (maxScrollLeft <= 2) {
      setScrollFade((prev) => (prev.left || prev.right ? { left: false, right: false } : prev));
      return;
    }
    const left = el.scrollLeft > 2;
    const right = el.scrollLeft < maxScrollLeft - 2;
    setScrollFade((prev) => (prev.left === left && prev.right === right ? prev : { left, right }));
  }, [containerRef]);

  useLayoutEffect(() => {
    updateScrollFade();
  }, [options, updateScrollFade]);

  useEffect(() => {
    const el = containerRef.current;
    if (!el) {
      return undefined;
    }
    updateScrollFade();
    const handleScroll = () => updateScrollFade();
    el.addEventListener('scroll', handleScroll, { passive: true });

    let ro: ResizeObserver | null = null;
    if (typeof ResizeObserver !== 'undefined') {
      ro = new ResizeObserver(handleScroll);
      ro.observe(el);
    }
    if (typeof window !== 'undefined') {
      window.addEventListener('resize', handleScroll);
    }

    return () => {
      el.removeEventListener('scroll', handleScroll);
      ro?.disconnect();
      if (typeof window !== 'undefined') {
        window.removeEventListener('resize', handleScroll);
      }
    };
  }, [containerRef, options.length, updateScrollFade]);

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
  if (thumbReady) {
    containerClasses.push('has-sliding-thumb');
  }
  if (scrollFade.left) {
    containerClasses.push('has-scroll-fade-left');
  }
  if (scrollFade.right) {
    containerClasses.push('has-scroll-fade-right');
  }
  if (className) {
    containerClasses.push(className);
  }

  return (
    <div
      ref={containerRef}
      className={containerClasses.join(' ')}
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
