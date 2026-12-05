import type { Playback } from './TransportControls';
import type { PlayerCommand } from './usePlayback';

// One renderer sampling period plus the next workbench poll.
export const confirmationMs = 8000;

export interface PlaybackClock {
  songId: number | null;
  position: number;
  at: number;
  running: boolean;
  sampledAt: number | null;
  anchored: boolean;
  commandAt?: number;
}

export function secondsAt(clock: PlaybackClock | null, now: number) {
  return clock ? clock.position + (clock.running ? Math.max(0, now - clock.at) / 1000 : 0) : 0;
}

export function commandClock(clock: PlaybackClock | null, command: PlayerCommand, now: number) {
  if (['play', 'next', 'previous'].includes(command.name)) {
    const songId = typeof command.body.songId === 'number' ? command.body.songId : null;
    return { songId, position: 0, at: now, running: true, sampledAt: clock?.sampledAt ?? null, anchored: true, commandAt: now };
  }
  if (!clock || (command.name !== 'toggle' && command.name !== 'seek')) return clock;
  const seeking = command.name === 'seek';
  return { ...clock, at: now, position: seeking ? Number(command.body.position) : secondsAt(clock, now),
    running: seeking ? clock.running : !clock.running, anchored: true, commandAt: now };
}

export function reportedClock(clock: PlaybackClock | null, data: Playback, now: number): PlaybackClock | null {
  if (!data.song) return null;
  const songId = data.song.id;
  const running = data.state === 'playing';
  const same = clock && (clock.songId === null || clock.songId === songId);
  const age = Math.max(0, data.positionSampleAgeMs ?? 0);
  const stamp = data.positionConfirmed ? data.positionSampledAtMs : null;
  if (same && stamp != null && clock.commandAt !== undefined && now - age < clock.commandAt) return clock;
  const fresh = typeof stamp === 'number' && (!same || clock.sampledAt === null || stamp > clock.sampledAt);
  const position = Math.max(0, data.position || 0);
  if (fresh) {
    // RelTime and the public position can be rounded to whole seconds.
    const measured = position + (running ? age / 1000 : 0);
    if (same && running && clock.running && Math.abs(measured - secondsAt(clock, now)) < 1) {
      return { ...clock, songId, sampledAt: stamp, anchored: true, commandAt: undefined };
    }
    return { songId, position: measured, at: now, running, sampledAt: stamp, anchored: true };
  }
  if (same && stamp != null && !fresh) return clock;
  // Immediately after a command the server estimate may still describe the
  // previous state. A new hardware report above always takes precedence.
  if (same && clock.commandAt !== undefined && now - clock.commandAt < confirmationMs &&
      !data.seekPending && (running || data.state === 'paused')) {
    return clock.songId === songId ? clock : { ...clock, songId };
  }
  if (same && running && clock.running && (clock.anchored || !data.positionEstimated)) {
    return clock.songId === songId ? clock : { ...clock, songId };
  }
  return { songId, position, at: now, running, sampledAt: same ? clock.sampledAt : null,
    anchored: Boolean(data.positionEstimated || data.seekPending || !running) };
}
