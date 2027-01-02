import { useEffect, useRef, useState } from 'react';
import { post, read, TakeoverRequiredError } from './client';
import type { OtherPlayback, Playback } from './TransportControls';
import { commandClock, confirmationMs, reportedClock, type PlaybackClock } from './playbackClock';

export interface PlayerCommand { name: string; body: Record<string, unknown> }
export interface TakeoverPrompt { command: PlayerCommand; otherPlayback: OtherPlayback }
interface PlayerView {
  path: string | null;
  data: Playback | null;
  clock: PlaybackClock | null;
  pending: PlayerCommand | null;
  confirmationUntil: number;
  takeoverPrompt: TakeoverPrompt | null;
  takeoverError: string;
  readError: string;
  commandError: string;
}
const empty = (path: string | null): PlayerView => ({
  path, data: null, clock: null, pending: null, confirmationUntil: 0, takeoverPrompt: null, takeoverError: '', readError: '', commandError: '',
});

export function usePlayback(path: string | null, revision: number) {
  const [view, setView] = useState<PlayerView>(() => empty(path));
  const controls = useRef<{
    path: string;
    refresh: () => void;
    send: (command: PlayerCommand, keepTakeoverPrompt?: boolean) => Promise<boolean>;
    dismissTakeover: () => void;
    confirmTakeover: () => Promise<boolean>;
  } | null>(null);
  const previousRevision = useRef(revision);

  useEffect(() => {
    setView(empty(path));
    if (!path) return;
    let timer: number;
    let request: AbortController | null = null;
    let sending = false;
    let closed = false;
    let clock: PlaybackClock | null = null;
    let currentPrompt: TakeoverPrompt | null = null;

    function update(fields: Partial<PlayerView>) {
      if (!closed) setView(prev => ({ ...(prev.path === path ? prev : empty(path)), ...fields }));
    }
    function schedule() {
      window.clearTimeout(timer);
      if (!closed && !document.hidden && !sending) timer = window.setTimeout(refresh, 2000);
    }
    async function status() {
      const controller = new AbortController();
      request?.abort();
      request = controller;
      try {
        let data = await read<Playback>(path!, controller.signal);
        if (!controller.signal.aborted) {
          clock = reportedClock(clock, data, performance.now());
          if (clock && (data.state === 'paused' || data.state === 'playing') && clock.running !== (data.state === 'playing')) {
            data = { ...data, state: clock.running ? 'playing' : 'paused', seekPending: false,
              positionConfirmed: false, positionEstimated: true, positionSampleAgeMs: null, positionSampledAtMs: null };
          }
          update({ data, clock, readError: '', ...(data.positionConfirmed === true ? { confirmationUntil: 0 } : {}) });
        }
      } catch (error) {
        if (!controller.signal.aborted) update({ readError: error instanceof Error ? error.message : '无法读取音箱状态。' });
      } finally {
        if (request === controller) { request = null; schedule(); }
      }
    }
    function refresh() {
      window.clearTimeout(timer);
      if (!document.hidden && !sending) void status();
    }
    async function send(intent: PlayerCommand, keepTakeoverPrompt = false) {
      if (sending || closed) return false;
      sending = true;
      if (!keepTakeoverPrompt) {
        currentPrompt = null;
      }
      window.clearTimeout(timer);
      request?.abort();
      const previousClock = clock;
      clock = commandClock(clock, intent, performance.now());
      update({
        pending: intent,
        clock,
        commandError: '',
        ...(keepTakeoverPrompt ? { takeoverError: '' } : { takeoverPrompt: null, takeoverError: '' }),
      });
      try {
        const result = await post<{ seekPending?: boolean; position?: number }>(
          path!.split('?')[0] + '/' + intent.name, intent.body);
        if (!closed) {
          if (intent.name === 'seek' && result.seekPending && typeof result.position === 'number') {
            const position = result.position;
            if (clock) clock = { ...clock, position, at: performance.now(), running: false };
            const savedClock = clock;
            currentPrompt = null;
            setView(prev => prev.path === path && prev.data ? {
              ...prev, clock: savedClock, confirmationUntil: 0, readError: '', takeoverPrompt: null, takeoverError: '',
              data: { ...prev.data, state: 'paused', position, seekPending: true, positionConfirmed: false,
                positionEstimated: false, positionSampleAgeMs: null },
            } : prev);
            return true;
          }
          if (intent.name !== 'mode') update({ confirmationUntil: performance.now() + confirmationMs });
          await status();
          if (!closed) {
            currentPrompt = null;
            update({ takeoverPrompt: null, takeoverError: '' });
          }
        }
        return !closed;
      } catch (error) {
        clock = previousClock;
        if (error instanceof TakeoverRequiredError) {
          currentPrompt = { command: intent, otherPlayback: error.otherPlayback };
          update({ clock, takeoverPrompt: currentPrompt, commandError: '', takeoverError: '' });
        } else {
          const errMsg = error instanceof Error ? error.message : '音箱操作失败。';
          if (keepTakeoverPrompt && currentPrompt) {
            update({ clock, takeoverPrompt: currentPrompt, takeoverError: errMsg });
          } else {
            currentPrompt = null;
            update({ clock, takeoverPrompt: null, takeoverError: '', commandError: errMsg });
          }
        }
        return false;
      } finally {
        sending = false;
        update({ pending: null });
        schedule();
      }
    }
    function dismissTakeover() {
      if (!closed && !sending) {
        currentPrompt = null;
        update({ takeoverPrompt: null, takeoverError: '' });
      }
    }
    function confirmTakeover() {
      if (!currentPrompt || sending || closed) return Promise.resolve(false);
      const command = currentPrompt.command;
      return send({ name: command.name, body: { ...command.body, confirmTakeover: true } }, true);
    }
    controls.current = { path, send, refresh, dismissTakeover, confirmTakeover };
    refresh();
    document.addEventListener('visibilitychange', refresh);
    return () => {
      closed = true;
      currentPrompt = null;
      controls.current = null;
      window.clearTimeout(timer);
      request?.abort();
      document.removeEventListener('visibilitychange', refresh);
    };
  }, [path]);

  useEffect(() => {
    if (previousRevision.current !== revision) controls.current?.refresh();
    previousRevision.current = revision;
  }, [revision]);

  return {
    ...(view.path === path ? view : empty(path)),
    send: (name: string, body: Record<string, unknown>) => {
      const active = controls.current;
      return active && active.path === path ? active.send({ name, body }) : Promise.resolve(false);
    },
    dismissTakeover: () => {
      const active = controls.current;
      if (active && active.path === path) active.dismissTakeover();
    },
    confirmTakeover: () => {
      const active = controls.current;
      return active && active.path === path ? active.confirmTakeover() : Promise.resolve(false);
    },
  };
}
