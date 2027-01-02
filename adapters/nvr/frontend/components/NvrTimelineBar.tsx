import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { SrOnly } from '../../../../frontend/src/components/SrOnly';
import {
  axisScale,
  clamp,
  deviceDate,
  findAdjacentMotionEvent,
  formatDeviceClockTime,
  isValidClockTime,
  recentDates,
  useCoverageWindow,
  type CoverageLoader,
} from './nvrTimelineWindow';

export interface NvrTimelineBarProps {
  timeMs: number;
  selectedDate: string;
  deviceToday: string;
  deviceTimeZone?: string | null;
  deviceUtcOffsetMinutes?: number | null;
  recordedDays: string[];
  bounds: { firstStart: string | null; lastEnd: string | null } | null;
  cacheKey: string;
  loadCoverage: CoverageLoader;
  isMotionCamera?: boolean;
  onSelectDate: (date: string) => void;
  onSeek: (unixMs: number) => void;
  onLatest: () => void;
}

function DateRail({ selectedDate, deviceToday, recordedDays, onSelectDate }: Pick<
  NvrTimelineBarProps, 'selectedDate' | 'deviceToday' | 'recordedDays' | 'onSelectDate'
>) {
  const days = useMemo(() => recentDates(deviceToday), [deviceToday]);
  const recorded = useMemo(() => new Set(recordedDays), [recordedDays]);
  const rail = useRef<HTMLDivElement>(null);
  const mouse = useRef<{ id: number; start: number; scroll: number } | null>(null);
  const dragged = useRef(false);
  const [edges, setEdges] = useState({ first: false, last: true });
  const measureEdges = useCallback(() => {
    const el = rail.current;
    if (el) setEdges({ first: el.scrollLeft < 1, last: el.scrollLeft + el.clientWidth >= el.scrollWidth - 1 });
  }, []);
  useLayoutEffect(() => {
    const el = rail.current;
    if (!el) return;
    const active = el.querySelector<HTMLElement>('[aria-pressed="true"]');
    if (!active) el.scrollLeft = el.scrollWidth;
    else {
      const item = active.getBoundingClientRect();
      const frame = el.getBoundingClientRect();
      if (item.left < frame.left || item.right > frame.right) {
        el.scrollLeft += (item.left + item.right - frame.left - frame.right) / 2;
      }
    }
    measureEdges();
    const observer = new ResizeObserver(measureEdges);
    observer.observe(el);
    return () => observer.disconnect();
  }, [selectedDate, days, measureEdges]);

  const displayDate = new Date(selectedDate + 'T00:00:00Z');
  const heading = Number.isFinite(displayDate.getTime())
    ? `${displayDate.getUTCMonth() + 1}月${displayDate.getUTCDate()}日 周${'日一二三四五六'[displayDate.getUTCDay()]}` : '';
  const scrollWeek = (direction: number) => {
    const el = rail.current;
    if (el) el.scrollBy({ left: direction * el.clientWidth, behavior: 'smooth' });
  };
  return (
    <div className="hg-nvr-dates">
      <div className="hg-nvr-dates-head">
        <button type="button" className="hg-btn hg-btn-sm" aria-label="浏览较早日期" disabled={edges.first} onClick={() => scrollWeek(-1)}>‹</button>
        <strong>{heading}</strong>
        <button type="button" className="hg-btn hg-btn-sm" aria-label="浏览较晚日期" disabled={edges.last} onClick={() => scrollWeek(1)}>›</button>
      </div>
      <div ref={rail} role="group" aria-label="最近 30 天" className="hg-nvr-dates-rail" onScroll={measureEdges}
        onPointerDown={(event) => {
          dragged.current = false;
          if (event.pointerType === 'mouse' && event.button === 0) {
            mouse.current = { id: event.pointerId, start: event.clientX, scroll: event.currentTarget.scrollLeft };
          }
        }}
        onPointerMove={(event) => {
          const start = mouse.current;
          if (!start || event.pointerId !== start.id || event.buttons !== 1) return;
          const dx = event.clientX - start.start;
          if (!dragged.current && Math.abs(dx) < 4) return;
          if (!dragged.current) {
            try { event.currentTarget.setPointerCapture(event.pointerId); } catch {}
          }
          dragged.current = true;
          event.currentTarget.scrollLeft = start.scroll - dx;
        }}
        onPointerUp={() => { mouse.current = null; }}
        onPointerCancel={() => { mouse.current = null; }}
        onClickCapture={(event) => {
          if (dragged.current && event.detail !== 0) { event.preventDefault(); event.stopPropagation(); }
        }}
      >
        {days.map(({ date, weekday }) => (
          <button type="button" key={date} aria-pressed={date === selectedDate} data-date={date} disabled={!recorded.has(date)}
            className={recorded.has(date) ? 'hg-btn-sm has-recordings' : 'hg-btn-sm'}
            onClick={() => onSelectDate(date)}>
            <span>{weekday}</span><b>{date.slice(-2)}</b>
            <SrOnly>{`（${date}${recorded.has(date) ? '，有录像' : '，无录像'}）`}</SrOnly>
          </button>
        ))}
      </div>
    </div>
  );
}

function Timeline({ timeMs, selectedDate, deviceToday, deviceTimeZone, deviceUtcOffsetMinutes,
  recordedDays, bounds, loadCoverage, isMotionCamera, onSelectDate, onSeek, onLatest }: NvrTimelineBarProps) {
  const first = Date.parse(bounds?.firstStart ?? '');
  const last = Date.parse(bounds?.lastEnd ?? '');
  const enabled = first < last;
  const track = useRef<HTMLDivElement>(null);
  const sample = useRef<HTMLSpanElement>(null);
  const [measure, setMeasure] = useState({ width: 360, labelWidth: 48 });
  const [zoom, setZoom] = useState(0);
  const [draft, setDraft] = useState<number | null>(null);
  const draftRef = useRef<number | null>(null);
  const timer = useRef<number | undefined>(undefined);
  const seek = useRef(onSeek);
  seek.current = onSeek;
  const points = useRef(new Map<number, number>());
  const gesture = useRef({ x: 0, center: 0, span: 0, distance: 0, zoom: 0, moved: false, canTap: true });
  const { span, tick } = axisScale(measure.width, measure.labelWidth, zoom);
  const center = draft ?? timeMs;
  const from = center - span / 2;
  const to = center + span / 2;
  const { ranges, motionRanges, allMotionEvents, error, loading, retry } = useCoverageWindow(from, to, first, last, loadCoverage);
  const prevMotionMs = useMemo(() => findAdjacentMotionEvent(allMotionEvents, center, 'prev'), [allMotionEvents, center]);
  const nextMotionMs = useMemo(() => findAdjacentMotionEvent(allMotionEvents, center, 'next'), [allMotionEvents, center]);
  const showMotionUi = Boolean(isMotionCamera) || allMotionEvents.length > 0;

  useLayoutEffect(() => {
    const el = track.current;
    const text = sample.current;
    if (!el || !text) return;
    const update = () => setMeasure({ width: Math.max(1, el.clientWidth), labelWidth: Math.max(1, text.getBoundingClientRect().width) });
    update();
    const observer = new ResizeObserver(update);
    observer.observe(el);
    observer.observe(text);
    return () => observer.disconnect();
  }, []);
  useEffect(() => () => window.clearTimeout(timer.current), []);

  const clock = useCallback(
    (ms: number) => formatDeviceClockTime(ms, deviceTimeZone, deviceUtcOffsetMinutes),
    [deviceTimeZone, deviceUtcOffsetMinutes],
  );
  const ticks = useMemo(() => {
    if (!Number.isFinite(center)) return [];
    const [hh, mm, ss] = clock(center).split(':').map(Number);
    const origin = Math.floor(center / 1000) * 1000 - ((hh * 60 + mm) * 60 + ss) * 1000;
    const start = origin + Math.ceil((from - origin) / tick) * tick;
    const labels = [];
    for (let t = start; t <= to; t += tick) {
      const label = clock(t);
      labels.push({ ms: t, pct: (t - from) / span * 100, text: tick >= 60_000 ? label.slice(0, 5) : label });
    }
    return labels;
  }, [center, from, to, span, tick, clock]);

  const changeDraft = useCallback((ms: number | null) => {
    draftRef.current = ms;
    setDraft(ms);
  }, []);
  const cancelDraft = () => {
    window.clearTimeout(timer.current);
    points.current.clear();
    changeDraft(null);
  };
  const confirmDraft = useCallback(() => {
    window.clearTimeout(timer.current);
    const target = draftRef.current;
    changeDraft(null);
    if (target !== null) seek.current(target);
  }, [changeDraft]);
  const confirmAfterRelease = useCallback(() => {
    window.clearTimeout(timer.current);
    if (draftRef.current === null) return;
    timer.current = window.setTimeout(confirmDraft, 2000);
  }, [confirmDraft]);
  const candidateAt = useCallback((ms: number) => {
    window.clearTimeout(timer.current);
    if (enabled) changeDraft(clamp(Math.round(ms / 1000) * 1000, first, last));
  }, [enabled, first, last, changeDraft]);

  const onWheel = useRef<(event: WheelEvent) => void>(() => undefined);
  onWheel.current = (event) => {
    if (!enabled) return;
    event.preventDefault();
    const units = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? measure.width : 1;
    if (!event.ctrlKey && Math.abs(event.deltaX) > Math.abs(event.deltaY)) {
      candidateAt((draftRef.current ?? timeMs) + event.deltaX * units * span / measure.width);
    } else {
      setZoom((prev) => clamp(prev - event.deltaY * units * .0015, 0, 1));
    }
    confirmAfterRelease();
  };
  useEffect(() => {
    const el = track.current!;
    const wheel = (event: WheelEvent) => onWheel.current(event);
    el.addEventListener('wheel', wheel, { passive: false });
    return () => el.removeEventListener('wheel', wheel);
  }, []);

  const pinchDistance = () => {
    const [left, right] = points.current.values();
    return Math.abs(left - right);
  };
  const pointerDown = (event: React.PointerEvent<HTMLDivElement>) => {
    if (!enabled || event.button !== 0 || points.current.size >= 2) return;
    window.clearTimeout(timer.current);
    points.current.set(event.pointerId, event.clientX);
    try { event.currentTarget.setPointerCapture(event.pointerId); } catch {}
    if (points.current.size === 1) {
      gesture.current = { x: event.clientX, center: draftRef.current ?? timeMs, span, distance: 0, zoom, moved: false, canTap: true };
    } else {
      gesture.current.distance = Math.max(1, pinchDistance());
      gesture.current.zoom = zoom;
      gesture.current.canTap = false;
    }
  };
  const pointerMove = (event: React.PointerEvent<HTMLDivElement>) => {
    if (!points.current.has(event.pointerId)) return;
    points.current.set(event.pointerId, event.clientX);
    const start = gesture.current;
    if (points.current.size === 2) {
      const ratio = Math.max(1, pinchDistance()) / start.distance;
      const max = axisScale(measure.width, measure.labelWidth, 0).span;
      const min = axisScale(measure.width, measure.labelWidth, 1).span;
      setZoom(clamp(start.zoom + Math.log(ratio) / Math.log(max / min), 0, 1));
      return;
    }
    const dx = event.clientX - start.x;
    if (!start.moved && Math.abs(dx) < 3) return;
    start.moved = true;
    candidateAt(start.center - dx * start.span / measure.width);
  };
  const release = (event: React.PointerEvent<HTMLDivElement>, cancelled = false) => {
    if (!points.current.delete(event.pointerId)) return;
    if (cancelled) {
      cancelDraft();
      return;
    }
    if (points.current.size === 1) {
      // A remaining finger can start a new pan, but lifting it is never a tap.
      gesture.current = { x: [...points.current.values()][0], center: draftRef.current ?? timeMs,
        span, distance: 0, zoom, moved: false, canTap: false };
    } else {
      if (gesture.current.canTap && !gesture.current.moved) {
        const box = event.currentTarget.getBoundingClientRect();
        candidateAt(gesture.current.center + ((event.clientX - box.left) / box.width - .5) * gesture.current.span);
      }
      confirmAfterRelease();
    }
  };
  const selectDate = (date: string) => {
    cancelDraft();
    onSelectDate(date);
  };
  const shownDate = draft === null ? selectedDate : deviceDate(draft, deviceTimeZone, deviceUtcOffsetMinutes ?? 0);
  const currentClock = clock(timeMs);
  const draftClock = draft !== null ? clock(draft) : null;
  const shortcuts = '方向键移动，Shift + 方向键移动一大格，Enter 确认，Esc 取消';
  return (
    <section className="hg-nvr-axis" data-testid="nvr-timeline-bar">
      <DateRail selectedDate={shownDate} {...{ deviceToday, recordedDays }} onSelectDate={selectDate} />
      <div className="hg-nvr-axis-clocks hg-tabular-nums">
        {isValidClockTime(currentClock) ? (
          <time className="hg-nvr-axis-clock" dateTime={currentClock}><SrOnly>当前时间 </SrOnly>{currentClock}</time>
        ) : (
          <span className="hg-nvr-axis-clock"><SrOnly>当前时间 </SrOnly>{currentClock}</span>
        )}
        {draftClock !== null && <>
          <span className="hg-nvr-seek-pending"><small>停止调整 2 秒后定位</small>
            <button type="button" className="hg-btn hg-btn-sm" aria-label="取消定位" onClick={() => {
              cancelDraft();
              track.current?.focus({ preventScroll: true });
            }}>取消</button>
          </span>
          {isValidClockTime(draftClock) ? (
            <time className="hg-nvr-axis-clock hg-nvr-axis-clock-target" dateTime={draftClock}><SrOnly>目标时间 </SrOnly>{draftClock}</time>
          ) : (
            <span className="hg-nvr-axis-clock hg-nvr-axis-clock-target"><SrOnly>目标时间 </SrOnly>{draftClock}</span>
          )}
        </>}
      </div>
      <div ref={track} role="slider" className="hg-nvr-axis-track hg-tabular-nums" tabIndex={enabled ? 0 : -1}
        aria-label="录像时间轴" aria-disabled={!enabled}
        aria-valuemin={enabled ? Math.floor(first / 1000) : 0} aria-valuemax={enabled ? Math.ceil(last / 1000) : 0}
        aria-valuenow={enabled ? Math.round(clamp(center, first, last) / 1000) : 0} aria-valuetext={`${shownDate} ${clock(center)}`} title={shortcuts} aria-description={shortcuts}
        onPointerDown={pointerDown} onPointerMove={pointerMove} onPointerUp={(e) => release(e)}
        onPointerCancel={(e) => release(e, true)} onLostPointerCapture={(e) => release(e, true)}
        onKeyDown={(event) => {
          if (!enabled) return;
          if (event.key === 'Enter' || event.key === 'Escape') {
            if (draftRef.current !== null && points.current.size === 0) {
              event.preventDefault();
              if (event.key === 'Enter') confirmDraft();
              else cancelDraft();
            }
            return;
          }
          const delta = event.shiftKey ? tick : Math.max(1000, Math.round(tick / 5000) * 1000);
          const target = { ArrowLeft: center - delta, ArrowRight: center + delta,
            Home: first, End: last }[event.key];
          if (target === undefined) return;
          event.preventDefault();
          candidateAt(target);
          confirmAfterRelease();
        }}>
        <span className="hg-nvr-axis-sample" ref={sample} aria-hidden="true">00:00:00</span>
        <div className="hg-nvr-axis-band" aria-hidden={!showMotionUi || motionRanges.length === 0}>
          {ranges.map(([start, end]) => <i key={start} style={{ left: `${(start - from) / span * 100}%`,
            width: `${(end - start) / span * 100}%` }} />)}
          {motionRanges.map(([start, end]) => (
            <button
              key={`m-${start}`}
              type="button"
              className="hg-nvr-motion-marker"
              data-testid="nvr-timeline-motion-marker"
              title={`移动侦测 ${clock(start)} – ${clock(end)}`}
              aria-label={`跳至移动侦测事件 ${clock(start)}`}
              style={{
                left: `${(start - from) / span * 100}%`,
                width: `${Math.max(0.35, (end - start) / span * 100)}%`,
              }}
              onPointerDown={(event) => event.stopPropagation()}
              onClick={(event) => {
                event.stopPropagation();
                cancelDraft();
                seek.current(start);
              }}
            />
          ))}
        </div>
        {ticks.map(({ ms, pct, text }) => <span key={ms} className="hg-nvr-axis-tick" aria-hidden="true"
          style={{ left: `${pct}%` }}><span>{text}</span></span>)}
        <i className="hg-nvr-axis-center" aria-hidden="true" />
      </div>
      <div className="hg-nvr-axis-tools">
        <div>
          <span><i aria-hidden="true" />{loading ? '正在读取录像覆盖…' : '有录像'}</span>
          {showMotionUi && (
            <span data-testid="nvr-timeline-motion-legend"><i className="is-motion" aria-hidden="true" />移动侦测</span>
          )}
        </div>
        <div>
          {showMotionUi && (
            <>
              <button
                type="button"
                className="hg-btn hg-btn-sm hg-nvr-axis-motion-btn"
                data-testid="nvr-timeline-prev-motion"
                aria-label="上一移动事件"
                disabled={!enabled || prevMotionMs === null}
                onClick={() => {
                  if (prevMotionMs === null) return;
                  cancelDraft();
                  seek.current(prevMotionMs);
                }}
              >
                ‹ 上一事件
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-sm hg-nvr-axis-motion-btn"
                data-testid="nvr-timeline-next-motion"
                aria-label="下一移动事件"
                disabled={!enabled || nextMotionMs === null}
                onClick={() => {
                  if (nextMotionMs === null) return;
                  cancelDraft();
                  seek.current(nextMotionMs);
                }}
              >
                下一事件 ›
              </button>
            </>
          )}
          <button type="button" className="hg-btn hg-btn-sm hg-nvr-axis-latest" disabled={!enabled} onClick={() => {
            cancelDraft(); onLatest();
          }}>最近一段</button>
          <button type="button" className="hg-btn hg-btn-sm" aria-label="缩小时间轴" disabled={zoom <= 0 || !enabled}
            onClick={() => setZoom((value) => clamp(value - .2, 0, 1))}>−</button>
          <button type="button" className="hg-btn hg-btn-sm" aria-label="放大时间轴" disabled={zoom >= 1 || !enabled}
            onClick={() => setZoom((value) => clamp(value + .2, 0, 1))}>＋</button>
        </div>
      </div>
      {error && <div className="hg-nvr-axis-error" role="status">此范围的录像覆盖未能载入。
        <button className="hg-btn hg-btn-sm" type="button" onClick={retry}>重试</button></div>}
    </section>
  );
}

export const NvrTimelineBar = (props: NvrTimelineBarProps) => <Timeline key={props.cacheKey} {...props} />;
