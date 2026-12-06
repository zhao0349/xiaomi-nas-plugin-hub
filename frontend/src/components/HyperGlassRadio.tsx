import React from 'react';

export interface HyperGlassRadioProps {
  id?: string;
  name: string;
  value?: string;
  checked: boolean;
  disabled?: boolean;
  onChange: () => void;
  label?: React.ReactNode;
  ariaLabel?: string;
  className?: string;
  style?: React.CSSProperties;
  testId?: string;
}

/** Shared super-ellipse / pill radio control matching HyperGlass UI (§2.3). */
export const HyperGlassRadio: React.FC<HyperGlassRadioProps> = ({
  id,
  name,
  value,
  checked,
  disabled = false,
  onChange,
  label,
  ariaLabel,
  className = '',
  style,
  testId,
}) => {
  return (
    <label
      htmlFor={id}
      className={`hg-check-label ${disabled ? 'is-disabled' : ''} ${className}`.trim()}
      style={style}
    >
      <input
        id={id}
        type="radio"
        name={name}
        value={value}
        className="hg-check-input"
        checked={checked}
        disabled={disabled}
        aria-label={ariaLabel}
        onChange={() => onChange()}
        data-testid={testId}
      />
      <span className="hg-radio-box" aria-hidden="true">
        <span className="hg-radio-dot" />
      </span>
      {label !== undefined && label !== null ? (
        <span className="hg-check-copy">{label}</span>
      ) : null}
    </label>
  );
};
