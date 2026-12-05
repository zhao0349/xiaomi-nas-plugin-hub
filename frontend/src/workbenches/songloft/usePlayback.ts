import { useEffect, useRef, useState } from 'react';
import { post, read } from './client';
import type { Playback } from './TransportControls';

export interface PlayerCommand { name: string; body: Record<string, unknown> }
interface PlayerView {
  path: string | null;
  data: Playback | null;
  pending: PlayerCommand | null;
  confirmationUntil: number;
  readError: string;
  commandError: string;
}
const empty = (path: string | null): PlayerView => ({ path, data: null, pending: null, confirmationUntil: 0, readError: '', commandError: '' });

export function usePlayback(path: string | null, revision: number) {
  const [view, setView] = useState<PlayerView>(() => empty(path));
  const controls = useRef<{ path: string; refresh: () => void; send: (command: PlayerCommand) => Promise<boolean> } | null>(null);
  const previousRevision = useRef(revision);

  useEffect(() => {
    if (!path) return;
    let timer: number;
    let request: AbortController | null = null;
    let command: AbortController | null = null;
    let closed = false;

    function update(fields: Partial<PlayerView>) {
      if (!closed) setView(prev => ({ ...(prev.path === path ? prev : empty(path)), ...fields }));
    }
    function schedule() {
      window.clearTimeout(timer);
      if (!closed && !document.hidden && !command) timer = window.setTimeout(refresh, 2000);
    }
    async function status() {
      const controller = new AbortController();
      request?.abort();
      request = controller;
      try {
        const data = await read<Playback>(path!, controller.signal);
        if (!controller.signal.aborted) update({ data, readError: '', ...(data.positionConfirmed === true ? { confirmationUntil: 0 } : {}) });
      } catch (error) {
        if (!controller.signal.aborted) update({ readError: error instanceof Error ? error.message : '无法读取音箱状态。' });
      } finally {
        if (request === controller) { request = null; schedule(); }
      }
    }
    function refresh() {
      window.clearTimeout(timer);
      if (!document.hidden && !command) void status();
    }
    async function send(intent: PlayerCommand) {
      if (command || closed) return false;
      const controller = new AbortController();
      command = controller;
      window.clearTimeout(timer);
      request?.abort();
      update({ pending: intent, commandError: '' });
      try {
        await post(path!.split('?')[0] + '/' + intent.name, intent.body, controller.signal);
        if (!closed) {
          // Allow one five-second renderer sample and the following UI poll.
          if (intent.name !== 'mode') update({ confirmationUntil: performance.now() + 8000 });
          await status();
        }
        return !closed;
      } catch (error) {
        if (!controller.signal.aborted) update({ commandError: error instanceof Error ? error.message : '音箱操作失败。' });
        return false;
      } finally {
        command = null;
        update({ pending: null });
        schedule();
      }
    }
    controls.current = { path, send, refresh };
    refresh();
    document.addEventListener('visibilitychange', refresh);
    return () => {
      closed = true;
      controls.current = null;
      window.clearTimeout(timer);
      request?.abort();
      command?.abort();
      document.removeEventListener('visibilitychange', refresh);
    };
  }, [path]);

  useEffect(() => {
    if (previousRevision.current !== revision) controls.current?.refresh();
    previousRevision.current = revision;
  }, [revision]);

  return { ...(view.path === path ? view : empty(path)), send: (name: string, body: Record<string, unknown>) => {
    const active = controls.current;
    return active && active.path === path ? active.send({ name, body }) : Promise.resolve(false);
  } };
}
