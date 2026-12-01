import React, { useMemo, useRef, useState } from 'react';
import {
  formatClockTime,
  type NvrTimelinePayload,
} from '../../lib/nvrState';

export interface NvrTimelineBarProps {
  dateStr: string;
  timeline: NvrTimelinePayload | null;
  currentDaySec: number;
  activeSegmentId: string | null;
  onSeekSeconds: (daySeconds: number) => void;
}

export const NvrTimelineBar: React.FC<NvrTimelineBarProps> = ({
  dateStr,
  timeline,
  currentDaySec,
  activeSegmentId,
  onSeekSeconds,
}) => {
  const trackRef = useRef<HTMLDivElement | null>(null);
  const pointerIdRef = useRef<number | null>(null);
  const totalDaySeconds = useMemo(() => {
    const duration = timeline ? (Date.parse(timeline.to) - Date.parse(timeline.from)) / 1000 : 86400;
    return Number.isFinite(duration) && duration > 0 ? duration : 86400;
  }, [timeline?.from, timeline?.to]);
  const [zoom, setZoom] = useState<1 | 2 | 6>(1);
  const [windowStartSec, setWindowStartSec] = useState<number>(0);
  const [hoverSec, setHoverSec] = useState<number | null>(null);
  const [dragging, setDragging] = useState<boolean>(false);

  const windowSpanSec = totalDaySeconds / zoom;
  const clampedWindowStart = useMemo(() => {
    if (zoom === 1) {
      return 0;
    }
    return Math.max(0, Math.min(totalDaySeconds - windowSpanSec, windowStartSec));
  }, [zoom, windowSpanSec, windowStartSec, totalDaySeconds]);
  const windowEndSec = clampedWindowStart + windowSpanSec;

  const dayStartMs = useMemo(() => {
    if (timeline?.from) {
      const parsed = Date.parse(timeline.from);
      if (Number.isFinite(parsed)) {
        return parsed;
      }
    }
    const [y, m, d] = dateStr.split('-').map(Number);
    if (y && m && d) {
      return new Date(y, m - 1, d, 0, 0, 0, 0).getTime();
    }
    return new Date().setHours(0, 0, 0, 0);
  }, [dateStr, timeline?.from]);

  const dayClock = (seconds: number) => {
    const instant = dayStartMs + seconds * 1000;
    if (timeline?.deviceTimeZone) return formatClockTime(new Date(instant).toISOString(), timeline.deviceTimeZone);
    const offset = timeline?.from.match(/([+-])(\d{2}):(\d{2})$/);
    const offsetMs = offset ? (offset[1] === '+' ? 1 : -1) * (+offset[2] * 60 + +offset[3]) * 60_000 : 0;
    return formatClockTime(new Date(instant + offsetMs).toISOString());
  };

  const handleZoomChange = (nextZoom: 1 | 2 | 6) => {
    setZoom(nextZoom);
    if (nextZoom === 1) {
      setWindowStartSec(0);
      return;
    }
    const nextSpan = totalDaySeconds / nextZoom;
    const centered = Math.max(
      0,
      Math.min(totalDaySeconds - nextSpan, currentDaySec - nextSpan / 2),
    );
    setWindowStartSec(centered);
  };

  const panWindow = (direction: -1 | 1) => {
    const step = windowSpanSec * 0.5 * direction;
    setWindowStartSec((prev) =>
      Math.max(0, Math.min(totalDaySeconds - windowSpanSec, prev + step)),
    );
  };

  const pointerEventToDaySeconds = (clientX: number): number | null => {
    const el = trackRef.current;
    if (!el) {
      return null;
    }
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0) {
      return null;
    }
    const ratio = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
    return Math.round(clampedWindowStart + ratio * windowSpanSec);
  };

  const handlePointerDown = (e: React.PointerEvent<HTMLDivElement>) => {
    const sec = pointerEventToDaySeconds(e.clientX);
    if (sec === null) {
      return;
    }
    if (pointerIdRef.current !== null) return;
    pointerIdRef.current = e.pointerId;
    setDragging(true);
    setHoverSec(sec);
    e.currentTarget.setPointerCapture?.(e.pointerId);
  };

  const handlePointerMove = (e: React.PointerEvent<HTMLDivElement>) => {
    if (pointerIdRef.current !== null && pointerIdRef.current !== e.pointerId) return;
    const sec = pointerEventToDaySeconds(e.clientX);
    if (sec === null) {
      return;
    }
    setHoverSec(sec);
  };

  const handlePointerUp = (e: React.PointerEvent<HTMLDivElement>) => {
    if (pointerIdRef.current !== e.pointerId) return;
    pointerIdRef.current = null;
    setDragging(false);
    const sec = pointerEventToDaySeconds(e.clientX);
    e.currentTarget.releasePointerCapture?.(e.pointerId);
    if (sec !== null) onSeekSeconds(sec);
  };

  const segmentBars = useMemo(() => {
    const segs = timeline?.coverage
      ? timeline.coverage.map((item, index) => ({ ...item, id: `coverage-${index}` }))
      : timeline?.segments ?? [];
    const list: Array<{
      id: string;
      leftPct: number;
      widthPct: number;
      active: boolean;
      label: string;
    }> = [];
    for (const seg of segs) {
      const sMs = Date.parse(seg.startTime);
      const eMs = Date.parse(seg.endTime);
      if (!Number.isFinite(sMs) || !Number.isFinite(eMs)) {
        continue;
      }
      const sSec = (sMs - dayStartMs) / 1000;
      const eSec = (eMs - dayStartMs) / 1000;
      if (eSec < clampedWindowStart || sSec > windowEndSec) {
        continue;
      }
      const visStart = Math.max(clampedWindowStart, sSec);
      const visEnd = Math.min(windowEndSec, eSec);
      const leftPct = ((visStart - clampedWindowStart) / windowSpanSec) * 100;
      const widthPct = Math.max(0.6, ((visEnd - visStart) / windowSpanSec) * 100);
      list.push({
        id: seg.id,
        leftPct,
        widthPct,
        active: seg.id === activeSegmentId,
        label: `${formatClockTime(seg.startTime, timeline?.deviceTimeZone)} - ${formatClockTime(seg.endTime, timeline?.deviceTimeZone)}`,
      });
    }
    return list;
  }, [timeline?.segments, timeline?.coverage, timeline?.deviceTimeZone, dayStartMs, clampedWindowStart, windowEndSec, windowSpanSec, activeSegmentId]);

  const playheadPct =
    (dragging ? hoverSec ?? currentDaySec : currentDaySec) >= clampedWindowStart &&
      (dragging ? hoverSec ?? currentDaySec : currentDaySec) <= windowEndSec
      ? (((dragging ? hoverSec ?? currentDaySec : currentDaySec) - clampedWindowStart) / windowSpanSec) * 100
      : null;

  const hoverPct =
    hoverSec !== null && hoverSec >= clampedWindowStart && hoverSec <= windowEndSec
      ? ((hoverSec - clampedWindowStart) / windowSpanSec) * 100
      : null;

  const ticks = useMemo(() => {
    const out: Array<{ pct: number; label: string }> = [];
    for (let i = 0; i <= 4; i += 1) {
      const sec = Math.round(clampedWindowStart + (windowSpanSec * i) / 4);
      out.push({
        pct: i * 25,
        label: sec === totalDaySeconds ? '次日' : dayClock(sec).slice(0, 5),
      });
    }
    return out;
  }, [clampedWindowStart, windowSpanSec, dayStartMs, timeline?.deviceTimeZone, timeline?.from, totalDaySeconds]);

  return (
    <div className="hg-nvr-timeline-wrap" data-testid="nvr-timeline-bar">
      <div className="hg-nvr-timeline-head">
        <div className="hg-nvr-timeline-clock hg-tabular">
          当前时刻：{dayClock(currentDaySec)}
          {hoverSec !== null ? (
            <span className="hg-nvr-timeline-hover"> · 指针 {dayClock(hoverSec)}</span>
          ) : null}
        </div>
        <div className="hg-nvr-timeline-zoom-row">
          {zoom > 1 ? (
            <>
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                onClick={() => panWindow(-1)}
                disabled={clampedWindowStart <= 0}
                aria-label="时间轴左移"
              >
                ◀
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                onClick={() => panWindow(1)}
                disabled={windowEndSec >= totalDaySeconds}
                aria-label="时间轴右移"
              >
                ▶
              </button>
            </>
          ) : null}
          {([1, 2, 6] as const).map((z) => (
            <button
              key={z}
              type="button"
              className={`hg-btn hg-btn-sm ${zoom === z ? 'hg-btn-primary' : ''}`}
              onClick={() => handleZoomChange(z)}
              data-testid={`nvr-timeline-zoom-${z}`}
            >
              {z}×
            </button>
          ))}
        </div>
      </div>

      <div
        ref={trackRef}
        role="slider"
        tabIndex={0}
        aria-label="当日录像时间轴"
        aria-valuemin={0}
        aria-valuemax={totalDaySeconds}
        aria-valuenow={Math.round(dragging ? hoverSec ?? currentDaySec : currentDaySec)}
        aria-valuetext={dayClock(dragging ? hoverSec ?? currentDaySec : currentDaySec)}
        className="hg-nvr-timeline-track"
        style={{ touchAction: 'none' }}
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={handlePointerUp}
        onPointerCancel={() => { pointerIdRef.current = null; setDragging(false); setHoverSec(null); }}
        onLostPointerCapture={() => { pointerIdRef.current = null; setDragging(false); }}
        onPointerLeave={() => {
          if (pointerIdRef.current === null) setHoverSec(null);
        }}
        onKeyDown={(e) => {
          if (e.key === 'ArrowRight') {
            e.preventDefault();
            onSeekSeconds(Math.min(totalDaySeconds, currentDaySec + 30));
          } else if (e.key === 'ArrowLeft') {
            e.preventDefault();
            onSeekSeconds(Math.max(0, currentDaySec - 30));
          }
        }}
      >
        {segmentBars.map((bar) => (
          <div
            key={bar.id}
            className={`hg-nvr-timeline-seg ${bar.active ? 'is-active' : ''}`}
            style={{ left: `${bar.leftPct}%`, width: `${bar.widthPct}%` }}
            title={bar.label}
          />
        ))}
        {hoverPct !== null ? (
          <div className="hg-nvr-timeline-hover-line" style={{ left: `${hoverPct}%` }} />
        ) : null}
        {playheadPct !== null ? (
          <div className="hg-nvr-timeline-playhead" style={{ left: `${playheadPct}%` }} />
        ) : null}
      </div>

      <div className="hg-nvr-timeline-ticks hg-tabular" aria-hidden="true">
        {ticks.map((t, idx) => (
          <span key={idx}>{t.label}</span>
        ))}
      </div>
    </div>
  );
};
