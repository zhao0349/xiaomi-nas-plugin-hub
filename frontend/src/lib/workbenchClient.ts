import type { StandaloneWorkbenchPluginId } from './pluginWorkbenches';

// SDK unix-http plugins use the Hub session. Only the legacy bridges issue plugin-specific tokens.
export const PLUGIN_SESSION_HEADER_MAP: Record<string, string> & Record<Exclude<StandaloneWorkbenchPluginId, 'songloft' | 'micloudbackup'>, string> = {
  nvr: 'X-Nvr-Session',
  dockerctl: 'X-Dockerctl-Session',
  pcbackup: 'X-Pcbackup-Session',
  webdav: 'X-Webdav-Session',
  qbittorrent: 'X-Qbittorrent-Session',
  motrix: 'X-Motrix-Session',
  '115sync': 'X-115sync-Session',
  aliyundrivesync: 'X-Aliyundrivesync-Session',
};

export interface WorkbenchRuntimeContext {
  pluginId: StandaloneWorkbenchPluginId;
  basePath: string;
  marketPath: string;
  sessionToken: string;
  csrfToken: string;
  sessionHeaderName: string;
  assetBase?: string;
}

const inlineRuntimeContextMap = new Map<StandaloneWorkbenchPluginId, WorkbenchRuntimeContext>();

export function normalizeSafeAssetBase(rawAssetBase?: string | null): string {
  const trimmed = (rawAssetBase ?? '').trim();
  if (!trimmed || /^__[A-Z0-9_]+__$/.test(trimmed)) {
    return '';
  }
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
      return '';
    }
    return parsed.href;
  } catch {
    return '';
  }
}

export function setInlineWorkbenchRuntimeContext(
  pluginId: StandaloneWorkbenchPluginId,
  ctx: WorkbenchRuntimeContext | null,
): void {
  if (!ctx) {
    inlineRuntimeContextMap.delete(pluginId);
    return;
  }
  const cleanBase = cleanSafeSameOriginPath(ctx.basePath).replace(/\/+$/, '');
  if (!cleanBase) {
    inlineRuntimeContextMap.delete(pluginId);
    return;
  }
  const cleanMarket = cleanSafeSameOriginPath(ctx.marketPath);
  const marketPath = cleanMarket
    ? cleanMarket.endsWith('/')
      ? cleanMarket
      : `${cleanMarket}/`
    : '/';
  inlineRuntimeContextMap.set(pluginId, {
    pluginId,
    basePath: cleanBase,
    marketPath,
    sessionToken: String(ctx.sessionToken ?? '').trim(),
    csrfToken: String(ctx.csrfToken ?? '').trim(),
    sessionHeaderName: PLUGIN_SESSION_HEADER_MAP[pluginId],
    assetBase: normalizeSafeAssetBase(ctx.assetBase),
  });
}

export interface WorkbenchApiResult<T> {
  ok: boolean;
  status: number;
  data: T | null;
  error: string | null;
  errorCode: string | null;
  timedOut: boolean;
  networkError: boolean;
}

function cleanSafeSameOriginPath(rawValue: string | null | undefined): string {
  const trimmed = (rawValue ?? '').trim().replace(/^\/[A-Za-z]:(?=\/|$)/, '');
  if (!trimmed || /^__[A-Z0-9_]+__$/.test(trimmed)) {
    return '';
  }
  if (
    // eslint-disable-next-line no-control-regex -- reject ASCII control characters in API paths
    /[\x00-\x1f\x7f\\]/.test(trimmed) ||
    /^\/\//.test(trimmed) ||
    /^[A-Za-z][A-Za-z0-9+.-]*:/.test(trimmed)
  ) {
    return '';
  }
  const pathOnly = trimmed.split(/[?#]/)[0];
  let decodedPath = pathOnly;
  try {
    decodedPath = decodeURIComponent(pathOnly);
  } catch {
    return '';
  }
  if (
    decodedPath.includes('\\') ||
    /(?:^|\/)\.\.(?:\/|$)/.test(pathOnly) ||
    /(?:^|\/)\.\.(?:\/|$)/.test(decodedPath)
  ) {
    return '';
  }
  return pathOnly.startsWith('/') ? pathOnly : '';
}

function readMetaTag(doc: Document | undefined, name: string): string {
  if (!doc || typeof doc.querySelector !== 'function') {
    return '';
  }
  const el = doc.querySelector<HTMLMetaElement>(`meta[name="${name}"]`);
  const content = el?.content?.trim() ?? '';
  if (!content || /^__[A-Z0-9_]+__$/.test(content)) {
    return '';
  }
  return content;
}

function escapeRegExp(input: string): string {
  return input.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

export function readMicroAppPublicPath(): string {
  try {
    const g = globalThis as { __MICRO_APP_PUBLIC_PATH__?: unknown };
    if (typeof g.__MICRO_APP_PUBLIC_PATH__ === 'string' && g.__MICRO_APP_PUBLIC_PATH__.trim()) {
      return g.__MICRO_APP_PUBLIC_PATH__.trim();
    }
  } catch {
    // Ignore restricted global lookup
  }
  if (typeof window !== 'undefined') {
    try {
      const w = window as unknown as { __MICRO_APP_PUBLIC_PATH__?: unknown };
      if (typeof w.__MICRO_APP_PUBLIC_PATH__ === 'string' && w.__MICRO_APP_PUBLIC_PATH__.trim()) {
        return w.__MICRO_APP_PUBLIC_PATH__.trim();
      }
    } catch {
      // Ignore sandbox getter errors
    }
  }
  return '';
}

export function resolveWorkbenchRuntimeContext(
  pluginId: StandaloneWorkbenchPluginId,
  doc?: Document | null,
  loc?: { pathname?: string } | null,
): WorkbenchRuntimeContext | null {
  if (doc === undefined && loc === undefined) {
    const inlineCtx = inlineRuntimeContextMap.get(pluginId);
    if (inlineCtx) {
      return inlineCtx;
    }
  }
  const targetDoc =
    doc === undefined ? (typeof document !== 'undefined' ? document : undefined) : (doc ?? undefined);
  const targetLoc =
    loc === undefined
      ? typeof window !== 'undefined'
        ? window.location
        : undefined
      : (loc ?? undefined);

  const metaBase = cleanSafeSameOriginPath(readMetaTag(targetDoc, 'plugin-base-path')).replace(
    /\/+$/,
    '',
  );
  let basePath = '';
  if (metaBase && !metaBase.includes('__')) {
    basePath = metaBase;
  } else if (targetLoc?.pathname) {
    const cleanPath = cleanSafeSameOriginPath(targetLoc.pathname);
    if (cleanPath) {
      const pidEsc = escapeRegExp(pluginId);
      const routeRe = new RegExp(
        `^(\\/plugin\\/[^/]+\\/pluginhub\\/apps\\/${pidEsc}|\\/plugin\\/[^/]+\\/xmhub${pidEsc}|\\/plugin\\/[^/]+\\/${pidEsc}|\\/apps\\/${pidEsc}|\\/${pidEsc})(?:\\/|$)`,
        'i',
      );
      const match = cleanPath.match(routeRe);
      if (match) {
        basePath = match[1].replace(/\/+$/, '');
      }
    }
  }

  if (!basePath) {
    return null;
  }

  const rawMarket = cleanSafeSameOriginPath(readMetaTag(targetDoc, 'plugin-market-path'));
  let marketPath = '/';
  if (rawMarket) {
    marketPath = rawMarket.endsWith('/') ? rawMarket : `${rawMarket}/`;
  } else {
    const pluginUidMatch = basePath.match(/^(\/plugin\/[^/]+)\//);
    if (pluginUidMatch) {
      marketPath = `${pluginUidMatch[1]}/pluginhub/`;
    }
  }

  const safeAssetBase = normalizeSafeAssetBase(readMicroAppPublicPath());
  return {
    pluginId,
    basePath,
    marketPath,
    sessionToken: readMetaTag(targetDoc, 'session-token'),
    csrfToken: readMetaTag(targetDoc, 'csrf-token'),
    sessionHeaderName: PLUGIN_SESSION_HEADER_MAP[pluginId],
    ...(safeAssetBase ? { assetBase: safeAssetBase } : {}),
  };
}

export function buildEndpointUrl(
  basePath: string,
  apiPath: string,
  assetBase?: string,
): string {
  const cleanApi = apiPath.startsWith('/') ? apiPath : `/${apiPath}`;
  const relPath = `${basePath.replace(/\/+$/, '')}${cleanApi}`;
  const safeBase = normalizeSafeAssetBase(assetBase);
  if (safeBase && typeof URL === 'function') {
    try {
      return new URL(relPath, safeBase).href;
    } catch {
      return relPath;
    }
  }
  return relPath;
}

async function requestWorkbenchApi<T>(
  ctx: WorkbenchRuntimeContext,
  method: 'GET' | 'POST',
  apiPath: string,
  bodyObj?: unknown,
  options?: {
    timeoutMs?: number;
    signal?: AbortSignal;
    fetchImpl?: typeof fetch;
    credentials?: RequestCredentials;
    rawBody?: BodyInit;
    contentType?: string;
  },
): Promise<WorkbenchApiResult<T>> {
  const fetchFn = options?.fetchImpl ?? (typeof fetch === 'function' ? fetch : undefined);
  if (!fetchFn) {
    return {
      ok: false,
      status: 0,
      data: null,
      error: '当前运行环境不支持 fetch 网络请求',
      errorCode: 'FETCH_UNAVAILABLE',
      timedOut: false,
      networkError: true,
    };
  }

  const headers: Record<string, string> = {
    Accept: 'application/json',
  };
  if (ctx.sessionToken) {
    headers[ctx.sessionHeaderName] = ctx.sessionToken;
  }
  if (method === 'POST') {
    headers['Content-Type'] = options?.rawBody !== undefined
      ? (options.contentType || 'application/octet-stream')
      : 'application/json';
    if (ctx.csrfToken) {
      headers['X-CSRF-Token'] = ctx.csrfToken;
    }
  }

  const timeoutMs = options?.timeoutMs ?? (method === 'GET' ? 8000 : 15000);
  const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
  let timedOut = false;
  let externalAborted = false;

  const onExternalAbort = () => {
    externalAborted = true;
    controller?.abort();
  };
  if (options?.signal) {
    if (options.signal.aborted) {
      onExternalAbort();
    } else if (typeof options.signal.addEventListener === 'function') {
      options.signal.addEventListener('abort', onExternalAbort, { once: true });
    }
  }

  const timerId =
    controller && typeof globalThis.setTimeout === 'function'
      ? globalThis.setTimeout(() => {
          timedOut = true;
          controller.abort();
        }, timeoutMs)
      : null;

  try {
    const resp = await fetchFn(buildEndpointUrl(ctx.basePath, apiPath, ctx.assetBase), {
      method,
      credentials: options?.credentials ?? 'same-origin',
      cache: 'no-store',
      headers,
      body: options?.rawBody !== undefined
        ? options.rawBody
        : method === 'POST'
          ? JSON.stringify(bodyObj ?? {})
          : undefined,
      signal: controller?.signal,
    });

    const parsed = (await resp.json().catch(() => null)) as
      | (Record<string, unknown> & { ok?: unknown; error?: unknown; errorCode?: unknown })
      | null;
    const errorCode =
      parsed && typeof parsed.errorCode === 'string' && parsed.errorCode.trim()
        ? parsed.errorCode.trim()
        : null;
    const serverError =
      parsed && typeof parsed.error === 'string' && parsed.error.trim()
        ? parsed.error.trim()
        : null;

    if (!resp.ok || !parsed || parsed.ok !== true) {
      return {
        ok: false,
        status: resp.status,
        data: (parsed as T | null) ?? null,
        error: serverError || (resp.ok ? '服务端未返回有效的操作确认' : `服务端请求未成功 (${resp.status})`),
        errorCode,
        timedOut: false,
        networkError: false,
      };
    }

    return {
      ok: true,
      status: resp.status,
      data: (parsed as T | null) ?? null,
      error: null,
      errorCode,
      timedOut: false,
      networkError: false,
    };
  } catch (err) {
    if (externalAborted) {
      return {
        ok: false,
        status: 0,
        data: null,
        error: '请求已取消',
        errorCode: 'ABORTED',
        timedOut: false,
        networkError: false,
      };
    }
    if (timedOut || (err instanceof Error && err.name === 'AbortError')) {
      return {
        ok: false,
        status: 0,
        data: null,
        error: '请求超时，请检查 NAS 服务运行状态后重试',
        errorCode: 'TIMEOUT',
        timedOut: true,
        networkError: true,
      };
    }
    return {
      ok: false,
      status: 0,
      data: null,
      error: err instanceof Error && err.message ? err.message : '网络连接失败，请稍后重试',
      errorCode: 'NETWORK_ERROR',
      timedOut: false,
      networkError: true,
    };
  } finally {
    if (timerId !== null && typeof globalThis.clearTimeout === 'function') {
      globalThis.clearTimeout(timerId);
    }
    if (options?.signal && typeof options.signal.removeEventListener === 'function') {
      options.signal.removeEventListener('abort', onExternalAbort);
    }
  }
}

export function workbenchApiGet<T = Record<string, unknown>>(
  ctx: WorkbenchRuntimeContext,
  apiPath: string,
  options?: {
    timeoutMs?: number;
    signal?: AbortSignal;
    fetchImpl?: typeof fetch;
    credentials?: RequestCredentials;
  },
): Promise<WorkbenchApiResult<T>> {
  return requestWorkbenchApi<T>(ctx, 'GET', apiPath, undefined, options);
}

export function workbenchApiPost<T = Record<string, unknown>>(
  ctx: WorkbenchRuntimeContext,
  apiPath: string,
  bodyObj?: unknown,
  options?: {
    timeoutMs?: number;
    signal?: AbortSignal;
    fetchImpl?: typeof fetch;
    credentials?: RequestCredentials;
  },
): Promise<WorkbenchApiResult<T>> {
  return requestWorkbenchApi<T>(ctx, 'POST', apiPath, bodyObj, options);
}

export function workbenchApiPostBinary<T = Record<string, unknown>>(
  ctx: WorkbenchRuntimeContext,
  apiPath: string,
  rawBody: Blob | ArrayBuffer | Uint8Array,
  contentType: string,
  options?: {
    timeoutMs?: number;
    signal?: AbortSignal;
    fetchImpl?: typeof fetch;
    credentials?: RequestCredentials;
  },
): Promise<WorkbenchApiResult<T>> {
  return requestWorkbenchApi<T>(ctx, 'POST', apiPath, undefined, {
    ...options,
    rawBody: rawBody as BodyInit,
    contentType,
  });
}

export function formatBackendUnavailableMessage(actionLabel: string): string {
  return `无法执行「${actionLabel}」：NAS 后端服务当前不可达或尚未就绪，请稍后重试。`;
}
