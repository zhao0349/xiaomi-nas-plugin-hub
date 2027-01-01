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
  action: 'toggle' | 'play';
  actionIcon: 'pause' | 'play';
  actionLabel: string;
  pendingText: string | null;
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
  const pendingToggle = active && toggling;
  const action: 'toggle' | 'play' = active && canToggle ? 'toggle' : 'play';
  const actionIcon: 'pause' | 'play' = playing ? 'pause' : 'play';
  const actionLabel = action === 'toggle'
    ? (playing ? `暂停《${track.title}》` : `继续播放《${track.title}》`)
    : `从《${track.title}》开始播放`;
  const pendingText = pendingPlay
    ? '正在点播…'
    : pendingToggle
      ? (playing ? '正在暂停…' : '正在继续播放…')
      : null;

  return {
    active,
    playing,
    paused,
    buffering,
    pendingPlay,
    pendingToggle,
    action,
    actionIcon,
    actionLabel,
    pendingText,
  };
}
