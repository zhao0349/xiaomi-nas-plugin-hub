import React from 'react';
import {
  isOperationActive,
  type OperationSnapshot,
} from '../lib/operationState';
import { HyperGlassIcon } from './HyperGlassIcon';
import { ProgressBar } from './ProgressBar';

export interface OperationProgressCardProps {
  operation: OperationSnapshot;
  onDismiss?: (operationId: string) => void;
  testId?: string;
}

const STATUS_BADGE_MAP: Record<
  OperationSnapshot['operationStatus'],
  { label: string; pillClass: string }
> = {
  queued: { label: '排队中', pillClass: 'hg-pill-system' },
  running: { label: '进行中', pillClass: 'hg-pill-system' },
  succeeded: { label: '已完成', pillClass: 'hg-pill-ok' },
  failed: { label: '已失败', pillClass: 'hg-pill-danger' },
  interrupted: { label: '重启中断', pillClass: 'hg-pill-warn' },
};

export const OperationProgressCard: React.FC<OperationProgressCardProps> = ({
  operation,
  onDismiss,
  testId,
}) => {
  const active = isOperationActive(operation);
  const badge = STATUS_BADGE_MAP[operation.operationStatus];
  const isDeterminate =
    operation.progressMode === 'determinate' && operation.percent !== null;

  return (
    <div
      className={`hg-op-progress-card is-${operation.operationStatus}`}
      role="status"
      aria-live="polite"
      data-testid={testId || `operation-progress-${operation.operationId}`}
      data-operation-status={operation.operationStatus}
    >
      <div className="hg-op-progress-head">
        <div className="hg-op-progress-title-row">
          {active ? (
            <HyperGlassIcon name="spinner" size={15} className="hg-spin" />
          ) : operation.operationStatus === 'succeeded' ? (
            <HyperGlassIcon name="check-circle" size={15} />
          ) : (
            <HyperGlassIcon name="alert-triangle" size={15} />
          )}
          <strong className="hg-op-progress-title">{operation.title}</strong>
          <span className={`hg-dm-status-pill ${badge.pillClass}`}>{badge.label}</span>
        </div>

        <div className="hg-op-progress-meta hg-tabular-nums">
          {operation.stage ? (
            <span className="hg-op-progress-stage">{operation.stage}</span>
          ) : null}
          {isDeterminate && operation.percent !== null ? (
            <strong className="hg-op-progress-pct">{operation.percent.toFixed(0)}%</strong>
          ) : null}
          {!active && onDismiss ? (
            <button
              type="button"
              className="hg-btn hg-btn-sm hg-btn-ghost"
              aria-label="收起进度提示"
              onClick={() => onDismiss(operation.operationId)}
            >
              收起
            </button>
          ) : null}
        </div>
      </div>

      {isDeterminate && operation.percent !== null ? (
        <ProgressBar
          ariaLabel={operation.title}
          model={{
            kind: 'task',
            fillPercent: Math.max(0, Math.min(100, operation.percent)),
            tone:
              operation.operationStatus === 'failed'
                ? 'danger'
                : operation.operationStatus === 'succeeded'
                  ? 'ok'
                  : 'primary',
            valueLabel: `${operation.percent.toFixed(0)}%`,
            statusLabel: null,
            captionLabel: null,
          }}
        />
      ) : active ? (
        <div
          className="hg-op-indeterminate-track"
          role="progressbar"
          aria-label={operation.title}
          aria-valuetext={operation.stage || operation.detail || '执行中'}
        >
          <div className="hg-op-indeterminate-bar" />
        </div>
      ) : null}

      {operation.detail || operation.error ? (
        <div className="hg-op-progress-detail hg-tabular-nums">
          {operation.operationStatus === 'failed' || operation.operationStatus === 'interrupted'
            ? operation.error || operation.detail
            : operation.detail}
        </div>
      ) : null}
    </div>
  );
};
