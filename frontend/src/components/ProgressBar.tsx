import React from 'react';
import {
  deriveProgressBarModel,
  type ProgressBarModel,
  type ProgressBarSpec,
} from '../lib/deviceManagerState';

export interface ProgressBarProps {
  spec?: ProgressBarSpec;
  model?: ProgressBarModel;
  ariaLabel: string;
  barId?: string;
  showHeader?: boolean;
  className?: string;
}

export const ProgressBar: React.FC<ProgressBarProps> = ({
  spec,
  model: providedModel,
  ariaLabel,
  barId,
  showHeader = false,
  className = '',
}) => {
  const resolvedModel =
    providedModel ??
    deriveProgressBarModel(spec ?? { kind: 'capacity', percent: 0 });

  return (
    <div className={`hg-progress-wrap ${className}`.trim()}>
      {(showHeader || resolvedModel.statusLabel || resolvedModel.captionLabel) && (
        <div className="hg-progress-meta">
          <span className={`hg-progress-value tabular-nums hg-progress-text-${resolvedModel.tone}`}>
            {resolvedModel.valueLabel}
          </span>
          {resolvedModel.statusLabel && (
            <span className={`hg-progress-status hg-progress-text-${resolvedModel.tone}`}>
              {resolvedModel.statusLabel}
            </span>
          )}
        </div>
      )}
      <div
        className={`hg-progress-track hg-progress-track-${resolvedModel.kind}`}
        role="progressbar"
        aria-label={ariaLabel}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={Math.round(resolvedModel.fillPercent)}
        aria-valuetext={
          resolvedModel.statusLabel
            ? `${resolvedModel.valueLabel} (${resolvedModel.statusLabel})`
            : resolvedModel.valueLabel
        }
      >
        <div
          id={barId}
          className={`hg-progress-fill hg-progress-tone-${resolvedModel.tone}`}
          style={{ width: `${resolvedModel.fillPercent.toFixed(1)}%` }}
        />
      </div>
      {resolvedModel.captionLabel && (
        <div className="hg-progress-caption tabular-nums">{resolvedModel.captionLabel}</div>
      )}
    </div>
  );
};
