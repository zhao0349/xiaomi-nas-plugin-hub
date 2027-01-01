import { useEffect, useMemo, useReducer, useRef, useState } from 'react';
import { formatClockTime } from '../../lib/nvrState';

export interface CoverageRange {
  startTime: string;
  endTime: string;
}

export type CoverageLoaderResult =
  | CoverageRange[]
  | { coverage: CoverageRange[]; motionEvents?: CoverageRange[] };

export type CoverageLoader = (
  fromMs: number, toMs: number, signal: AbortSignal,
) => Promise<CoverageLoaderResult>;

const MINUTE = 60_000;
const HOUR = 60 * MINUTE;
const DAY = 24 * HOUR;

export const clamp = (value: number, min: number, max: number) => Math.max(min, Math.min(max, value));

export function axisScale(width: number, labelWidth: number, zoom: number) {
  // A major tick reserves the measured HH:mm:ss width and breathing room on both sides.
  const slots = Math.max(2, width / (labelWidth + 24));
  const widest = Math.min(DAY, 30 * MINUTE * slots * Math.max(1, slots / 6));
  const closest = slots * 5_000;
  const span = widest * (closest / widest) ** zoom;
  const intervals = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600];
  const tick = (intervals.find((seconds) => seconds * 1000 >= span / slots - 1) ?? 21600) * 1000;
  return { span, tick };
}

export function deviceDate(ms: number, zone: string | null | undefined, offset: number) {
  if (zone) {
    try { return new Intl.DateTimeFormat('sv-SE', { timeZone: zone, year: 'numeric', month: '2-digit', day: '2-digit' }).format(ms); }
    catch { /* The firmware may expose a fixed offset without an IANA name. */ }
  }
  return new Date(ms + offset * 60_000).toISOString().slice(0, 10);
}

const VALID_CLOCK_TIME_RE = /^(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d$/;

export function isValidClockTime(value: string): boolean {
  return VALID_CLOCK_TIME_RE.test(value);
}

export function formatDeviceClockTime(
  ms: number,
  deviceTimeZone?: string | null,
  deviceUtcOffsetMinutes?: number | null,
): string {
  if (!Number.isFinite(ms)) return '--:--:--';
  const iso = new Date(ms).toISOString();
  const offset = deviceUtcOffsetMinutes ?? 0;
  // Preserve the device offset fallback for firmware timezone labels unknown to Intl.
  const wall = offset
    ? new Date(ms + offset * 60_000).toISOString().slice(0, -1)
      + (offset < 0 ? '-' : '+')
      + String(Math.floor(Math.abs(offset) / 60)).padStart(2, '0')
      + ':'
      + String(Math.abs(offset) % 60).padStart(2, '0')
    : iso;
  return formatClockTime(wall, deviceTimeZone);
}
// Calendar arithmetic here uses a date-only UTC surrogate, independent of the viewing device's zone.
export function recentDates(today: string) {
  const end = Date.parse(`${today}T00:00:00Z`);
  return Number.isFinite(end) ? Array.from({ length: 30 }, (_, index) => {
    const day = new Date(end - (29 - index) * DAY);
    return { date: day.toISOString().slice(0, 10), weekday: '日一二三四五六'[day.getUTCDay()] };
  }) : [];
}

interface Bucket {
  from: number;
  to: number;
  ranges: Array<[number, number]>;
  motionRanges: Array<[number, number]>;
  request?: AbortController;
  error?: boolean;
}

function mergeIntervals(raw: Array<[number, number]>): Array<[number, number]> {
  if (!raw.length) return [];
  raw.sort((a, b) => a[0] - b[0]);
  const merged: Array<[number, number]> = [];
  for (const [start, end] of raw) {
    const prev = merged[merged.length - 1];
    if (prev && prev[1] >= start) prev[1] = Math.max(prev[1], end);
    else merged.push([start, end]);
  }
  return merged;
}

export function findAdjacentMotionEvent(
  events: ReadonlyArray<[number, number]>,
  currentMs: number,
  direction: 'prev' | 'next',
): number | null {
  if (!events.length || !Number.isFinite(currentMs)) return null;
  const thresholdMs = 1500;
  if (direction === 'next') {
    for (const [start] of events) {
      if (start > currentMs + thresholdMs) return start;
    }
    return null;
  }
  for (let i = events.length - 1; i >= 0; i--) {
    const [start] = events[i];
    if (start < currentMs - thresholdMs) return start;
  }
  return null;
}

export function useCoverageWindow(
  from: number, to: number, first: number, last: number, load: CoverageLoader,
) {
  const entries = useRef(new Map<string, Bucket>());
  const loader = useRef(load);
  loader.current = load;
  const [revision, redraw] = useReducer((v: number) => v + 1, 0);
  const [attempt, setAttempt] = useState(0);
  const bucketMs = [15 * MINUTE, HOUR, 4 * HOUR, 12 * HOUR]
    .find((size) => size >= (to - from) / 3) ?? 12 * HOUR;
  const left = Math.floor(Math.max(from, first) / bucketMs);
  const right = Math.floor(Math.min(to, last) / bucketMs);
  const valid = first < last && from < last && to > first;

  useEffect(() => {
    const cache = entries.current;
    return () => { cache.forEach((entry) => entry.request?.abort()); cache.clear(); };
  }, []);

  useEffect(() => {
    if (!valid) return;
    const cache = entries.current;
    // Coalesce gesture frames. Visible buckets start first, followed by one neighbor on either side.
    const timer = window.setTimeout(() => {
      const order = Array.from({ length: right - left + 1 }, (_, i) => left + i);
      order.push(left - 1, right + 1);
      const wanted = new Set<string>();
      for (const index of order) {
        const start = Math.max(first, index * bucketMs);
        const end = Math.min(last, (index + 1) * bucketMs);
        if (start >= end) continue;
        const key = `${start}:${end}`;
        wanted.add(key);
        const cached = cache.get(key);
        if (cached) {
          cache.delete(key);
          cache.set(key, cached);
          continue;
        }
        const request = new AbortController();
        const entry: Bucket = { from: start, to: end, ranges: [], motionRanges: [], request };
        cache.set(key, entry);
        void loader.current(start, end, request.signal).then((result) => {
          if (request.signal.aborted) return;
          const rows = Array.isArray(result) ? result : result.coverage;
          const motionRows = Array.isArray(result) ? [] : (result.motionEvents ?? []);
          entry.ranges = rows.map((row): [number, number] => [Date.parse(row.startTime), Date.parse(row.endTime)])
            .filter(([startMs, endMs]) => Number.isFinite(startMs) && Number.isFinite(endMs) && startMs < endMs);
          entry.motionRanges = motionRows
            .map((row): [number, number] => [Date.parse(row.startTime), Date.parse(row.endTime)])
            .filter(([startMs, endMs]) => Number.isFinite(startMs) && Number.isFinite(endMs) && startMs < endMs);
        }).catch(() => { if (!request.signal.aborted) entry.error = true; }).finally(() => {
          if (!request.signal.aborted) { entry.request = undefined; redraw(); }
        });
      }
      for (const [key, entry] of cache) {
        if (!wanted.has(key) && (entry.request || cache.size > 16)) {
          entry.request?.abort();
          cache.delete(key);
        }
      }
      redraw();
    }, 100);
    return () => window.clearTimeout(timer);
  }, [valid, first, last, left, right, bucketMs, attempt]);

  const data = useMemo(() => {
    const ranges: Array<[number, number]> = [];
    const motionRanges: Array<[number, number]> = [];
    const allMotion: Array<[number, number]> = [];
    let error = false;
    let loading = false;
    for (let index = left; valid && index <= right; index++) {
      const start = Math.max(first, index * bucketMs);
      const end = Math.min(last, (index + 1) * bucketMs);
      if (start >= end) continue;
      const entry = entries.current.get(`${start}:${end}`);
      error ||= Boolean(entry?.error);
      loading ||= !entry || Boolean(entry.request);
    }
    for (const entry of entries.current.values()) {
      for (const [start, end] of entry.motionRanges) {
        allMotion.push([start, end]);
        if (start < to && end > from) motionRanges.push([Math.max(from, start), Math.min(to, end)]);
      }
      if (entry.to <= from || entry.from >= to) continue;
      for (const [start, end] of entry.ranges) {
        if (start < to && end > from) ranges.push([Math.max(from, start), Math.min(to, end)]);
      }
    }
    return {
      ranges: mergeIntervals(ranges),
      motionRanges: mergeIntervals(motionRanges),
      allMotionEvents: mergeIntervals(allMotion),
      error,
      loading,
    };
  // eslint-disable-next-line react-hooks/exhaustive-deps -- revision counter invalidates memo when entries.current ref mutates
  }, [from, to, revision, first, last, valid, left, right, bucketMs]);

  const retry = () => {
    for (const [key, entry] of entries.current) if (entry.error) entries.current.delete(key);
    setAttempt((v) => v + 1);
  };
  return { ...data, retry };
}
