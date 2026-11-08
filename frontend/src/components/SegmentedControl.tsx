import React, { useRef } from 'react';

export interface SegmentedOption {
  id: string;
  label: string;
  count?: number;
}

export interface SegmentedControlProps {
  options: ReadonlyArray<SegmentedOption>;
  value: string;
  onChange: (nextId: string) => void;
  ariaLabel: string;
}

export const SegmentedControl: React.FC<SegmentedControlProps> = ({
  options,
  value,
  onChange,
  ariaLabel,
}) => {
  const buttonRefs = useRef<Array<HTMLButtonElement | null>>([]);

  const handleKeyDown = (event: React.KeyboardEvent<HTMLButtonElement>, index: number) => {
    if (options.length === 0) {
      return;
    }
    let nextIndex = -1;
    if (event.key === 'ArrowRight') {
      nextIndex = (index + 1) % options.length;
    } else if (event.key === 'ArrowLeft') {
      nextIndex = (index - 1 + options.length) % options.length;
    } else if (event.key === 'Home') {
      nextIndex = 0;
    } else if (event.key === 'End') {
      nextIndex = options.length - 1;
    }
    if (nextIndex >= 0) {
      event.preventDefault();
      const targetOpt = options[nextIndex];
      onChange(targetOpt.id);
      buttonRefs.current[nextIndex]?.focus();
    }
  };

  return (
    <div
      className="hg-segmented"
      role="tablist"
      aria-label={ariaLabel}
    >
      {options.map((opt, idx) => {
        const selected = opt.id === value;
        return (
          <button
            key={opt.id}
            ref={(el) => {
              buttonRefs.current[idx] = el;
            }}
            type="button"
            role="tab"
            aria-selected={selected}
            tabIndex={selected ? 0 : -1}
            className={`hg-segmented-item${selected ? ' is-selected' : ''}`}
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
