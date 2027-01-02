import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { AdaptivePicker } from '../../../frontend/src/components/AdaptivePicker';
import type { PlayerCommand } from './usePlayback';
import { secondsAt, type PlaybackClock } from './playbackClock';
import { resolveTransportPrimaryState } from './trackRowState';

export type PlayMode = 'order' | 'random' | 'single' | 'loop';
type SymbolName = PlayMode | 'previous' | 'play' | 'pause' | 'next';
export interface OtherPlayback {
  mode: 'cloud' | 'local';
  state: 'playing';
  songTitle?: string;
  deviceId?: string;
  accountId?: string;
}
export interface Playback {
  state: string;
  position: number;
  positionConfirmed?: boolean;
  positionEstimated?: boolean;
  positionSampledAtMs?: number | null;
  positionSampleAgeMs?: number | null;
  seekTransport?: string;
  seekPending?: boolean;
  duration: number;
  mode: PlayMode;
  song: { id: number; title: string; artist: string } | null;
  playlistId?: number;
  playlistName: string;
  otherPlayback?: OtherPlayback | null;
  error?: string;
}

const modes: Record<PlayMode, string> = {
  order: '顺序播放', random: '随机播放', single: '单曲循环', loop: '列表循环',
};
const modeOptions = (Object.keys(modes) as PlayMode[]).map(value => ({ value, label: modes[value] }));

function TransportIcon({ name }: { name: SymbolName }) {
  const paths: Record<SymbolName, React.ReactNode> = {
    previous: <><path d="M5 5v14" /><path d="m18 5-10 7 10 7z" fill="currentColor" /></>,
    next: <><path d="M19 5v14" /><path d="m6 5 10 7-10 7z" fill="currentColor" /></>,
    play: <path d="m7 4 13 8-13 8z" fill="currentColor" />,
    pause: <><path d="M7 5h3v14H7zm7 0h3v14h-3z" fill="currentColor" /></>,
    order: <><path d="M3 6h14M3 12h10M3 18h8m3-2 3 3 4-5" /></>,
    random: <><path d="M3 6h2c5 0 8 12 13 12h3m-3-3 3 3-3 3M3 18h2c2 0 4-2 5-4m4-5c2-2 3-3 5-3h2m-3-3 3 3-3 3" /></>,
    loop: <><path d="M4 11V9a3 3 0 0 1 3-3h13m-3-3 3 3-3 3M20 13v2a3 3 0 0 1-3 3H4m3 3-3-3 3-3" /></>,
    single: <><path d="M4 11V9a3 3 0 0 1 3-3h13m-3-3 3 3-3 3M20 13v2a3 3 0 0 1-3 3H4m3 3-3-3 3-3" /><path d="m10.5 11 1.8-1v4" /></>,
  };
  return <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">{paths[name]}</svg>;
}

function timeLabel(seconds: number) {
  const s = Math.max(0, Math.floor(seconds));
  const minutes = Math.floor(s / 60);
  return minutes >= 60
    ? `${Math.floor(minutes / 60)}:${String(minutes % 60).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`
    : `${minutes}:${String(s % 60).padStart(2, '0')}`;
}

function Progress({ playback, clock, disabled, readFailed, seek }: {
  playback: Playback | null; clock: PlaybackClock | null; disabled: boolean; readFailed: boolean; seek: (seconds: number) => Promise<boolean>;
}) {
  const duration = Math.max(0, Math.floor(playback?.duration || 0));
  const [now, setNow] = useState(performance.now());
  useLayoutEffect(() => {
    const tick = () => { if (!document.hidden) setNow(performance.now()); };
    tick();
    if (!clock?.running) return;
    const timer = window.setInterval(tick, 80);
    document.addEventListener('visibilitychange', tick);
    return () => { window.clearInterval(timer); document.removeEventListener('visibilitychange', tick); };
  }, [clock?.running]);
  const [draft, setDraft] = useState<number | null>(null);
  const pointerIdRef = useRef<number | null>(null);
  const seekInFlight = useRef(false);
  const nextSeek = useRef<number | null>(null);
  useEffect(() => () => { nextSeek.current = null; }, []);
  useEffect(() => {
    if (disabled || !duration) {
      pointerIdRef.current = null;
      setDraft(null);
      nextSeek.current = null;
    }
  }, [disabled, duration]);
  const positionShown = Math.min(duration, draft ?? secondsAt(clock, now));
  const saved = !clock?.running && playback?.state === 'paused' && playback.seekPending;
  const estimated = clock?.running && (readFailed || !playback?.positionConfirmed ||
    (playback.positionSampleAgeMs ?? 0) > 10000);
  const label = !playback ? '–:–' : timeLabel(positionShown) +
    (draft !== null ? '' : saved ? ' · 续播位置' : estimated ? ' · 估算' : '');

  const commit = async (value: number) => {
    if (disabled || !duration) {
      setDraft(null);
      return;
    }
    nextSeek.current = Math.max(0, Math.min(duration - 1, Math.round(value)));
    if (seekInFlight.current) { setDraft(nextSeek.current); return; }
    seekInFlight.current = true;
    try {
      while (nextSeek.current !== null) {
        const next = nextSeek.current;
        nextSeek.current = null;
        setDraft(null);
        await seek(next);
      }
    } finally { seekInFlight.current = false; }
  };
  return <div className="sl-timeline">
    <input type="range" min="0" max={duration || 1} value={positionShown} step="any"
      disabled={disabled || !duration} aria-label="播放进度" aria-valuetext={label + ' / ' + timeLabel(duration)}
      style={{ '--sl-progress': `${duration ? 100 * positionShown / duration : 0}%` } as React.CSSProperties}
      onKeyDown={e => {
        const step = { ArrowRight: 1, ArrowUp: 1, ArrowLeft: -1, ArrowDown: -1, PageUp: 10, PageDown: -10 }[e.key];
        if (step === undefined && e.key !== 'Home' && e.key !== 'End') return;
        e.preventDefault();
        void commit(e.key === 'Home' ? 0 : e.key === 'End' ? duration : Math.floor(positionShown) + (step ?? 0));
      }}
      onPointerDown={e => {
        if (disabled || !duration) return;
        try {
          e.currentTarget.setPointerCapture(e.pointerId);
        } catch {
          return;
        }
        pointerIdRef.current = e.pointerId;
        setDraft(Math.round(positionShown));
      }}
      onPointerCancel={e => {
        if (pointerIdRef.current === e.pointerId) {
          pointerIdRef.current = null;
          setDraft(null);
        }
      }}
      onLostPointerCapture={e => {
        if (pointerIdRef.current === e.pointerId) {
          pointerIdRef.current = null;
          setDraft(null);
        }
      }}
      onChange={e => {
        const value = Math.round(e.currentTarget.valueAsNumber);
        if (pointerIdRef.current !== null) setDraft(value);
        else void commit(value);
      }}
      onPointerUp={e => {
        if (pointerIdRef.current === e.pointerId) {
          pointerIdRef.current = null;
          void commit(e.currentTarget.valueAsNumber);
        }
      }} />
    <div className="sl-times"><span>{label}</span><span>{timeLabel(duration)}</span></div>
    {playback?.seekTransport === 'cloud-slice' && <p>音箱显示剩余片段时长</p>}
  </div>;
}

export function TransportControls({ playback, mode, pending, clock, readFailed, canStart, start, control }: {
  playback: Playback | null; mode: PlayMode; pending: PlayerCommand | null; clock: PlaybackClock | null; readFailed: boolean; canStart: boolean; start: () => void;
  control: (command: string, data?: Record<string, unknown>) => Promise<boolean>;
}) {
  const primary = resolveTransportPrimaryState({ playback, pending, canStart });
  const active = primary.active;
  const busy = Boolean(pending);
  const visibleMode = pending?.name === 'mode' ? pending.body.mode as PlayMode : mode;
  return <div className="sl-transport">
    <Progress key={playback?.song?.id || 0} playback={playback} disabled={!active || (busy && !(pending?.name === 'seek' && playback?.state === 'paused'))} readFailed={readFailed}
      clock={clock} seek={seconds => control('seek', {position: seconds})} />
    <div className="sl-buttons">
      <div className="sl-transport-group">
        <button className="sl-icon-button" type="button" title="上一首" aria-label="上一首" aria-busy={pending?.name === 'previous'} disabled={busy || !active} onClick={() => void control('previous')}><TransportIcon name="previous" /></button>
        <button className="sl-icon-button sl-main-play" type="button" title={primary.label} aria-label={primary.label}
          aria-busy={primary.ariaBusy} disabled={primary.disabled}
          onClick={() => {
            if (primary.action === 'toggle') void control('toggle');
            else if (primary.action === 'start') start();
          }}><TransportIcon name={primary.icon} /></button>
        <button className="sl-icon-button" type="button" title="下一首" aria-label="下一首" aria-busy={pending?.name === 'next'} disabled={busy || !active} onClick={() => void control('next')}><TransportIcon name="next" /></button>
      </div>
      <AdaptivePicker<PlayMode> className="sl-mode-picker" sheetTitle="播放模式" variant="dual-line" ariaLabel={`播放模式：${modes[visibleMode]}`}
        options={modeOptions} value={visibleMode} disabled={busy} onChange={next => void control('mode', {mode: next})}
        triggerLabel={<><TransportIcon name={visibleMode} /><span>{modes[visibleMode]}</span></>} />
    </div>
  </div>;
}
