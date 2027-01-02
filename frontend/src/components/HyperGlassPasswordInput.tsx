import React, { forwardRef, useState } from 'react';
import { HyperGlassIcon } from './HyperGlassIcon';

export interface HyperGlassPasswordInputProps
  extends Omit<React.InputHTMLAttributes<HTMLInputElement>, 'type'> {
  wrapperClassName?: string;
  toggleTestId?: string;
  revealLabel?: string;
  hideLabel?: string;
  'data-testid'?: string;
}

/**
 * Miuix SecureTextField-inspired password/secret input with a trailing circular
 * visibility toggle button that preserves focus on pointer click and falls back
 * to masked mode when disabled.
 */
export const HyperGlassPasswordInput = forwardRef<HTMLInputElement, HyperGlassPasswordInputProps>(
  function HyperGlassPasswordInput(
    {
      className = 'hg-input',
      wrapperClassName = '',
      toggleTestId,
      revealLabel = '显示密码',
      hideLabel = '隐藏密码',
      disabled = false,
      autoCapitalize = 'none',
      autoCorrect = 'off',
      spellCheck = false,
      ...inputProps
    },
    ref,
  ) {
    const [revealed, setRevealed] = useState(false);
    const isRevealed = revealed && !disabled;

    return (
      <div
        className={`hg-password-field${disabled ? ' is-disabled' : ''}${
          wrapperClassName ? ` ${wrapperClassName}` : ''
        }`}
      >
        <input
          {...inputProps}
          ref={ref}
          type={isRevealed ? 'text' : 'password'}
          disabled={disabled}
          className={`${className} hg-password-input`.trim()}
          autoCapitalize={autoCapitalize}
          autoCorrect={autoCorrect}
          spellCheck={spellCheck}
        />
        <button
          type="button"
          className="hg-password-toggle"
          disabled={disabled}
          aria-label={isRevealed ? hideLabel : revealLabel}
          aria-pressed={isRevealed}
          data-testid={toggleTestId}
          onMouseDown={(event) => {
            event.preventDefault();
          }}
          onClick={() => {
            if (!disabled) {
              setRevealed((prev) => !prev);
            }
          }}
        >
          <HyperGlassIcon name={isRevealed ? 'eye-off' : 'eye'} size={16} />
        </button>
      </div>
    );
  },
);
