import { useEffect, useState } from 'react';
import { buildEndpointUrl, resolveWorkbenchRuntimeContext, workbenchApiGet, workbenchApiPost } from '../../lib/workbenchClient';

export interface EngineState {
  running: boolean;
  libraryPath: string;
  serverUrl: string;
  suggestedUrls: string[];
  engineError?: string;
  scan?: { status: string; scanned_files: number; total_files: number; local_song_count: number; error?: string };
}

function context() {
  const ctx = resolveWorkbenchRuntimeContext('songloft');
  if (!ctx) throw new Error('无法识别插件入口，请从插件市场重新打开小爱点歌台。');
  return { ...ctx, sessionToken: '', csrfToken: '' };
}

export async function readCover(songId: number, signal: AbortSignal) {
  const ctx = context();
  const url = buildEndpointUrl(ctx.basePath, `/api/cover?songId=${songId}`, ctx.assetBase);
  const response = await fetch(url, { signal, credentials: 'include' });
  return response.ok ? response.blob() : null;
}

export async function post<T = unknown>(path: string, body: unknown = {}, signal?: AbortSignal): Promise<T> {
  const result = await workbenchApiPost<T>(context(), '/api/' + path, body, { credentials: 'include', timeoutMs: 60000, signal });
  if (!result.ok || !result.data) throw new Error(result.error || '请求失败，请重试。');
  return result.data;
}

export async function read<T>(path: string, signal: AbortSignal): Promise<T> {
  const result = await workbenchApiGet<T>(context(), '/api/' + path, { credentials: 'include', signal });
  if (!result.ok || !result.data) throw new Error(result.error || '读取失败，请重试。');
  return result.data;
}

interface ReadResult<T> {
  path: string | null;
  data: T | null;
  error: string;
}

export function useRead<T>(path: string | null, revision: number, pollMs = 0) {
  const empty = { path, data: null, error: '' };
  const [result, setResult] = useState<ReadResult<T>>(empty);
  useEffect(() => {
    if (!path) return;
    const controller = new AbortController();
    let timer: number;
    const read = async () => {
      try {
        const res = await workbenchApiGet<T>(context(), '/api/' + path, { signal: controller.signal, credentials: 'include' });
        if (!controller.signal.aborted) setResult(prev => ({
          path, data: res.ok ? res.data : (prev.path === path ? prev.data : null), error: res.error || '',
        }));
      } catch (error) {
        if (!controller.signal.aborted) setResult({ path, data: null, error: String(error instanceof Error ? error.message : error) });
      }
      if (pollMs && !controller.signal.aborted) schedule();
    };
    const schedule = () => { timer = window.setTimeout(() => { if (document.hidden) schedule(); else void read(); }, pollMs); };
    void read();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [path, revision, pollMs]);
  return result.path === path ? result : empty;
}

export function useAction() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const run = async (action: () => Promise<void>) => {
    setBusy(true);
    setError('');
    try { await action(); }
    catch (e) { setError(e instanceof Error ? e.message : '操作失败，请重试。'); }
    finally { setBusy(false); }
  };
  return { busy, error, run };
}
