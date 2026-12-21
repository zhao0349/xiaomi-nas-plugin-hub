import React, { useEffect, useRef } from 'react';

export interface HyperGlassCheckboxProps {
  id?: string;
  checked: boolean;
  indeterminate?: boolean;
  disabled?: boolean;
  onChange: (checked: boolean) => void;
  label?: React.ReactNode;
  ariaLabel?: string;
  testId?: string;
  className?: string;
}

export const HyperGlassCheckbox: React.FC<HyperGlassCheckboxProps> = ({
  id,
  checked,
  indeterminate = false,
  disabled = false,
  onChange,
  label,
  ariaLabel,
  testId,
  className = '',
}) => {
  const inputRef = useRef<HTMLInputElement | null>(null);
  useEffect(() => {
    if (inputRef.current) {
      inputRef.current.indeterminate = indeterminate;
    }
  }, [indeterminate]);

  return (
    <label
      htmlFor={id}
      className={`hg-check-label ${disabled ? 'is-disabled' : ''} ${className}`.trim()}
    >
      <input
        ref={inputRef}
        id={id}
        type="checkbox"
        className="hg-check-input"
        checked={checked}
        disabled={disabled}
        aria-label={ariaLabel}
        onChange={(event) => onChange(event.target.checked)}
        data-testid={testId}
      />
      <span className="hg-check-box" aria-hidden="true">
        {checked ? '✓' : indeterminate ? '−' : ''}
      </span>
      {label !== undefined && label !== null ? (
        <span className="hg-check-copy">{label}</span>
      ) : null}
    </label>
  );
};
