import React from 'react';
import { HyperGlassSwitch } from './HyperGlassSwitch';

export interface PreferenceGroupProps {
  children: React.ReactNode;
  className?: string;
  recessed?: boolean;
}

export const PreferenceGroup: React.FC<PreferenceGroupProps> = ({
  children,
  className,
  recessed = false,
}) => {
  const classes = ['hg-pref-group'];
  if (recessed) {
    classes.push('is-recessed');
  }
  if (className) {
    classes.push(className);
  }
  return <div className={classes.join(' ')}>{children}</div>;
};

export interface PreferenceSectionProps {
  title?: React.ReactNode;
  titleId?: string;
  children: React.ReactNode;
  className?: string;
  groupClassName?: string;
  recessed?: boolean;
}

export const PreferenceSection: React.FC<PreferenceSectionProps> = ({
  title,
  titleId,
  children,
  className,
  groupClassName,
  recessed = false,
}) => {
  const classes = ['hg-pref-section'];
  if (className) {
    classes.push(className);
  }
  return (
    <section className={classes.join(' ')} aria-labelledby={title && titleId ? titleId : undefined}>
      {title ? (
        <h3 id={titleId} className="hg-pref-section-title">
          {title}
        </h3>
      ) : null}
      <PreferenceGroup className={groupClassName} recessed={recessed}>
        {children}
      </PreferenceGroup>
    </section>
  );
};

export interface PreferenceRowProps {
  title: React.ReactNode;
  description?: React.ReactNode;
  control?: React.ReactNode;
  value?: React.ReactNode;
  htmlFor?: string;
  disabled?: boolean;
  className?: string;
  valueClassName?: string;
}

export const PreferenceRow: React.FC<PreferenceRowProps> = ({
  title,
  description,
  control,
  value,
  htmlFor,
  disabled = false,
  className,
  valueClassName,
}) => {
  const classes = ['hg-pref-row'];
  if (htmlFor) {
    classes.push('is-interactive');
  }
  if (disabled) {
    classes.push('is-disabled');
  }
  if (className) {
    classes.push(className);
  }

  const content = (
    <>
      <span className="hg-pref-row-copy">
        <span className="hg-pref-row-title">{title}</span>
        {description ? <span className="hg-pref-row-desc">{description}</span> : null}
      </span>
      {control !== undefined ? (
        <span className="hg-pref-row-control">{control}</span>
      ) : value !== undefined ? (
        <span className={`hg-pref-row-value${valueClassName ? ` ${valueClassName}` : ''}`}>{value}</span>
      ) : null}
    </>
  );

  if (htmlFor) {
    return (
      <label className={classes.join(' ')} htmlFor={htmlFor}>
        {content}
      </label>
    );
  }

  return <div className={classes.join(' ')}>{content}</div>;
};

export interface PreferenceSwitchRowProps {
  id: string;
  testId?: string;
  title: React.ReactNode;
  description?: React.ReactNode;
  ariaLabel?: string;
  checked: boolean;
  disabled?: boolean;
  className?: string;
  onChange: (checked: boolean) => void;
}

export const PreferenceSwitchRow: React.FC<PreferenceSwitchRowProps> = ({
  id,
  testId,
  title,
  description,
  ariaLabel,
  checked,
  disabled = false,
  className,
  onChange,
}) => (
  <PreferenceRow
    htmlFor={id}
    title={title}
    description={description}
    disabled={disabled}
    className={className}
    control={(
      <HyperGlassSwitch
        id={id}
        testId={testId}
        ariaLabel={ariaLabel ?? (typeof title === 'string' ? title : undefined)}
        checked={checked}
        disabled={disabled}
        onChange={onChange}
      />
    )}
  />
);
