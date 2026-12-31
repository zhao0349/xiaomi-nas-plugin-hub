import React from 'react';

export interface CountBadgeProps {
  text: string;
  tone?: 'primary' | 'danger';
  className?: string;
  testId?: string;
}

export const CountBadge: React.FC<CountBadgeProps> = ({
  text,
  tone = 'primary',
  className,
  testId,
}) => {
  if (!text) {
    return null;
  }
  const classes = `hg-notif-badge is-${tone} hg-tabular-nums${className ? ` ${className}` : ''}`;
  return (
    <span className={classes} aria-hidden="true" data-testid={testId}>
      {text}
    </span>
  );
};
