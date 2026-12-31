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
  variant?: 'inline' | 'panel';
  onRetry?: () => void;
  retrying?: boolean;
  retryLabel?: string;
  retryingLabel?: string;
  retryButtonVariant?: 'primary' | 'glass';
  id?: string;
  className?: string;
  testId?: string;
  retryTestId?: string;
}

export function WorkbenchErrorState({
  message,
  title,
  variant = 'inline',
  onRetry,
  retrying = false,
  retryLabel = '重试加载',
  retryingLabel = '正在重试…',
  retryButtonVariant,
  id,
  className,
  testId,
  retryTestId,
}: WorkbenchErrorStateProps) {
  const resolvedButtonVariant = retryButtonVariant ?? (variant === 'panel' ? 'primary' : 'glass');
  const buttonClassName =
    resolvedButtonVariant === 'primary' ? 'hg-btn hg-btn-primary' : 'hg-btn hg-btn-glass';

  if (variant === 'panel') {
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
