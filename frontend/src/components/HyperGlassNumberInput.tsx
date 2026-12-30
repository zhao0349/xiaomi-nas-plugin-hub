import React from 'react';
import { stepNumberInputValue } from '../lib/pluginWorkbenches';
import { HyperGlassIcon } from './HyperGlassIcon';

type NativeNumberProps = Omit<
  React.InputHTMLAttributes<HTMLInputElement>,
  'type' | 'value' | 'defaultValue' | 'onChange' | 'min' | 'max' | 'step' | 'size' | 'className'
>;

export interface HyperGlassNumberInputProps extends NativeNumberProps {
  value: string | number;
  onChange: (value: string) => void;
  min?: number;
  max?: number;
  step?: number;
  /** Unit suffix; when the input has an id, `${id}-unit` can be referenced in `aria-describedby`. */
  unit?: string;
  /** Integrated `- / +` buttons; turn off only where width is tight (e.g. page jump). */
  stepper?: boolean;
  /** Field name appended to the stepper buttons' accessible names; defaults to `aria-label`. */
  stepperLabel?: string;
  className?: string;
  inputClassName?: string;
}

/**
 * Shared numeric field: keeps native `type="number"` validation and keyboard arrows,
 * hides the browser spin buttons and offers HyperGlass `- / +` steppers instead.
 */
export const HyperGlassNumberInput = React.forwardRef<HTMLInputElement, HyperGlassNumberInputProps>(
  function HyperGlassNumberInput(
    {
      value,
      onChange,
      min,
      max,
      step,
      unit,
      stepper = true,
      stepperLabel,
      disabled,
      readOnly,
      className = '',
      inputClassName = '',
      inputMode,
      ...rest
    },
    ref,
  ): React.ReactElement {
    const inputRef = React.useRef<HTMLInputElement | null>(null);
    const setRefs = React.useCallback(
      (node: HTMLInputElement | null) => {
        inputRef.current = node;
        if (typeof ref === 'function') {
          ref(node);
        } else if (ref) {
          ref.current = node;
        }
      },
      [ref],
    );

    const text = String(value);
    const current = text.trim() === '' ? NaN : Number(text);
    const bounds = { min, max, step };
    const locked = disabled || readOnly;
    const nudge = (direction: 1 | -1) => {
      if (!locked) onChange(stepNumberInputValue(text, direction, bounds));
    };
    const integerStep = step === undefined || Number.isInteger(step);
    const fieldName = stepperLabel ?? rest['aria-label'];
    const stepSuffix = fieldName ? ` ${fieldName}` : '';
    return (
      <div className={`hg-number-field${disabled ? ' is-disabled' : ''}${className ? ` ${className}` : ''}`}>
        <input
          {...rest}
          ref={setRefs}
          type="number"
          inputMode={inputMode ?? (integerStep && (min === undefined || min >= 0) ? 'numeric' : 'decimal')}
          className={`hg-number-input${inputClassName ? ` ${inputClassName}` : ''}`}
          value={text}
          min={min}
          max={max}
          step={step}
          disabled={disabled}
          readOnly={readOnly}
          onChange={(event) => onChange(event.target.value)}
        />
        {unit ? (
          <span
            className="hg-number-unit"
            id={rest.id ? `${rest.id}-unit` : undefined}
            aria-hidden="true"
            onMouseDown={(event) => {
              if (!disabled) event.preventDefault();
            }}
            onClick={() => {
              if (!disabled) inputRef.current?.focus();
            }}
          >
            {unit}
          </span>
        ) : null}
        {stepper ? (
          <span className="hg-number-stepper">
            <button
              type="button"
              className="hg-number-step"
              tabIndex={-1}
              aria-label={`减少${stepSuffix}`}
              disabled={locked || (min !== undefined && current <= min)}
              onMouseDown={(event) => event.preventDefault()}
              onClick={() => nudge(-1)}
            >
              <HyperGlassIcon name="minus" size={14} />
            </button>
            <button
              type="button"
              className="hg-number-step"
              tabIndex={-1}
              aria-label={`增加${stepSuffix}`}
              disabled={locked || (max !== undefined && current >= max)}
              onMouseDown={(event) => event.preventDefault()}
              onClick={() => nudge(1)}
            >
              <HyperGlassIcon name="plus" size={14} />
            </button>
          </span>
        ) : null}
      </div>
    );
  },
);
