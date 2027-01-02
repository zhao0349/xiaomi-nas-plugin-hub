import { createContext, useContext, useEffect, useRef, useState } from 'react';
import { buildEndpointUrl, resolveWorkbenchRuntimeContext, workbenchApiGet, workbenchApiPost } from '../../../frontend/src/lib/workbenchClient';
import type { OtherPlayback } from './TransportControls';

export class SongloftApiError extends Error {
  readonly code: string | null;
  readonly status: number;
  constructor(message: string, code: string | null, status: number) {
    super(message);
    this.name = 'SongloftApiError';
    this.code = code;
    this.status = status;
  }
}

export class TakeoverRequiredError extends Error {
  readonly otherPlayback: OtherPlayback;
  constructor(message: string, otherPlayback: OtherPlayback) {
    super(message);
    this.name = 'TakeoverRequiredError';
    this.otherPlayback = otherPlayback;
  }
}

export interface EngineState {
  running: boolean;
  libraryPath: string;
  serverUrl: string;
  suggestedUrls: string[];
  engineError?: string;
  scan?: {
    status: string;
    scanned_files: number;
    total_files: number;
    local_song_count: number;
    failed_files?: number;
    error?: string;
  };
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
  if (!result.ok || !result.data) {
    const other = result.data && typeof result.data === 'object' && 'otherPlayback' in result.data
      ? (result.data as { otherPlayback?: OtherPlayback }).otherPlayback : undefined;
    if (result.status === 409 && result.errorCode === 'OTHER_MODE_PLAYING' && other) {
      throw new TakeoverRequiredError(result.error || '另一播放方式正在播放，确认后将切换并接管播放。', other);
    }
    throw new SongloftApiError(result.error || '请求失败，请重试。', result.errorCode ?? null, result.status);
  }
  return result.data;
}

export async function read<T>(path: string, signal: AbortSignal): Promise<T> {
  const result = await workbenchApiGet<T>(context(), '/api/' + path, { credentials: 'include', signal });
  if (!result.ok || !result.data) {
    throw new SongloftApiError(result.error || '读取失败，请重试。', result.errorCode ?? null, result.status);
  }
  return result.data;
}

interface ReadResult<T> {
  path: string | null;
  data: T | null;
  error: string;
}

interface CachedRead {
  data?: unknown;
  checked: number;
  revision: number;
  pending?: { controller: AbortController; promise: Promise<ReadResult<unknown>> };
}
export function createSongloftReads() { return new Map<string, CachedRead>(); }
export const SongloftReads = createContext<ReturnType<typeof createSongloftReads> | null>(null);

export interface SongloftAccountList { accounts: { id: string; name: string; loggedIn: boolean }[] }
export interface SongloftDeviceList { devices: { id: string; accountId?: string; name: string }[] }

function isCloudList(key: string | null) {
  return key === 'accounts' || key === 'devices';
}

function retainedData(key: string | null, entry: CachedRead | undefined, revision: number) {
  return entry?.revision === revision || isCloudList(key) ? entry?.data : undefined;
}

// Both lists can be off-screen when logout completes. Replace their snapshots
// before refreshing so even a late response cannot put the removed rows back.
export function removeAccountFromReads(cache: Map<string, CachedRead>, accountId: string) {
  function prune<T>(key: string, filter: (data: T) => T) {
    const entry = cache.get(key);
    if (!entry) return;
    entry.pending?.controller.abort();
    if (entry.data === undefined) cache.delete(key);
    else cache.set(key, { data: filter(entry.data as T), checked: 0, revision: entry.revision });
  }
  prune<SongloftAccountList>('accounts', data => ({ ...data, accounts: data.accounts.filter(a => a.id !== accountId) }));
  prune<SongloftDeviceList>('devices', data => ({ ...data, devices: data.devices.filter(d => d.accountId !== accountId) }));
}

function cacheKey(path: string | null) {
  if (path?.startsWith('library/songs?') || path === 'library/playlists' || path === 'library/sources' || isCloudList(path)) return path;
  if (path === 'local/devices' || path === 'local/devices?refresh=1') return 'local/devices';
  return null;
}

async function fetchView<T>(path: string, signal: AbortSignal): Promise<ReadResult<T>> {
  const res = await workbenchApiGet<T>(context(), '/api/' + path, { signal, credentials: 'include' });
  return { path, data: res.ok ? res.data : null, error: res.error || '' };
}

function retainedRead<T>(cache: Map<string, CachedRead>, key: string, path: string, revision: number): Promise<ReadResult<T>> {
  const entry = cache.get(key);
  if (entry?.revision === revision) {
    if (entry.pending) return entry.pending.promise as Promise<ReadResult<T>>;
    if (entry.data !== undefined && Date.now() - entry.checked < 15000) {
      return Promise.resolve({ path, data: entry.data as T, error: '' });
    }
  }
  entry?.pending?.controller.abort();
  const controller = new AbortController();
  const next: CachedRead = { data: retainedData(key, entry, revision), checked: 0, revision };
  const url = key === 'local/devices' && entry?.revision === revision ? key : path;
  const promise = fetchView<T>(url, controller.signal).then(result => {
    if (result.data !== null) { next.data = result.data; next.checked = Date.now(); }
    return result;
  }).finally(() => { next.pending = undefined; });
  next.pending = { controller, promise };
  cache.delete(key);
  cache.set(key, next);
  // Keep recent track searches and pages within this mounted workbench.
  if (cache.size > 40) {
    const oldest = [...cache].find(([name, value]) => !value.pending && !isCloudList(name));
    if (oldest) cache.delete(oldest[0]);
  }
  return promise;
}

export function useRead<T>(path: string | null, revision: number, pollMs = 0) {
  const cache = useContext(SongloftReads);
  const key = cacheKey(path);
  const entry = key && cache ? cache.get(key) : undefined;
  const retained = retainedData(key, entry, revision) as T | undefined;
  const empty = { path, data: retained ?? null, error: '' };
  const [result, setResult] = useState<ReadResult<T>>(empty);
  useEffect(() => {
    if (!path) return;
    const controller = new AbortController();
    let timer: number;
    const read = async () => {
      try {
        const res = key && cache ? await retainedRead<T>(cache, key, path, revision) : await fetchView<T>(path, controller.signal);
        if (!controller.signal.aborted) setResult(prev => ({
          path, data: res.data ?? (prev.path === path ? prev.data : null), error: res.error,
        }));
      } catch (error) {
        if (!controller.signal.aborted) setResult(prev => ({ path, data: prev.path === path ? prev.data : null, error: error instanceof Error ? error.message : '读取失败，请重试。' }));
      }
      if (pollMs && !controller.signal.aborted) schedule();
    };
    const schedule = () => { timer = window.setTimeout(() => { if (document.hidden) schedule(); else void read(); }, pollMs); };
    void read();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [path, revision, pollMs, cache, key]);
  // The shared snapshot reflects confirmed logouts even when the component's
  // last successful response predates them. Show refresh errors alongside it.
  if (cache && isCloudList(key)) return { ...empty, error: result.path === path ? result.error : '' };
  return result.path === path ? { ...result, data: result.data ?? retained ?? null } : empty;
}

export function useAction() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const running = useRef(false);
  const run = async (action: () => Promise<void>) => {
    if (running.current) return;
    running.current = true;
    setBusy(true);
    setError('');
    try { await action(); }
    catch (e) { setError(e instanceof Error ? e.message : '操作失败，请重试。'); }
    finally {
      running.current = false;
      setBusy(false);
    }
  };
  return { busy, error, run };
}
