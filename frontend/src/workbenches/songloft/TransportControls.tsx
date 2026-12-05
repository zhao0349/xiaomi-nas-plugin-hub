import { useEffect, useRef, useState } from 'react';

export type PlayMode = 'order' | 'random' | 'single' | 'loop';
type SymbolName = PlayMode | 'previous' | 'play' | 'pause' | 'next';
export interface Playback {
  state: string;
  position: number;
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

function Progress({ playback, disabled, seek }: {
  playback: Playback | null; disabled: boolean; seek: (seconds: number) => Promise<void>;
}) {
  const duration = Math.max(0, Math.floor(playback?.duration || 0));
  const [position, setPosition] = useState(0);
  const [draft, setDraft] = useState<number | null>(null);
  const pointer = useRef(false);
  const seekInFlight = useRef(false);
  useEffect(() => {
    const start = Math.max(0, playback?.position || 0);
    const observed = performance.now();
    const update = () => setPosition(Math.min(duration, start + (playback?.state === 'playing' ? (performance.now() - observed) / 1000 : 0)));
    update();
    if (playback?.state !== 'playing') return;
    const timer = window.setInterval(update, 500);
    return () => window.clearInterval(timer);
  }, [playback, duration]);
  const positionShown = Math.min(duration, draft ?? position);
  const commit = async (value: number) => {
    if (disabled || !duration || seekInFlight.current) return;
    const next = Math.max(0, Math.min(duration - 1, value));
    seekInFlight.current = true;
    setDraft(next);
    try { await seek(next); }
    finally { seekInFlight.current = false; setDraft(null); }
  };
  return <div className="sl-timeline">
    <input type="range" min="0" max={duration || 1} value={Math.floor(positionShown)} step="1"
      disabled={disabled || !duration} aria-label="播放进度" aria-valuetext={timeLabel(positionShown) + ' / ' + timeLabel(duration)}
      style={{ '--sl-progress': `${duration ? 100 * positionShown / duration : 0}%` } as React.CSSProperties}
      onPointerDown={e => { pointer.current = true; e.currentTarget.setPointerCapture(e.pointerId); }}
      onPointerCancel={() => { pointer.current = false; setDraft(null); }}
      onChange={e => { const value = e.currentTarget.valueAsNumber; if (pointer.current) setDraft(value); else void commit(value); }}
      onPointerUp={e => { if (pointer.current) { pointer.current = false; void commit(e.currentTarget.valueAsNumber); } }} />
    <div className="sl-times"><span>{timeLabel(positionShown)}</span><span>{timeLabel(duration)}</span></div>
  </div>;
}

export function TransportControls({ playback, mode, busy, canStart, start, control }: {
  playback: Playback | null; mode: PlayMode; busy: boolean; canStart: boolean; start: () => void;
  control: (command: string, data?: Record<string, unknown>) => Promise<void>;
}) {
  const active = playback?.state === 'paused' || playback?.state === 'playing';
  const playing = playback?.state === 'playing';
  return <div className="sl-transport">
    <Progress key={playback?.song?.id || 0} playback={playback} disabled={busy || !active} seek={seconds => control('seek', {position: seconds})} />
    <div className="sl-buttons">
      <div className="sl-transport-group">
        <button className="sl-icon-button" type="button" title="上一首" aria-label="上一首" disabled={busy || !active} onClick={() => void control('previous')}><TransportIcon name="previous" /></button>
        <button className="sl-icon-button sl-main-play" type="button" title={playing ? '暂停' : '播放'} aria-label={playing ? '暂停' : active ? '继续播放' : '播放'}
          disabled={busy || (!active && !canStart)} onClick={() => active ? void control('toggle') : start()}><TransportIcon name={playing ? 'pause' : 'play'} /></button>
        <button className="sl-icon-button" type="button" title="下一首" aria-label="下一首" disabled={busy || !active} onClick={() => void control('next')}><TransportIcon name="next" /></button>
      </div>
      <label className="sl-mode" title={modes[mode]}><TransportIcon name={mode} /><span>{modes[mode]}</span>
        <select aria-label="播放模式" value={mode} disabled={busy} onChange={e => void control('mode', {mode:e.target.value})}>
          {(Object.keys(modes) as PlayMode[]).map(m => <option key={m} value={m}>{modes[m]}</option>)}
        </select>
      </label>
    </div>
  </div>;
}
