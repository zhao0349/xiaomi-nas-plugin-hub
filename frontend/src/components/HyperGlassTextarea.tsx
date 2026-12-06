import React from 'react';

export interface HyperGlassTextareaProps extends React.TextareaHTMLAttributes<HTMLTextAreaElement> {
  /** `code` uses a monospace face and keeps long tokens (PEM, YAML, pairing strings) inside the box. */
  variant?: 'text' | 'code';
}

/** Shared multi-line field; height follows `rows` and users may only resize it vertically. */
export const HyperGlassTextarea = React.forwardRef<HTMLTextAreaElement, HyperGlassTextareaProps>(
  function HyperGlassTextarea({ variant = 'text', className = '', rows = 4, ...rest }, ref) {
    return (
      <textarea
        ref={ref}
        rows={rows}
        className={`hg-textarea${variant === 'code' ? ' is-code' : ''}${className ? ` ${className}` : ''}`}
        {...rest}
      />
    );
  },
);
