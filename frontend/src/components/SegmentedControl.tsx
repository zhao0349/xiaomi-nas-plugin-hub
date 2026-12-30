import React, { useRef } from 'react';
import { useSlidingThumb } from '../lib/useSlidingThumb';

export interface SegmentedOption {
  id: string;
  label: string;
  count?: number;
  testId?: string;
}

export interface SegmentedControlProps {
  options: ReadonlyArray<SegmentedOption>;
  value: string;
  onChange: (nextId: string) => void;
  ariaLabel: string;
  role?: 'tablist' | 'radiogroup';
  className?: string;
  dataTestId?: string;
}

export const SegmentedControl: React.FC<SegmentedControlProps> = ({
  options,
  value,
  onChange,
  ariaLabel,
  role = 'tablist',
  className,
  dataTestId,
}) => {
  const buttonRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const activeIndex = options.findIndex((opt) => opt.id === value);
  const { containerRef, thumbRef, setItemRef, thumbReady } = useSlidingThumb({
    activeIndex,
    itemCount: options.length,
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
  if (thumbReady) {
    containerClasses.push('has-sliding-thumb');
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
            role={isRadio ? 'radio' : 'tab'}
            aria-selected={isRadio ? undefined : selected}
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
