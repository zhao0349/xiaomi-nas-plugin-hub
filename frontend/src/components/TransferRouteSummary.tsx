import React from 'react';
import { HyperGlassIcon } from './HyperGlassIcon';

export interface TransferRouteSummaryProps {
  /** Human-readable direction label, e.g. "Windows → 小米 NAS（单向增量）" or "NAS → 远程 · 上传". */
  directionLabel: string;
  /** Source path or endpoint text. Falls back to "待选择" when empty or blank. */
  source?: string | null;
  /** Destination path or endpoint text. Falls back to "待选择" when empty or blank. */
  destination?: string | null;
  /** Explicitly mark source as pending/unset (defaults to checking empty or "待选择"). */
  sourcePending?: boolean;
  /** Explicitly mark destination as pending/unset (defaults to checking empty or "待选择"). */
  destinationPending?: boolean;
  /** Optional header label prefix for the direction row. Defaults to "传输路径核对". */
  headerLabel?: string;
  /** Optional label for the source row. Defaults to "来源". */
  sourceLabel?: string;
  /** Optional label for the destination row. Defaults to "目的地". */
  destinationLabel?: string;
  /** Optional inline status hint shown below a hairline divider (e.g. missing field guidance). */
  statusHint?: string | null;
  /** Container data-testid. */
  testId?: string;
  /** Direction value data-testid. */
  directionTestId?: string;
  /** Source value data-testid. */
  sourceTestId?: string;
  /** Destination value data-testid. */
  destinationTestId?: string;
  /** Status hint data-testid. */
  statusHintTestId?: string;
}

const PENDING_FALLBACK = '待选择';

function resolveEndpointValue(value: string | null | undefined): string {
  const trimmed = typeof value === 'string' ? value.trim() : '';
  return trimmed.length > 0 ? trimmed : PENDING_FALLBACK;
}

export const TransferRouteSummary: React.FC<TransferRouteSummaryProps> = ({
  directionLabel,
  source,
  destination,
  sourcePending,
  destinationPending,
  headerLabel = '传输路径核对',
  sourceLabel = '来源',
  destinationLabel = '目的地',
  statusHint,
  testId,
  directionTestId,
  sourceTestId,
  destinationTestId,
  statusHintTestId,
}) => {
  const resolvedSource = resolveEndpointValue(source);
  const resolvedDestination = resolveEndpointValue(destination);
  const isSourcePending = sourcePending ?? resolvedSource.includes(PENDING_FALLBACK);
  const isDestinationPending = destinationPending ?? resolvedDestination.includes(PENDING_FALLBACK);
  const trimmedHint = typeof statusHint === 'string' ? statusHint.trim() : '';

  return (
    <div className="hg-route-summary-box" data-testid={testId}>
      <div className="hg-route-summary-row hg-route-summary-head">
        <span className="hg-route-summary-label">{headerLabel}</span>
        <strong data-testid={directionTestId}>{directionLabel}</strong>
      </div>
      <div className="hg-route-summary-row hg-tabular-nums">
        <span className="hg-route-summary-label">{sourceLabel}</span>
        <strong
          className={isSourcePending ? 'hg-route-summary-pending' : undefined}
          data-testid={sourceTestId}
        >
          {resolvedSource}
        </strong>
      </div>
      <div className="hg-route-summary-row hg-tabular-nums">
        <span className="hg-route-summary-label">{destinationLabel}</span>
        <strong
          className={isDestinationPending ? 'hg-route-summary-pending' : undefined}
          data-testid={destinationTestId}
        >
          {resolvedDestination}
        </strong>
      </div>
      {trimmedHint ? (
        <div
          className="hg-route-summary-hint"
          role="status"
          data-testid={statusHintTestId}
        >
          <HyperGlassIcon name="info-circle" size={14} />
          <span>{trimmedHint}</span>
        </div>
      ) : null}
    </div>
  );
};
