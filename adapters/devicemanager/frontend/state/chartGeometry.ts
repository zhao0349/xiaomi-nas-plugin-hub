import { formatBytes, formatRateBps, formatWallClockTime } from './pollingAndFormat';

export type HistoryMetricKey =
  | 'cpuPercent'
  | 'memoryPercent'
  | 'storageUsedBytes'
  | 'maxTempCelsius'
  | 'maxFanRpm'
  | 'networkBps'
  | 'diskIoBps';

export interface HistoryPoint {
  at: number;
  cpuPercent: number | null;
  memoryPercent: number | null;
  storagePercent: number | null;
  storageUsedBytes?: number | null;
  maxTempCelsius: number | null;
  maxFanRpm?: number | null;
  networkBps: number | null;
  diskIoBps: number | null;
}

function isSameHistoryPoint(a: HistoryPoint, b: HistoryPoint): boolean {
  return (
    a.at === b.at &&
    a.cpuPercent === b.cpuPercent &&
    a.memoryPercent === b.memoryPercent &&
    a.storagePercent === b.storagePercent &&
    (a.storageUsedBytes ?? null) === (b.storageUsedBytes ?? null) &&
    a.maxTempCelsius === b.maxTempCelsius &&
    (a.maxFanRpm ?? null) === (b.maxFanRpm ?? null) &&
    a.networkBps === b.networkBps &&
    a.diskIoBps === b.diskIoBps
  );
}

function areHistoryPointsEqual(
  a: ReadonlyArray<HistoryPoint>,
  b: ReadonlyArray<HistoryPoint>,
): boolean {
  if (a === b) {
    return true;
  }
  if (a.length !== b.length) {
    return false;
  }
  if (a.length === 0) {
    return true;
  }
  if (!isSameHistoryPoint(a[a.length - 1], b[b.length - 1])) {
    return false;
  }
  for (let i = 0; i < a.length - 1; i += 1) {
    if (!isSameHistoryPoint(a[i], b[i])) {
      return false;
    }
  }
  return true;
}

/**
 * Merges incoming `/api/details` history points into the client buffer while:
 * - Preserving the exact `prevPoints` array reference when zero new points arrive
 *   or when a full fallback snapshot matches the existing buffer.
 * - Appending server-verified contiguous incremental points in exact server order
 *   and trimming to `maxPoints`.
 */
export function mergeHistoryPoints(
  prevPoints: HistoryPoint[],
  incomingPoints: ReadonlyArray<HistoryPoint> | null | undefined,
  options?: { incremental?: boolean; maxPoints?: number },
): HistoryPoint[] {
  const incoming = Array.isArray(incomingPoints) ? incomingPoints : [];
  const rawLimit = options?.maxPoints;
  const limit =
    rawLimit !== undefined && Number.isFinite(rawLimit) && rawLimit >= 0
      ? Math.floor(rawLimit)
      : 1440;

  if (options?.incremental === true) {
    if (limit === 0) {
      return prevPoints.length === 0 ? prevPoints : [];
    }
    if (incoming.length === 0) {
      return prevPoints.length <= limit ? prevPoints : prevPoints.slice(-limit);
    }
    const combined = [...prevPoints, ...incoming];
    return combined.length > limit ? combined.slice(-limit) : combined;
  }

  const next = limit === 0 ? [] : incoming.length > limit ? incoming.slice(-limit) : incoming;
  if (areHistoryPointsEqual(prevPoints, next)) {
    return prevPoints;
  }
  return Array.isArray(next) ? [...next] : [];
}

export interface HistoryMetricMeta {
  key: HistoryMetricKey;
  label: string;
  shortLabel: string;
  formatValue: (value: number | null | undefined) => string;
  isPercentage: boolean;
}

export const HISTORY_METRICS: ReadonlyArray<HistoryMetricMeta> = [
  {
    key: 'cpuPercent',
    label: 'CPU 使用率',
    shortLabel: 'CPU',
    formatValue: (v) => (v === null || v === undefined ? '不可用' : `${Number(v).toFixed(1)}%`),
    isPercentage: true,
  },
  {
    key: 'memoryPercent',
    label: '内存占用',
    shortLabel: '内存',
    formatValue: (v) => (v === null || v === undefined ? '不可用' : `${Number(v).toFixed(1)}%`),
    isPercentage: true,
  },
  {
    key: 'storageUsedBytes',
    label: '存储池已用空间变化',
    shortLabel: '存储变化',
    formatValue: (v) => {
      if (v == null) return '不可用';
      const sign = v > 0 ? '+' : v < 0 ? '-' : '';
      return `${sign}${formatBytes(Math.abs(v))}`;
    },
    isPercentage: false,
  },
  {
    key: 'maxTempCelsius',
    label: '最高温度',
    shortLabel: '温度',
    formatValue: (v) => (v === null || v === undefined ? '不可用' : `${Number(v).toFixed(1)}°C`),
    isPercentage: false,
  },
  {
    key: 'maxFanRpm',
    label: '最高风扇转速',
    shortLabel: '风扇转速',
    formatValue: (rpm) => (rpm == null ? '无数据' : `${Math.round(rpm)} RPM`),
    isPercentage: false,
  },
  {
    key: 'networkBps',
    label: '网络总吞吐',
    shortLabel: '网络吞吐',
    formatValue: (v) => formatRateBps(v),
    isPercentage: false,
  },
  {
    key: 'diskIoBps',
    label: '磁盘总吞吐',
    shortLabel: '磁盘 I/O',
    formatValue: (v) => formatRateBps(v),
    isPercentage: false,
  },
];

export function getHistoryMetricMeta(metric: HistoryMetricKey): HistoryMetricMeta {
  return HISTORY_METRICS.find((m) => m.key === metric) ?? HISTORY_METRICS[0];
}

export interface PlottedHistoryPoint {
  index: number;
  at: number;
  timeLabel: string;
  value: number;
  formattedValue: string;
  x: number;
  y: number;
}

export interface ChartGridLine {
  y: number;
  value: number;
  label: string;
}

export interface ChartGeometry {
  metric: HistoryMetricMeta;
  width: number;
  height: number;
  padLeft: number;
  padRight: number;
  padTop: number;
  padBottom: number;
  plottedPoints: PlottedHistoryPoint[];
  segments: PlottedHistoryPoint[][];
  linePath: string;
  polylinePoints: string;
  areaPath: string;
  gridLines: ChartGridLine[];
  timeDomain: [number, number] | null;
  minValue: number | null;
  maxValue: number | null;
  latestPoint: PlottedHistoryPoint | null;
}

function storageHistoryWindow(points: ReadonlyArray<HistoryPoint>): HistoryPoint[] {
  const dated = points.filter(p => Number.isFinite(p.at) && p.at > 0).sort((a, b) => a.at - b.at);
  const latestAt = dated[dated.length - 1]?.at ?? 0;
  const startAt = latestAt - 24 * 60 * 60 * 1000;
  return dated.filter(p => p.at >= startAt);
}

/**
 * Computes 24-hour SVG chart geometry:
 * - Positions X coordinates proportionally by actual timestamp `(at - domainStartAt) / (domainEndAt - domainStartAt)`
 *   so sampling outages or uneven intervals are accurately represented on the horizontal time axis.
 * - Splits the curve and gradient area fill into contiguous `segments` whenever a metric sample is `null`
 *   or when the timestamp gap between adjacent samples exceeds `maxGapMs` (default 180s for 60s sampling).
 */
export function deriveChartGeometry(
  points: ReadonlyArray<HistoryPoint>,
  metricKey: HistoryMetricKey,
  width = 760,
  height = 240,
  maxGapMs = 180_000,
): ChartGeometry {
  const metric = getHistoryMetricMeta(metricKey);
  const isStorageChange = metricKey === 'storageUsedBytes';
  const padLeft = isStorageChange ? 76 : 56;
  const padRight = 20;
  const padTop = 20;
  const padBottom = 32;
  const plotW = Math.max(1, width - padLeft - padRight);
  const plotH = Math.max(1, height - padTop - padBottom);

  interface ValidSampleEntry {
    at: number;
    value: number;
    hasGapBefore: boolean;
  }

  const valid: ValidSampleEntry[] = [];
  const allValidTimestamps: number[] = [];
  let sawMissingSinceLastValid = false;
  let baselineBytes: number | null = null;

  for (const pt of isStorageChange ? storageHistoryWindow(points) : points) {
    const atNum = Number(pt.at);
    const hasValidAt = Number.isFinite(atNum) && atNum > 0;
    if (hasValidAt) {
      allValidTimestamps.push(atNum);
    }
    const raw: unknown = pt[metricKey];
    const numVal =
      typeof raw === 'number'
        ? raw
        : typeof raw === 'string' && raw.trim() !== ''
          ? Number(raw)
          : NaN;
    const hasValue = Number.isFinite(numVal) && (!isStorageChange || numVal >= 0);
    if (!hasValue) {
      if (valid.length > 0) {
        sawMissingSinceLastValid = true;
      }
      continue;
    }
    const prev = valid.length > 0 ? valid[valid.length - 1] : null;
    const timeGapExceeded =
      prev !== null &&
      hasValidAt &&
      Number.isFinite(prev.at) &&
      prev.at > 0 &&
      (atNum - prev.at > maxGapMs || atNum < prev.at);
    let value = numVal;
    if (isStorageChange) {
      baselineBytes ??= numVal;
      value -= baselineBytes;
    }
    valid.push({
      at: atNum,
      value,
      hasGapBefore: prev !== null && (sawMissingSinceLastValid || timeGapExceeded),
    });
    sawMissingSinceLastValid = false;
  }

  if (valid.length === 0) {
    return {
      metric,
      width,
      height,
      padLeft,
      padRight,
      padTop,
      padBottom,
      plottedPoints: [],
      segments: [],
      linePath: '',
      polylinePoints: '',
      areaPath: '',
      gridLines: [],
      timeDomain: null,
      minValue: null,
      maxValue: null,
      latestPoint: null,
    };
  }

  const rawMin = Math.min(...valid.map((v) => v.value));
  const rawMax = Math.max(...valid.map((v) => v.value));
  let minBound = metric.isPercentage ? 0 : Math.min(0, rawMin);
  let maxBound = metric.isPercentage
    ? 100
    : rawMax <= minBound
      ? minBound + 10
      : rawMax * 1.1;
  if (isStorageChange) {
    maxBound = Math.max(500 * 1024 ** 2, Math.abs(rawMin), Math.abs(rawMax));
    minBound = -maxBound;
  }
  const span = Math.max(1e-6, maxBound - minBound);

  const domainStartAt =
    allValidTimestamps.length > 0 ? Math.min(...allValidTimestamps) : valid[0].at;
  const domainEndAt =
    allValidTimestamps.length > 0
      ? Math.max(...allValidTimestamps)
      : valid[valid.length - 1].at;
  const timeSpanMs = domainEndAt - domainStartAt;
  const useTimestampAxis = Number.isFinite(timeSpanMs) && timeSpanMs > 0;

  const plottedPoints: PlottedHistoryPoint[] = valid.map((item, idx) => {
    const ratioX =
      valid.length === 1 && !useTimestampAxis
        ? 0.5
        : useTimestampAxis && Number.isFinite(item.at) && item.at > 0
          ? Math.max(0, Math.min(1, (item.at - domainStartAt) / timeSpanMs))
          : valid.length === 1
            ? 0.5
            : idx / (valid.length - 1);
    const ratioY = Math.max(0, Math.min(1, (item.value - minBound) / span));
    const x = Number((padLeft + ratioX * plotW).toFixed(1));
    const y = Number((padTop + plotH - ratioY * plotH).toFixed(1));
    return {
      index: idx,
      at: item.at,
      timeLabel: formatWallClockTime(item.at, true),
      value: item.value,
      formattedValue: metric.formatValue(item.value),
      x,
      y,
    };
  });

  const segments: PlottedHistoryPoint[][] = [];
  for (let i = 0; i < plottedPoints.length; i += 1) {
    if (i === 0 || valid[i].hasGapBefore) {
      segments.push([plottedPoints[i]]);
    } else {
      segments[segments.length - 1].push(plottedPoints[i]);
    }
  }

  const polylinePoints = plottedPoints.map((pt) => `${pt.x},${pt.y}`).join(' ');
  const baselineY = Number((padTop + (isStorageChange ? plotH / 2 : plotH)).toFixed(1));

  const linePath = segments
    .map((seg) => {
      if (seg.length === 1) {
        return `M ${seg[0].x} ${seg[0].y} L ${seg[0].x} ${seg[0].y}`;
      }
      return `M ${seg[0].x} ${seg[0].y} ${seg
        .slice(1)
        .map((pt) => `L ${pt.x} ${pt.y}`)
        .join(' ')}`;
    })
    .join(' ');

  const firstPt = plottedPoints[0];
  const lastPt = plottedPoints[plottedPoints.length - 1];
  const areaPath =
    plottedPoints.length === 1 && !useTimestampAxis
      ? `M ${padLeft} ${firstPt.y} L ${width - padRight} ${firstPt.y} L ${width - padRight} ${baselineY} L ${padLeft} ${baselineY} Z`
      : segments
          .map((seg) => {
            if (seg.length === 1) {
              const x0 = Math.max(padLeft, Number((seg[0].x - 1).toFixed(1)));
              const x1 = Math.min(width - padRight, Number((seg[0].x + 1).toFixed(1)));
              return `M ${x0} ${baselineY} L ${x0} ${seg[0].y} L ${x1} ${seg[0].y} L ${x1} ${baselineY} Z`;
            }
            const segFirst = seg[0];
            const segLast = seg[seg.length - 1];
            const cmds = seg.map((pt) => `L ${pt.x} ${pt.y}`).join(' ');
            return `M ${segFirst.x} ${baselineY} ${cmds} L ${segLast.x} ${baselineY} Z`;
          })
          .join(' ');

  const steps = 4;
  const gridLines: ChartGridLine[] = [];
  for (let i = 0; i <= steps; i += 1) {
    const ratio = i / steps;
    const val = maxBound - ratio * span;
    const y = Number((padTop + ratio * plotH).toFixed(1));
    gridLines.push({
      y,
      value: val,
      label: metric.formatValue(val),
    });
  }

  return {
    metric,
    width,
    height,
    padLeft,
    padRight,
    padTop,
    padBottom,
    plottedPoints,
    segments,
    linePath,
    polylinePoints,
    areaPath,
    gridLines,
    timeDomain: allValidTimestamps.length > 0 ? [domainStartAt, domainEndAt] : null,
    minValue: rawMin,
    maxValue: rawMax,
    latestPoint: lastPt,
  };
}

/**
 * Resolves only an actively hovered, touched, or pinned point for floating popover inspection.
 * Returns null when nothing is hovered or pinned (e.g. dismissed by clicking outside).
 */
export function reconcileActiveInspectionPoint(
  plottedPoints: ReadonlyArray<PlottedHistoryPoint>,
  pinnedAt: number | null,
  hoveredAt: number | null,
): PlottedHistoryPoint | null {
  if (plottedPoints.length === 0) {
    return null;
  }
  const targetAt = hoveredAt ?? pinnedAt;
  if (targetAt === null) {
    return null;
  }
  const exact = plottedPoints.find((pt) => pt.at === targetAt);
  if (exact) {
    return exact;
  }
  let closest: PlottedHistoryPoint | null = null;
  let minDiff = Infinity;
  for (const pt of plottedPoints) {
    const diff = Math.abs(pt.at - targetAt);
    if (diff < minDiff) {
      minDiff = diff;
      closest = pt;
    }
  }
  if (closest && minDiff <= 90_000) {
    return closest;
  }
  return null;
}

export interface SvgScreenTransformable {
  getScreenCTM?: () => {
    inverse: () => { a: number; b?: number; c?: number; d?: number; e: number; f?: number };
  } | null;
  createSVGPoint?: () => {
    x: number;
    y: number;
    matrixTransform: (matrix?: DOMMatrixInit) => { x: number; y: number };
  };
  getBoundingClientRect?: () => { left: number; width: number };
}

/**
 * Converts clientX into SVG viewBox X coordinates, using `getScreenCTM().inverse()` when
 * available to prevent drift under dynamic aspect scaling, with bounding-rect fallback.
 */
export function mapClientXToChartX(
  clientX: number,
  svgEl: SvgScreenTransformable | null,
  fallbackRect?: { left: number; width: number } | null,
  viewBoxWidth = 760,
): number | null {
  if (!Number.isFinite(clientX) || !Number.isFinite(viewBoxWidth) || viewBoxWidth <= 0) {
    return null;
  }
  try {
    const ctm = svgEl?.getScreenCTM?.();
    if (ctm && typeof ctm.inverse === 'function') {
      const inv = ctm.inverse();
      if (svgEl && typeof svgEl.createSVGPoint === 'function') {
        const pt = svgEl.createSVGPoint();
        pt.x = clientX;
        pt.y = 0;
        const mapped = pt.matrixTransform(inv);
        if (Number.isFinite(mapped?.x)) {
          return Math.max(0, Math.min(viewBoxWidth, mapped.x));
        }
      }
      if (Number.isFinite(inv?.a) && Number.isFinite(inv?.e)) {
        const mappedX = inv.a * clientX + inv.e;
        if (Number.isFinite(mappedX)) {
          return Math.max(0, Math.min(viewBoxWidth, mappedX));
        }
      }
    }
  } catch {
    // Non-invertible CTM fallback uses bounding rect below
  }

  const rect = fallbackRect ?? svgEl?.getBoundingClientRect?.() ?? null;
  if (!rect || !Number.isFinite(rect.width) || rect.width <= 0 || !Number.isFinite(rect.left)) {
    return null;
  }
  const ratio = (clientX - rect.left) / rect.width;
  return Math.max(0, Math.min(viewBoxWidth, ratio * viewBoxWidth));
}

export interface ChartPopoverLayout {
  leftPx: number;
  topPx: number;
  placement: 'above' | 'below';
}

export function computeChartPopoverLayout(params: {
  dotX: number;
  dotY: number;
  chartWidth: number;
  chartHeight: number;
  popoverWidth?: number;
  popoverHeight?: number;
  edgeMargin?: number;
}): ChartPopoverLayout {
  const safeWidth = Number.isFinite(params.chartWidth) ? Math.max(120, params.chartWidth) : 760;
  const safeHeight = Number.isFinite(params.chartHeight) ? Math.max(100, params.chartHeight) : 230;
  const popW = Number.isFinite(params.popoverWidth) ? Math.max(80, params.popoverWidth!) : 164;
  const popH = Number.isFinite(params.popoverHeight) ? Math.max(40, params.popoverHeight!) : 64;
  const margin = Number.isFinite(params.edgeMargin) ? Math.max(0, params.edgeMargin!) : 6;
  const dotGap = 12;

  const dotX = Number.isFinite(params.dotX) ? params.dotX : safeWidth / 2;
  const dotY = Number.isFinite(params.dotY) ? params.dotY : safeHeight / 2;

  const maxLeft = Math.max(margin, safeWidth - popW - margin);
  const leftPx = Math.round(Math.max(margin, Math.min(maxLeft, dotX - popW / 2)));

  const aboveTop = dotY - dotGap - popH;
  if (aboveTop >= margin) {
    return {
      leftPx,
      topPx: Math.round(aboveTop),
      placement: 'above',
    };
  }
  const maxTop = Math.max(margin, safeHeight - popH - margin);
  const belowTop = Math.min(maxTop, dotY + dotGap);
  return {
    leftPx,
    topPx: Math.round(Math.max(margin, belowTop)),
    placement: 'below',
  };
}

export function findNearestPointByX(
  plottedPoints: ReadonlyArray<PlottedHistoryPoint>,
  targetX: number,
): PlottedHistoryPoint | null {
  if (plottedPoints.length === 0) {
    return null;
  }
  let best = plottedPoints[0];
  let bestDist = Math.abs(best.x - targetX);
  for (let i = 1; i < plottedPoints.length; i += 1) {
    const candidate = plottedPoints[i];
    const dist = Math.abs(candidate.x - targetX);
    if (dist < bestDist) {
      best = candidate;
      bestDist = dist;
    }
  }
  return best;
}
