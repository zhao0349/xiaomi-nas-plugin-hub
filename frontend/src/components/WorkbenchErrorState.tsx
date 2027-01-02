import type { ReactNode } from 'react';
import './WorkbenchErrorState.css';

export type WorkbenchLoadStatus = 'loading' | 'error' | 'ready';

export type WorkbenchViewState =
  | { kind: 'loading' }
  | { kind: 'error-panel'; message: string }
  | { kind: 'ready'; inlineError: string | null };

export function resolveWorkbenchViewState(
  loadStatus: WorkbenchLoadStatus,
  hasData: boolean,
  error: string | null | undefined,
  fallbackError: string,
): WorkbenchViewState {
  const trimmedError = error?.trim() || null;
  if (!hasData && loadStatus === 'loading') {
    return { kind: 'loading' };
  }
  if (!hasData && loadStatus === 'error') {
    return { kind: 'error-panel', message: trimmedError ?? fallbackError };
  }
  return { kind: 'ready', inlineError: trimmedError };
}

export interface WorkbenchErrorStateProps {
  message: string;
  title?: string;
  description?: string;
  icon?: ReactNode;
  retryIcon?: ReactNode;
  retryClassName?: string;
  variant?: 'inline' | 'panel';
  onRetry?: () => void;
  retrying?: boolean;
  retryLabel?: string;
  retryingLabel?: string;
  retryButtonVariant?: 'primary' | 'glass';
  id?: string;
  className?: string;
  messageTestId?: string;
  testId?: string;
  retryTestId?: string;
}

export function WorkbenchErrorState({
  message,
  title,
  description,
  icon,
  retryIcon,
  retryClassName,
  variant = 'inline',
  onRetry,
  retrying = false,
  retryLabel = '重试加载',
  retryingLabel = '正在重试…',
  retryButtonVariant,
  id,
  className,
  messageTestId,
  testId,
  retryTestId,
}: WorkbenchErrorStateProps) {
  const resolvedButtonVariant = retryButtonVariant ?? (variant === 'panel' ? 'primary' : 'glass');
  const baseButtonClassName =
    resolvedButtonVariant === 'primary' ? 'hg-btn hg-btn-primary' : 'hg-btn hg-btn-glass';
  const buttonClassName = retryClassName
    ? `${baseButtonClassName} ${retryClassName}`
    : baseButtonClassName;

  if (variant === 'panel') {
    const hasRichPanelLayout = Boolean(icon || description);
    if (hasRichPanelLayout) {
      return (
        <section
          id={id}
          className={className ? `hg-state-panel ${className}` : 'hg-state-panel'}
          data-testid={testId}
        >
          {icon ? (
            <div className="hg-workbench-error-icon" aria-hidden="true">
              {icon}
            </div>
          ) : null}
          {title ? <h2>{title}</h2> : null}
          {description ? <p className="hg-workbench-error-desc">{description}</p> : null}
          <p
            role="alert"
            className="hg-modal-danger-box hg-workbench-error-alert"
            data-testid={messageTestId}
          >
            {message}
          </p>
          {onRetry ? (
            <button
              type="button"
              className={buttonClassName}
              style={{ maxWidth: '100%' }}
              disabled={retrying}
              onClick={onRetry}
              data-testid={retryTestId}
            >
              {retryIcon}
              <span>{retrying ? retryingLabel : retryLabel}</span>
            </button>
          ) : null}
        </section>
      );
    }

    return (
      <section
        id={id}
        className={className ? `hg-state-panel ${className}` : 'hg-state-panel'}
        role="alert"
        data-testid={testId}
      >
        {title ? (
          <h2
            style={{
              margin: '0 0 8px',
              fontSize: 16,
              fontWeight: 600,
              color: 'var(--status-danger-text)',
              overflowWrap: 'anywhere',
              wordBreak: 'break-word',
            }}
          >
            {title}
          </h2>
        ) : null}
        <p
          data-testid={messageTestId}
          style={{
            margin: 0,
            color: 'var(--status-danger-text)',
            fontWeight: title ? 400 : 600,
            overflowWrap: 'anywhere',
            wordBreak: 'break-word',
          }}
        >
          {message}
        </p>
        {onRetry ? (
          <div
            style={{
              marginTop: 14,
              display: 'flex',
              justifyContent: 'center',
              flexWrap: 'wrap',
              gap: 8,
            }}
          >
            <button
              type="button"
              className={buttonClassName}
              style={{ maxWidth: '100%' }}
              disabled={retrying}
              onClick={onRetry}
              data-testid={retryTestId}
            >
              {retryIcon}
              {retrying ? retryingLabel : retryLabel}
            </button>
          </div>
        ) : null}
      </section>
    );
  }

  return (
    <div
      id={id}
      className={className ? `hg-modal-danger-box ${className}` : 'hg-modal-danger-box'}
      role="alert"
      data-testid={testId}
      style={{
        display: 'flex',
        flexWrap: 'wrap',
        alignItems: 'center',
        justifyContent: 'space-between',
        gap: '8px 12px',
      }}
    >
      <div
        style={{
          flex: '1 1 200px',
          minWidth: 0,
          overflowWrap: 'anywhere',
          wordBreak: 'break-word',
        }}
      >
        {title ? <strong style={{ marginRight: 6 }}>{title}</strong> : null}
        <span>{message}</span>
      </div>
      {onRetry ? (
        <button
          type="button"
          className={buttonClassName}
          style={{ flexShrink: 0, maxWidth: '100%' }}
          disabled={retrying}
          onClick={onRetry}
          data-testid={retryTestId}
        >
          {retrying ? retryingLabel : retryLabel}
        </button>
      ) : null}
    </div>
  );
}
