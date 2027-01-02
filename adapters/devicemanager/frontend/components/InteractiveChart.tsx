import React, { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { formatChartSliderValueText } from '../../../../frontend/src/lib/statusPillState';
import { SegmentedControl, type SegmentedOption } from '../../../../frontend/src/components/SegmentedControl';
import { StatusPill } from '../../../../frontend/src/components/StatusPill';
import {
  computeChartPopoverLayout,
  deriveChartGeometry,
  findNearestPointByX,
  HISTORY_METRICS,
  mapClientXToChartX,
  reconcileActiveInspectionPoint,
  type HistoryMetricKey,
  type HistoryPoint,
} from '../state/chartGeometry';
import { formatWallClockTime } from '../state/pollingAndFormat';

export interface InteractiveChartProps {
  points: ReadonlyArray<HistoryPoint>;
  activeMetric: HistoryMetricKey;
  onMetricChange: (next: HistoryMetricKey) => void;
  intervalSec?: number;
  maxPoints?: number;
}

const DEFAULT_CHART_WIDTH = 760;
const DESKTOP_CHART_HEIGHT = 230;
const MOBILE_CHART_HEIGHT = 195;
const DEFAULT_MAX_GAP_MS = 180_000;

const InteractiveChartBase: React.FC<InteractiveChartProps> = ({
  points,
  activeMetric,
  onMetricChange,
  intervalSec = 60,
  maxPoints = 1440,
}) => {
  const gradientId = useId().replace(/:/g, '');
  const wellRef = useRef<HTMLDivElement | null>(null);
  const canvasBoxRef = useRef<HTMLDivElement | null>(null);
  const svgRef = useRef<SVGSVGElement | null>(null);

  const [chartWidth, setChartWidth] = useState<number>(DEFAULT_CHART_WIDTH);
  const [chartHeight, setChartHeight] = useState<number>(() =>
    typeof window !== 'undefined' &&
    typeof window.matchMedia === 'function' &&
    window.matchMedia('(max-width: 480px)').matches
      ? MOBILE_CHART_HEIGHT
      : DESKTOP_CHART_HEIGHT,
  );
  // Preserve user-pinned and hovered/scrubbed sample timestamps cleanly
  const [pinnedAt, setPinnedAt] = useState<number | null>(null);
  const [hoveredAt, setHoveredAt] = useState<number | null>(null);
  const [sliderFocused, setSliderFocused] = useState<boolean>(false);

  const lastTouchActionAtRef = useRef<number>(0);

  const metricOptions: SegmentedOption[] = useMemo(
    () =>
      HISTORY_METRICS.map((m) => ({
        id: m.key,
        label: m.shortLabel,
      })),
    [],
  );

  // Sync compact height breakpoint with CSS `@media (max-width: 480px)` so SVG geometry never compresses vertically
  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
      return undefined;
    }
    const media = window.matchMedia('(max-width: 480px)');
    const syncHeight = () => setChartHeight(media.matches ? MOBILE_CHART_HEIGHT : DESKTOP_CHART_HEIGHT);
    syncHeight();
    media.addEventListener('change', syncHeight);
    return () => media.removeEventListener('change', syncHeight);
  }, []);

  // Observe persistent container well so ResizeObserver never detaches across empty-metric switches
  useEffect(() => {
    const well = wellRef.current;
    if (!well || typeof window === 'undefined') {
      return undefined;
    }
    const measure = () => {
      const target = canvasBoxRef.current;
      let nextWidth = Math.round(target?.getBoundingClientRect().width || target?.clientWidth || 0);
      if (!nextWidth) {
        const style = getComputedStyle(well);
        const padX = (parseFloat(style.paddingLeft) || 0) + (parseFloat(style.paddingRight) || 0);
        nextWidth = Math.round((well.getBoundingClientRect().width || well.clientWidth || 0) - padX);
      }
      if (nextWidth >= 120) {
        setChartWidth((prev) => (Math.abs(prev - nextWidth) >= 2 ? nextWidth : prev));
      }
    };
    measure();
    const observer =
      typeof ResizeObserver === 'function'
        ? new ResizeObserver(() => {
            measure();
          })
        : null;
    observer?.observe(well);
    window.addEventListener('resize', measure, { passive: true });
    return () => {
      observer?.disconnect();
      window.removeEventListener('resize', measure);
    };
  }, []);

  const maxGapMs =
    Number.isFinite(intervalSec) && intervalSec > 0
      ? Math.max(DEFAULT_MAX_GAP_MS, intervalSec * 1000 * 2.5)
      : DEFAULT_MAX_GAP_MS;

  const geometry = useMemo(
    () => deriveChartGeometry(points, activeMetric, chartWidth, chartHeight, maxGapMs),
    [points, activeMetric, chartWidth, chartHeight, maxGapMs],
  );

  const activePoint = useMemo(
    () => reconcileActiveInspectionPoint(geometry.plottedPoints, pinnedAt, hoveredAt),
    [geometry.plottedPoints, pinnedAt, hoveredAt],
  );

  const latestPoint = geometry.latestPoint;
  const isStorageChange = activeMetric === 'storageUsedBytes';
  const timeDomain = geometry.timeDomain;
  const singleTime = timeDomain && timeDomain[0] === timeDomain[1];

  const popoverLayout = useMemo(() => {
    if (!activePoint) {
      return null;
    }
    return computeChartPopoverLayout({
      dotX: activePoint.x,
      dotY: activePoint.y,
      chartWidth: geometry.width,
      chartHeight: geometry.height,
    });
  }, [activePoint, geometry.height, geometry.width]);

  const resolvePointFromClientX = useCallback(
    (clientX: number) => {
      const svgEl = svgRef.current;
      if (!svgEl || geometry.plottedPoints.length === 0) {
        return null;
      }
      const rect = svgEl.getBoundingClientRect();
      const viewBoxX = mapClientXToChartX(clientX, svgEl, rect, geometry.width);
      if (viewBoxX === null) {
        return null;
      }
      return findNearestPointByX(geometry.plottedPoints, viewBoxX);
    },
    [geometry.plottedPoints, geometry.width],
  );

  // Native non-passive touch scrubbing inside canvas box: vertical swipe still scrolls page & keeps pin;
  // horizontal swipe captures touch to live-preview samples and locks on release.
  useEffect(() => {
    const boxEl = canvasBoxRef.current;
    if (!boxEl || geometry.plottedPoints.length === 0) {
      return undefined;
    }

    let touchState: {
      identifier: number;
      startX: number;
      startY: number;
      lastX: number;
      mode: 'undecided' | 'horizontal_scrub' | 'vertical_scroll';
    } | null = null;

    const findTrackedTouch = (touches: TouchList, id: number): Touch | null => {
      for (let i = 0; i < touches.length; i += 1) {
        if (touches[i].identifier === id) {
          return touches[i];
        }
      }
      return null;
    };

    const handleTouchStart = (event: TouchEvent) => {
      if (event.touches.length !== 1) {
        return;
      }
      const touch = event.touches[0];
      touchState = {
        identifier: touch.identifier,
        startX: touch.clientX,
        startY: touch.clientY,
        lastX: touch.clientX,
        mode: 'undecided',
      };
      lastTouchActionAtRef.current = Date.now();
    };

    const handleTouchMove = (event: TouchEvent) => {
      if (!touchState) {
        return;
      }
      const touch =
        findTrackedTouch(event.touches, touchState.identifier) ??
        findTrackedTouch(event.changedTouches, touchState.identifier);
      if (!touch) {
        return;
      }
      const dx = Math.abs(touch.clientX - touchState.startX);
      const dy = Math.abs(touch.clientY - touchState.startY);

      if (touchState.mode === 'undecided') {
        if (dy >= 8 && dy > dx) {
          touchState.mode = 'vertical_scroll';
          return;
        }
        if (dx >= 6 && dx >= dy) {
          touchState.mode = 'horizontal_scrub';
          setPinnedAt(null);
        }
      }

      if (touchState.mode === 'horizontal_scrub') {
        event.preventDefault();
        touchState.lastX = touch.clientX;
        const nearest = resolvePointFromClientX(touch.clientX);
        if (nearest) {
          setHoveredAt(nearest.at);
        }
      }
    };

    const handleTouchEndOrCancel = (event: TouchEvent) => {
      if (!touchState) {
        return;
      }
      const current = touchState;
      const touch = findTrackedTouch(event.changedTouches, current.identifier);
      const releaseX = touch ? touch.clientX : current.lastX;
      touchState = null;
      lastTouchActionAtRef.current = Date.now();

      if (current.mode === 'vertical_scroll') {
        return;
      }
      if (event.type === 'touchend') {
        const nearest = resolvePointFromClientX(releaseX);
        if (nearest) {
          setPinnedAt(nearest.at);
          setHoveredAt(null);
        }
      } else {
        setHoveredAt(null);
      }
    };

    boxEl.addEventListener('touchstart', handleTouchStart, { passive: true });
    boxEl.addEventListener('touchmove', handleTouchMove, { passive: false });
    boxEl.addEventListener('touchend', handleTouchEndOrCancel, { passive: true });
    boxEl.addEventListener('touchcancel', handleTouchEndOrCancel, { passive: true });
    return () => {
      boxEl.removeEventListener('touchstart', handleTouchStart);
      boxEl.removeEventListener('touchmove', handleTouchMove);
      boxEl.removeEventListener('touchend', handleTouchEndOrCancel);
      boxEl.removeEventListener('touchcancel', handleTouchEndOrCancel);
    };
  }, [geometry.plottedPoints.length, resolvePointFromClientX]);

  // Dismiss locked / preview popover when explicitly clicking or tapping blank space outside the chart well
  // (vertical page scrolling outside or over the chart NEVER unlocks the popover).
  const isInspecting = pinnedAt !== null || hoveredAt !== null;
  useEffect(() => {
    if (!isInspecting) {
      return undefined;
    }
    const wellEl = wellRef.current;
    if (!wellEl || typeof document === 'undefined') {
      return undefined;
    }
    let outsideTouch: { id: number; startX: number; startY: number; moved: boolean } | null = null;

    const isInsideWell = (event: Event): boolean => {
      const path = typeof event.composedPath === 'function' ? event.composedPath() : [];
      if (path.length > 0) {
        return path.includes(wellEl);
      }
      const target = event.target as Node | null;
      return Boolean(target && wellEl.contains(target));
    };

    const handlePointerDown = (event: PointerEvent) => {
      if (event.pointerType === 'touch') {
        return;
      }
      if (!isInsideWell(event)) {
        setPinnedAt(null);
        setHoveredAt(null);
      }
    };

    const handleTouchStart = (event: TouchEvent) => {
      if (event.touches.length !== 1 || isInsideWell(event)) {
        outsideTouch = null;
        return;
      }
      const touch = event.touches[0];
      outsideTouch = {
        id: touch.identifier,
        startX: touch.clientX,
        startY: touch.clientY,
        moved: false,
      };
    };

    const handleTouchMove = (event: TouchEvent) => {
      if (!outsideTouch) {
        return;
      }
      for (let i = 0; i < event.touches.length; i += 1) {
        const touch = event.touches[i];
        if (touch.identifier === outsideTouch.id) {
          if (
            Math.abs(touch.clientX - outsideTouch.startX) > 10 ||
            Math.abs(touch.clientY - outsideTouch.startY) > 10
          ) {
            outsideTouch.moved = true;
          }
          break;
        }
      }
    };

    const handleTouchEnd = (event: TouchEvent) => {
      if (!outsideTouch) {
        return;
      }
      const tracked = outsideTouch;
      outsideTouch = null;
      if (!tracked.moved && !isInsideWell(event)) {
        setPinnedAt(null);
        setHoveredAt(null);
      }
    };

    document.addEventListener('pointerdown', handlePointerDown as EventListener, true);
    document.addEventListener('touchstart', handleTouchStart as EventListener, {
      capture: true,
      passive: true,
    });
    document.addEventListener('touchmove', handleTouchMove as EventListener, {
      capture: true,
      passive: true,
    });
    document.addEventListener('touchend', handleTouchEnd as EventListener, {
      capture: true,
      passive: true,
    });
    return () => {
      document.removeEventListener('pointerdown', handlePointerDown as EventListener, true);
      document.removeEventListener('touchstart', handleTouchStart as EventListener, true);
      document.removeEventListener('touchmove', handleTouchMove as EventListener, true);
      document.removeEventListener('touchend', handleTouchEnd as EventListener, true);
    };
  }, [isInspecting]);

  const handleMouseMove = (event: React.MouseEvent<SVGSVGElement>) => {
    if (Date.now() - lastTouchActionAtRef.current < 400) {
      return;
    }
    if (pinnedAt !== null) {
      return;
    }
    const nearest = resolvePointFromClientX(event.clientX);
    if (nearest) {
      setHoveredAt(nearest.at);
    }
  };

  const handleMouseLeave = () => {
    if (pinnedAt === null) {
      setHoveredAt(null);
    }
  };

  const handleClick = (event: React.MouseEvent<SVGSVGElement>) => {
    if (Date.now() - lastTouchActionAtRef.current < 400) {
      return;
    }
    const nearest = resolvePointFromClientX(event.clientX);
    if (!nearest) {
      return;
    }
    setHoveredAt(null);
    setPinnedAt(nearest.at);
  };

  const handleKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    if (geometry.plottedPoints.length === 0) {
      return;
    }
    const currentIdx = activePoint
      ? geometry.plottedPoints.findIndex((pt) => pt.at === activePoint.at)
      : geometry.plottedPoints.length - 1;
    if (event.key === 'ArrowLeft' || event.key === 'ArrowDown') {
      event.preventDefault();
      const nextIdx = Math.max(0, currentIdx - 1);
      setSliderFocused(true);
      setHoveredAt(null);
      setPinnedAt(geometry.plottedPoints[nextIdx].at);
    } else if (event.key === 'ArrowRight' || event.key === 'ArrowUp') {
      event.preventDefault();
      const nextIdx = Math.min(geometry.plottedPoints.length - 1, currentIdx + 1);
      setSliderFocused(true);
      setHoveredAt(null);
      setPinnedAt(geometry.plottedPoints[nextIdx].at);
    } else if (event.key === 'Home') {
      event.preventDefault();
      setSliderFocused(true);
      setHoveredAt(null);
      setPinnedAt(geometry.plottedPoints[0].at);
    } else if (event.key === 'End') {
      event.preventDefault();
      setSliderFocused(true);
      setHoveredAt(null);
      setPinnedAt(geometry.plottedPoints[geometry.plottedPoints.length - 1].at);
    } else if (event.key === 'Escape') {
      setPinnedAt(null);
      setHoveredAt(null);
    }
  };

  const sliderPoint =
    activePoint ?? latestPoint ?? geometry.plottedPoints[geometry.plottedPoints.length - 1] ?? null;
  const sliderIndex = sliderPoint
    ? Math.max(
        0,
        geometry.plottedPoints.findIndex((pt) => pt.at === sliderPoint.at),
      )
    : 0;
  const sliderPosition = geometry.plottedPoints.length > 0 ? sliderIndex + 1 : 0;
  const sliderValueText = sliderPoint
    ? formatChartSliderValueText({
        position: sliderPosition,
        total: geometry.plottedPoints.length,
        timeLabel: sliderPoint.timeLabel,
        metricLabel: geometry.metric.label,
        formattedValue: sliderPoint.formattedValue,
        pinned: pinnedAt !== null,
      })
    : undefined;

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
          {latestPoint ? (
            <>
              <span className="hg-chart-readout-metric">最新 {geometry.metric.label}</span>
              <strong className="hg-chart-readout-val">{latestPoint.formattedValue}</strong>
              <span className="hg-chart-readout-time">采样于 {latestPoint.timeLabel}</span>
            </>
          ) : (
            <span className="hg-chart-readout-time">
              每 {Math.max(1, Math.round(intervalSec / 60))} 分钟自动采样（最多保留 {maxPoints} 点）
            </span>
          )}
        </div>
      </div>

      {isStorageChange && (
        <div className="hg-chart-readout-time">
          以最近 24 小时内首个有效读数{geometry.plottedPoints[0] && `（${geometry.plottedPoints[0].timeLabel}）`}为基准，正值表示占用增加，负值表示空间释放。
        </div>
      )}

      {/* Recessed Well Canvas Container */}
      <div id="historyChartWrap" ref={wellRef} className="hg-chart-recessed-well">
        {geometry.plottedPoints.length === 0 ? (
          <div id="historyEmpty" className="hg-chart-empty" role="status">
            暂无历史采样点（后台每 60 秒自动记录一次）
          </div>
        ) : (
          <div ref={canvasBoxRef} className="hg-chart-canvas-wrap">
            <div
              className="hg-chart-slider"
              role="slider"
              tabIndex={0}
              aria-label={`24 小时 ${geometry.metric.label} 趋势图，共 ${geometry.plottedPoints.length} 个采样点`}
              aria-orientation="horizontal"
              aria-valuemin={1}
              aria-valuemax={geometry.plottedPoints.length}
              aria-valuenow={sliderPosition}
              aria-valuetext={sliderValueText}
              onKeyDown={handleKeyDown}
              onFocus={() => setSliderFocused(true)}
              onBlur={() => setSliderFocused(false)}
            >
              <svg
                id="historySvg"
                ref={svgRef}
                viewBox={`0 0 ${geometry.width} ${geometry.height}`}
                style={{ width: '100%', height: `${geometry.height}px` }}
                className="hg-chart-svg"
                aria-hidden="true"
                onMouseMove={handleMouseMove}
                onMouseLeave={handleMouseLeave}
                onClick={handleClick}
              >
            <defs>
              <linearGradient id={`area-${gradientId}`} x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor="var(--accent-primary)" stopOpacity="0.28" />
                <stop offset="100%" stopColor="var(--accent-primary)" stopOpacity="0.01" />
              </linearGradient>
            </defs>

            {/* Horizontal Reference Grid Lines */}
            {geometry.gridLines.map((line, idx) => {
              const zeroLine = isStorageChange && line.value === 0;
              return (
                <g key={idx}>
                  <line
                    x1={geometry.padLeft}
                    y1={line.y}
                    x2={geometry.width - geometry.padRight}
                    y2={line.y}
                    stroke={zeroLine ? 'var(--text-muted)' : 'var(--border-hairline)'}
                    strokeWidth={zeroLine ? 1.5 : 1}
                    strokeDasharray={zeroLine || idx === geometry.gridLines.length - 1 ? undefined : '4 4'}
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
              );
            })}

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
                {pinnedAt !== null ? (
                  <circle
                    cx={activePoint.x}
                    cy={activePoint.y}
                    r="9"
                    fill="none"
                    stroke="var(--accent-telemetry)"
                    strokeWidth="1.5"
                    strokeDasharray="3 2"
                    data-testid="chart-locked-ring"
                  />
                ) : null}
                <circle
                  cx={activePoint.x}
                  cy={activePoint.y}
                  r="5"
                  fill="var(--surface-glass-3)"
                  stroke={pinnedAt !== null ? 'var(--accent-telemetry)' : 'var(--accent-primary)'}
                  strokeWidth="2.5"
                />
                {pinnedAt !== null ? (
                  <circle
                    cx={activePoint.x}
                    cy={activePoint.y}
                    r="2"
                    fill="var(--accent-telemetry)"
                  />
                ) : null}
              </g>
            )}

            {/* Time Axis Endpoints */}
            {timeDomain && (
              <>
                <text
                  x={singleTime ? (geometry.padLeft + geometry.width - geometry.padRight) / 2 : geometry.padLeft}
                  y={geometry.height - 8}
                  textAnchor={singleTime ? 'middle' : 'start'}
                  className="hg-chart-axis-text tabular-nums"
                >
                  {formatWallClockTime(timeDomain[0])}
                </text>
                {!singleTime && (
                  <text
                    x={geometry.width - geometry.padRight}
                    y={geometry.height - 8}
                    textAnchor="end"
                    className="hg-chart-axis-text tabular-nums"
                  >
                    {formatWallClockTime(timeDomain[1])}
                  </text>
                )}
              </>
            )}
            </svg>
            </div>

            {activePoint && popoverLayout ? (
              <div
                className={`hg-chart-popover is-${popoverLayout.placement} hg-tabular-nums`}
                style={{
                  left: `${popoverLayout.leftPx}px`,
                  top: `${popoverLayout.topPx}px`,
                }}
                role={sliderFocused ? undefined : 'status'}
                data-testid="chart-inspection-popover"
              >
              <div className="hg-chart-popover-head">
                <span className="hg-chart-popover-metric">{geometry.metric.label}</span>
                {pinnedAt !== null ? (
                  <StatusPill
                    mode="static"
                    className="hg-chart-popover-lock-badge"
                    testId="chart-popover-lock-badge"
                  >
                    <span className="hg-chart-popover-lock-dot" aria-hidden="true" />
                    <span>已锁定</span>
                  </StatusPill>
                ) : null}
              </div>
              <div className="hg-chart-popover-val">{activePoint.formattedValue}</div>
              <div className="hg-chart-popover-time">采样于 {activePoint.timeLabel}</div>
            </div>
          ) : null}
          </div>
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
            最新：{geometry.latestPoint?.formattedValue ?? '--'}
          </span>
        </div>
      )}
    </div>
  );
};

export const InteractiveChart = React.memo(InteractiveChartBase);
InteractiveChart.displayName = 'InteractiveChart';
