import React, { useCallback, useId, useMemo, useRef, useState } from 'react';
import {
  deriveChartGeometry,
  findNearestPointByX,
  HISTORY_METRICS,
  reconcileSelectedPoint,
  type HistoryMetricKey,
  type HistoryPoint,
} from '../lib/deviceManagerState';
import { SegmentedControl, type SegmentedOption } from './SegmentedControl';

export interface InteractiveChartProps {
  points: ReadonlyArray<HistoryPoint>;
  activeMetric: HistoryMetricKey;
  onMetricChange: (next: HistoryMetricKey) => void;
  intervalSec?: number;
  maxPoints?: number;
}

export const InteractiveChart: React.FC<InteractiveChartProps> = ({
  points,
  activeMetric,
  onMetricChange,
  intervalSec = 60,
  maxPoints = 1440,
}) => {
  const gradientId = useId().replace(/:/g, '');
  const svgRef = useRef<SVGSVGElement | null>(null);

  // Preserve user-pinned and hovered point timestamps across background polling updates
  const [pinnedAt, setPinnedAt] = useState<number | null>(null);
  const [hoveredAt, setHoveredAt] = useState<number | null>(null);

  const metricOptions: SegmentedOption[] = useMemo(
    () =>
      HISTORY_METRICS.map((m) => ({
        id: m.key,
        label: m.shortLabel,
      })),
    [],
  );

  const geometry = useMemo(
    () => deriveChartGeometry(points, activeMetric, 760, 240),
    [points, activeMetric],
  );

  const activePoint = useMemo(
    () => reconcileSelectedPoint(geometry.plottedPoints, pinnedAt, hoveredAt),
    [geometry.plottedPoints, pinnedAt, hoveredAt],
  );

  const resolvePointFromClientX = useCallback(
    (clientX: number) => {
      const svgEl = svgRef.current;
      if (!svgEl || geometry.plottedPoints.length === 0) {
        return null;
      }
      const rect = svgEl.getBoundingClientRect();
      if (rect.width <= 0) {
        return null;
      }
      const ratio = (clientX - rect.left) / rect.width;
      const viewBoxX = ratio * geometry.width;
      return findNearestPointByX(geometry.plottedPoints, viewBoxX);
    },
    [geometry.plottedPoints, geometry.width],
  );

  const handleMouseMove = (event: React.MouseEvent<SVGSVGElement>) => {
    const nearest = resolvePointFromClientX(event.clientX);
    if (nearest) {
      setHoveredAt(nearest.at);
    }
  };

  const handleMouseLeave = () => {
    setHoveredAt(null);
  };

  const handleClickOrTap = (event: React.MouseEvent<SVGSVGElement>) => {
    const nearest = resolvePointFromClientX(event.clientX);
    if (!nearest) {
      return;
    }
    setPinnedAt((prev) => (prev === nearest.at ? null : nearest.at));
  };

  const handleKeyDown = (event: React.KeyboardEvent<SVGSVGElement>) => {
    if (geometry.plottedPoints.length === 0) {
      return;
    }
    const currentIdx = activePoint
      ? geometry.plottedPoints.findIndex((pt) => pt.at === activePoint.at)
      : geometry.plottedPoints.length - 1;
    if (event.key === 'ArrowLeft') {
      event.preventDefault();
      const nextIdx = Math.max(0, currentIdx - 1);
      setPinnedAt(geometry.plottedPoints[nextIdx].at);
    } else if (event.key === 'ArrowRight') {
      event.preventDefault();
      const nextIdx = Math.min(geometry.plottedPoints.length - 1, currentIdx + 1);
      setPinnedAt(geometry.plottedPoints[nextIdx].at);
    } else if (event.key === 'Escape') {
      setPinnedAt(null);
      setHoveredAt(null);
    }
  };

  return (
    <div className="hg-chart-shell">
      <div className="hg-chart-toolbar">
        <div id="historyTabs" className="hg-chart-tabs">
          <SegmentedControl
            options={metricOptions}
            value={activeMetric}
            onChange={(nextId) => onMetricChange(nextId as HistoryMetricKey)}
            ariaLabel="24 小时历史趋势指标切换"
          />
        </div>

        <div className="hg-chart-readout tabular-nums" aria-live="polite">
          {activePoint ? (
            <>
              <span className="hg-chart-readout-metric">{geometry.metric.label}</span>
              <strong className="hg-chart-readout-val">{activePoint.formattedValue}</strong>
              <span className="hg-chart-readout-time">采样于 {activePoint.timeLabel}</span>
              {pinnedAt !== null && (
                <button
                  type="button"
                  className="hg-chart-unpin-btn"
                  onClick={() => setPinnedAt(null)}
                >
                  已锁定 · 点击解除
                </button>
              )}
            </>
          ) : (
            <span className="hg-chart-readout-time">
              每 {Math.max(1, Math.round(intervalSec / 60))} 分钟自动采样（最多保留 {maxPoints} 点）
            </span>
          )}
        </div>
      </div>

      {/* Recessed Well Canvas Container (--surface-recessed per UI_UX_DESIGN.md §4.1) */}
      <div id="historyChartWrap" className="hg-chart-recessed-well">
        {geometry.plottedPoints.length === 0 ? (
          <div id="historyEmpty" className="hg-chart-empty" role="status">
            暂无历史采样点（后台每 60 秒自动记录一次）
          </div>
        ) : (
          <svg
            id="historySvg"
            ref={svgRef}
            viewBox={`0 0 ${geometry.width} ${geometry.height}`}
            className="hg-chart-svg"
            role="img"
            tabIndex={0}
            aria-label={`24 小时 ${geometry.metric.label} 趋势图，共 ${geometry.plottedPoints.length} 个采样点`}
            onMouseMove={handleMouseMove}
            onMouseLeave={handleMouseLeave}
            onClick={handleClickOrTap}
            onKeyDown={handleKeyDown}
          >
            <defs>
              <linearGradient id={`area-${gradientId}`} x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor="var(--accent-primary)" stopOpacity="0.28" />
                <stop offset="100%" stopColor="var(--accent-primary)" stopOpacity="0.01" />
              </linearGradient>
            </defs>

            {/* Horizontal Reference Grid Lines */}
            {geometry.gridLines.map((line, idx) => (
              <g key={idx}>
                <line
                  x1={geometry.padLeft}
                  y1={line.y}
                  x2={geometry.width - geometry.padRight}
                  y2={line.y}
                  stroke="var(--border-hairline)"
                  strokeDasharray={idx === geometry.gridLines.length - 1 ? undefined : '4 4'}
                />
                <text
                  x={geometry.padLeft - 8}
                  y={line.y + 4}
                  textAnchor="end"
                  className="hg-chart-axis-text tabular-nums"
                >
                  {line.label}
                </text>
              </g>
            ))}

            {/* Area Fill & Primary Metric Curve (Segmented across missing-data gaps) */}
            <path d={geometry.areaPath} fill={`url(#area-${gradientId})`} />
            <path
              d={geometry.linePath}
              fill="none"
              stroke="var(--accent-primary)"
              strokeWidth="2.25"
              strokeLinecap="round"
              strokeLinejoin="round"
            />
            {geometry.segments
              .filter((seg) => seg.length === 1)
              .map((seg) => (
                <circle
                  key={seg[0].at}
                  cx={seg[0].x}
                  cy={seg[0].y}
                  r="3"
                  fill="var(--accent-primary)"
                />
              ))}

            {/* Crosshair & Active Sample Point Indicator */}
            {activePoint && (
              <g className="hg-chart-crosshair-group">
                <line
                  x1={activePoint.x}
                  y1={geometry.padTop}
                  x2={activePoint.x}
                  y2={geometry.height - geometry.padBottom}
                  stroke="var(--accent-telemetry)"
                  strokeWidth="1.25"
                  strokeDasharray="3 3"
                />
                <circle
                  cx={activePoint.x}
                  cy={activePoint.y}
                  r="5"
                  fill="var(--surface-glass-3)"
                  stroke={pinnedAt !== null ? 'var(--accent-telemetry)' : 'var(--accent-primary)'}
                  strokeWidth="2.5"
                />
              </g>
            )}

            {/* Time Axis Endpoints */}
            {geometry.plottedPoints.length > 0 && (
              <>
                <text
                  x={geometry.padLeft}
                  y={geometry.height - 8}
                  textAnchor="start"
                  className="hg-chart-axis-text tabular-nums"
                >
                  {geometry.plottedPoints[0].timeLabel}
                </text>
                {geometry.plottedPoints.length > 1 && (
                  <text
                    x={geometry.width - geometry.padRight}
                    y={geometry.height - 8}
                    textAnchor="end"
                    className="hg-chart-axis-text tabular-nums"
                  >
                    {geometry.plottedPoints[geometry.plottedPoints.length - 1].timeLabel}
                  </text>
                )}
              </>
            )}
          </svg>
        )}
      </div>

      {/* Summary Footer */}
      {geometry.plottedPoints.length > 0 && (
        <div className="hg-chart-summary-row tabular-nums">
          <span>采样点数：{geometry.plottedPoints.length}</span>
          <span>
            峰值：{geometry.metric.formatValue(geometry.maxValue)}
          </span>
          <span>
            谷值：{geometry.metric.formatValue(geometry.minValue)}
          </span>
          <span>
            最新：{geometry.latestPoint?.formattedValue ?? '--'}（支持悬停或点击锁定采样点）
          </span>
        </div>
      )}
    </div>
  );
};
