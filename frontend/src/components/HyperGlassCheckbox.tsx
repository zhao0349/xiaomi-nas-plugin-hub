import React from 'react';

export interface HyperGlassCheckboxProps {
  id?: string;
  checked: boolean;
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
  disabled = false,
  onChange,
  label,
  ariaLabel,
  testId,
  className = '',
}) => {
  return (
    <label
      htmlFor={id}
      className={`hg-check-label ${disabled ? 'is-disabled' : ''} ${className}`.trim()}
    >
      <input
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
        {checked ? '✓' : ''}
      </span>
      {label !== undefined && label !== null ? (
        <span className="hg-check-copy">{label}</span>
      ) : null}
    </label>
  );
};
