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
  trackOnly?: boolean;
  fillTestId?: string;
  className?: string;
}

export const ProgressBar: React.FC<ProgressBarProps> = ({
  spec,
  model: providedModel,
  ariaLabel,
  barId,
  showHeader = false,
  trackOnly = false,
  fillTestId,
  className = '',
}) => {
  const resolvedModel =
    providedModel ??
    deriveProgressBarModel(spec ?? { kind: 'capacity', percent: 0 });

  const track = (
    <div
      className={`hg-progress-track hg-progress-track-${resolvedModel.kind}${trackOnly && className ? ` ${className}` : ''}`}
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
        data-testid={fillTestId}
      />
    </div>
  );

  if (trackOnly) {
    return track;
  }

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
      {track}
      {resolvedModel.captionLabel && (
        <div className="hg-progress-caption tabular-nums">{resolvedModel.captionLabel}</div>
      )}
    </div>
  );
};
