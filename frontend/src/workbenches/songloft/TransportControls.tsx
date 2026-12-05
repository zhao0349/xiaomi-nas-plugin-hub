import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { PlayerCommand } from './usePlayback';

export type PlayMode = 'order' | 'random' | 'single' | 'loop';
type SymbolName = PlayMode | 'previous' | 'play' | 'pause' | 'next';
export interface Playback {
  state: string;
  position: number;
  positionConfirmed?: boolean;
  positionEstimated?: boolean;
  positionSampleAgeMs?: number | null;
  seekTransport?: string;
  seekPending?: boolean;
  duration: number;
  mode: PlayMode;
  song: { id: number; title: string; artist: string } | null;
  playlistId?: number;
  playlistName: string;
  error?: string;
}

const modes: Record<PlayMode, string> = {
  order: '顺序播放', random: '随机播放', single: '单曲循环', loop: '列表循环',
};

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

// Xiaomi normally samples the renderer every five seconds. Re-reading its cached
// response must leave the original sample time and extrapolation limit intact.
function useSpeakerPosition(playback: Playback | null, interrupted: boolean, local: boolean) {
  const reported = Math.max(0, Math.floor(playback?.position || 0));
  const previous = useRef<{ seconds: number; at: number; moving: boolean } | null>(null);
  const [display, setDisplay] = useState(reported);
  useLayoutEffect(() => {
    if (local && !interrupted && playback?.state === 'playing') {
      const received = performance.now();
      setDisplay(reported);
      const timer = window.setInterval(() => {
        const elapsed = Math.floor((performance.now() - received) / 1000);
        setDisplay(Math.max(reported, Math.min(playback.duration - 1, reported + Math.min(elapsed, 3))));
      }, 1000);
      return () => window.clearInterval(timer);
    }
    const age = playback?.positionSampleAgeMs;
    if (interrupted || playback?.state !== 'playing' || playback.positionConfirmed !== true ||
      typeof age !== 'number' || !Number.isFinite(age) || age < 0) {
      previous.current = null;
      setDisplay(reported);
      return;
    }
    const limit = 6000;
    const at = performance.now() - age;
    const prior = previous.current;
    const interval = prior ? (at - prior.at) / 1000 : 0;
    const advance = prior ? reported - prior.seconds : 0;
    const cached = prior && advance === 0 && Math.abs(interval) <= 1;
    const sample = cached ? prior : {
      seconds: reported, at,
      moving: age < limit && advance > 0 && interval > 0 && interval <= 10 && Math.abs(advance - interval) <= 1.5,
    };
    previous.current = sample;
    if (!sample.moving) { setDisplay(reported); return; }
    let timer: number;
    function tick() {
      const elapsed = Math.max(0, performance.now() - sample.at);
      const ahead = Math.floor(Math.min(elapsed, limit) / 1000);
      const estimate = Math.max(reported, Math.min(playback!.duration - 1, reported + ahead));
      // A rounded reading may land just below the previous displayed second.
      setDisplay(last => last === estimate + 1 ? last : estimate);
      if (elapsed < limit) timer = window.setTimeout(tick, 1000 - elapsed % 1000 + 1);
    }
    tick();
    return () => window.clearTimeout(timer);
  }, [playback, interrupted, reported, local]);
  return display;
}

function Progress({ playback, disabled, readFailed, awaitingConfirmation, local, seek }: {
  playback: Playback | null; disabled: boolean; readFailed: boolean; awaitingConfirmation: boolean; local: boolean; seek: (seconds: number) => Promise<boolean>;
}) {
  const duration = Math.max(0, Math.floor(playback?.duration || 0));
  const [draft, setDraft] = useState<number | null>(null);
  const [requested, setRequested] = useState<number | null>(null);
  const pointer = useRef(false);
  const seekInFlight = useRef(false);
  const nextSeek = useRef<number | null>(null);
  useEffect(() => () => { nextSeek.current = null; }, []);
  const confirmed = playback?.positionConfirmed !== false;
  const lastMeasurement = useRef<{ seconds: number; at: number } | null>(null);
  useLayoutEffect(() => {
    if (playback?.positionConfirmed === true) lastMeasurement.current = {
      seconds: playback.position, at: performance.now() - Math.max(0, playback.positionSampleAgeMs || 0),
    };
  }, [playback]);
  const smoothPosition = useSpeakerPosition(playback, disabled || readFailed, local);
  const last = lastMeasurement.current;
  const recentMeasurement = last && performance.now() - last.at < 10000;
  const estimate = !confirmed && playback?.positionEstimated && !awaitingConfirmation && (!recentMeasurement || requested !== null);
  const saved = playback?.state === 'paused' && playback.seekPending;
  const waiting = !saved && requested !== null && awaitingConfirmation && (!confirmed || readFailed);
  useEffect(() => {
    if (!waiting && requested !== null) setRequested(null);
  }, [waiting, requested]);
  const stale = readFailed || (playback?.positionSampleAgeMs ?? 0) > 10000;
  const position = saved ? playback.position : confirmed ? (stale ? playback?.position || 0 : smoothPosition) : estimate ? playback.position : last?.seconds || 0;
  const positionShown = Math.min(duration, draft ?? (waiting ? requested : position));
  const label = draft !== null ? timeLabel(positionShown) : waiting ? timeLabel(positionShown) + ' · 待确认'
    : saved ? timeLabel(positionShown) + ' · 续播位置' : !playback ? '–:–' : estimate ? timeLabel(positionShown) + ' · 估算'
    : !confirmed && !last ? '等待音箱进度' : !confirmed || stale ? '上次上报 ' + timeLabel(positionShown) : timeLabel(positionShown);
  const commit = async (value: number) => {
    if (disabled || !duration) return;
    nextSeek.current = Math.max(0, Math.min(duration - 1, value));
    setDraft(nextSeek.current);
    if (seekInFlight.current) return;
    seekInFlight.current = true;
    try {
      while (nextSeek.current !== null) {
        const next = nextSeek.current;
        nextSeek.current = null;
        const started = performance.now();
        const accepted = await seek(next);
        if (accepted && lastMeasurement.current && lastMeasurement.current.at < started) lastMeasurement.current = null;
        setRequested(accepted ? next : null);
      }
    }
    finally { seekInFlight.current = false; if (!pointer.current) setDraft(null); }
  };
  return <div className="sl-timeline">
    <input type="range" min="0" max={duration || 1} value={Math.floor(positionShown)} step="1"
      disabled={disabled || !duration} aria-label="播放进度" aria-valuetext={label + ' / ' + timeLabel(duration)}
      style={{ '--sl-progress': `${duration ? 100 * positionShown / duration : 0}%` } as React.CSSProperties}
      onPointerDown={e => { pointer.current = true; e.currentTarget.setPointerCapture(e.pointerId); }}
      onPointerCancel={() => { pointer.current = false; setDraft(null); }}
      onChange={e => { const value = e.currentTarget.valueAsNumber; if (pointer.current) setDraft(value); else void commit(value); }}
      onPointerUp={e => { if (pointer.current) { pointer.current = false; void commit(e.currentTarget.valueAsNumber); } }} />
    <div className="sl-times"><span>{label}</span><span>{timeLabel(duration)}</span></div>
    {playback?.seekTransport === 'cloud-slice' && <p>音箱显示剩余片段时长</p>}
  </div>;
}

export function TransportControls({ playback, mode, pending, readFailed, awaitingConfirmation, canStart, local, start, control }: {
  playback: Playback | null; mode: PlayMode; pending: PlayerCommand | null; readFailed: boolean; awaitingConfirmation: boolean; canStart: boolean; local: boolean; start: () => void;
  control: (command: string, data?: Record<string, unknown>) => Promise<boolean>;
}) {
  const active = playback?.state === 'paused' || playback?.state === 'playing';
  const playing = playback?.state === 'playing';
  const busy = Boolean(pending);
  const visibleMode = pending?.name === 'mode' ? pending.body.mode as PlayMode : mode;
  return <div className="sl-transport">
    <Progress key={playback?.song?.id || 0} playback={playback} disabled={!active || (busy && !(pending?.name === 'seek' && playback?.state === 'paused'))} readFailed={readFailed}
      awaitingConfirmation={awaitingConfirmation} local={local} seek={seconds => control('seek', {position: seconds})} />
    <div className="sl-buttons">
      <div className="sl-transport-group">
        <button className="sl-icon-button" type="button" title="上一首" aria-label="上一首" aria-busy={pending?.name === 'previous'} disabled={busy || !active} onClick={() => void control('previous')}><TransportIcon name="previous" /></button>
        <button className="sl-icon-button sl-main-play" type="button" title={playing ? '暂停' : '播放'} aria-label={playing ? '暂停' : active ? '继续播放' : '播放'}
          aria-busy={pending?.name === 'toggle' || pending?.name === 'play'} disabled={busy || (!active && !canStart)}
          onClick={() => active ? void control('toggle') : start()}><TransportIcon name={playing ? 'pause' : 'play'} /></button>
        <button className="sl-icon-button" type="button" title="下一首" aria-label="下一首" aria-busy={pending?.name === 'next'} disabled={busy || !active} onClick={() => void control('next')}><TransportIcon name="next" /></button>
      </div>
      <label className="sl-mode" title={modes[visibleMode]}><TransportIcon name={visibleMode} /><span>{modes[visibleMode]}</span>
        <select aria-label="播放模式" value={visibleMode} disabled={busy} onChange={e => void control('mode', {mode:e.target.value})}>
          {(Object.keys(modes) as PlayMode[]).map(m => <option key={m} value={m}>{modes[m]}</option>)}
        </select>
      </label>
    </div>
  </div>;
}
