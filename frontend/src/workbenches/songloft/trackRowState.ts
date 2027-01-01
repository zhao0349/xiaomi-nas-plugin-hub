import type { Playback } from './TransportControls';

export interface TrackRowContext {
  playback?: Playback | null;
  list: { id: number; isLibrary: boolean };
  track: { id: number; title: string };
  starting?: Record<string, unknown>;
  toggling?: boolean;
  canToggle?: boolean;
}

export interface TrackRowState {
  active: boolean;
  playing: boolean;
  paused: boolean;
  buffering: boolean;
  pendingPlay: boolean;
  pendingToggle: boolean;
  disabled: boolean;
  action: 'toggle' | 'play' | 'wait';
  actionIcon: 'pause' | 'play';
  actionLabel: string;
  pendingText: string | null;
}

export interface TransportPrimaryContext {
  playback?: Playback | null;
  pending?: { name: string } | null;
  canStart: boolean;
}

export interface TransportPrimaryState {
  active: boolean;
  playing: boolean;
  paused: boolean;
  buffering: boolean;
  action: 'toggle' | 'start' | 'wait';
  icon: 'pause' | 'play';
  label: string;
  disabled: boolean;
  ariaBusy: boolean;
}

const ACTIVE_STATES = new Set(['playing', 'paused', 'buffering']);

export function isTrackRowActive(
  playback: Playback | null | undefined,
  list: { id: number; isLibrary: boolean },
  track: { id: number },
): boolean {
  if (!playback || !ACTIVE_STATES.has(playback.state)) return false;
  if (playback.song?.id !== track.id) return false;
  return playback.playlistId == null || playback.playlistId === list.id || list.isLibrary;
}

export function resolveTransportPrimaryState({
  playback,
  pending,
  canStart,
}: TransportPrimaryContext): TransportPrimaryState {
  const playing = playback?.state === 'playing';
  const paused = playback?.state === 'paused';
  const buffering = playback?.state === 'buffering';
  const active = playing || paused;
  const busy = Boolean(pending);
  const action: 'toggle' | 'start' | 'wait' = buffering ? 'wait' : active ? 'toggle' : 'start';
  const icon: 'pause' | 'play' = action === 'toggle' && playing ? 'pause' : 'play';
  const label = buffering
    ? '正在缓冲…'
    : action === 'toggle'
      ? (playing ? '暂停' : '继续播放')
      : '播放';
  const disabled = busy || buffering || (action === 'start' && !canStart);
  const ariaBusy = pending?.name === 'toggle' || pending?.name === 'play' || buffering;

  return {
    active,
    playing,
    paused,
    buffering,
    action,
    icon,
    label,
    disabled,
    ariaBusy,
  };
}

export function resolveTrackRowState({
  playback,
  list,
  track,
  starting,
  toggling = false,
  canToggle = true,
}: TrackRowContext): TrackRowState {
  const active = isTrackRowActive(playback, list, track);
  const playing = active && playback?.state === 'playing';
  const paused = active && playback?.state === 'paused';
  const buffering = active && playback?.state === 'buffering';
  const pendingPlay = starting?.playlistId === list.id && starting?.songId === track.id;
  const action: 'toggle' | 'play' | 'wait' = buffering
    ? 'wait'
    : (playing || paused) && canToggle
      ? 'toggle'
      : 'play';
  const pendingToggle = action === 'toggle' && toggling;
  const disabled = action === 'wait';
  const actionIcon: 'pause' | 'play' = action === 'toggle' && playing ? 'pause' : 'play';
  const actionLabel = action === 'wait'
    ? `正在缓冲…（${track.title}）`
    : action === 'toggle'
      ? (playing ? `暂停《${track.title}》` : `继续播放《${track.title}》`)
      : `从《${track.title}》开始播放`;
  const pendingText = pendingPlay
    ? '正在点播…'
    : pendingToggle
      ? (playing ? '正在暂停…' : '正在继续播放…')
      : buffering
        ? '正在缓冲…'
        : null;

  return {
    active,
    playing,
    paused,
    buffering,
    pendingPlay,
    pendingToggle,
    disabled,
    action,
    actionIcon,
    actionLabel,
    pendingText,
  };
}
