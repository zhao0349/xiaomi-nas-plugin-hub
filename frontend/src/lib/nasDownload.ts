import { detectFrontendHostChannel } from './navigation';
import { buildEndpointUrl, readMicroAppPublicPath, type WorkbenchRuntimeContext } from './workbenchClient';

export type NasDownloadPlatform = 'mobile_app_webview' | 'desktop_micro_app' | 'lan_browser';

export interface NasDownloadBridgeCapabilities {
  androidNormalDownload: boolean;
  windowsMicroApp: boolean;
  browserHttp: boolean;
}

export interface NasPreparedNativeFile {
  fileServicePath: string;
  filename: string;
  size: number;
  mtime: number;
  mimeType?: string;
  browserDownloadUrl?: string;
}

export interface NasDownloadDispatchResult {
  ok: boolean;
  state: 'called' | 'acknowledged' | 'failed';
  platform: NasDownloadPlatform;
  dispatchedVia:
    | 'android_normal_download'
    | 'windows_micro_app'
    | 'browser_http'
    | 'browser_blob'
    | 'none';
  message: string;
  error: string | null;
  fallbackBrowserUrl: string | null;
}

export interface NasMicroAppBridgeLike {
  name?: string;
  dispatch?: (payload: Record<string, unknown>, callback?: (res: unknown) => void) => unknown;
}

export interface NasFlutterInAppWebViewLike {
  callHandler?: (name: string, ...args: unknown[]) => unknown;
  _callHandler?: (name: string, callHandlerId: number, argsJson: string) => void;
  [callId: number]: ((res: unknown) => void) | undefined;
}

export interface NasAndroidWebViewLike {
  callHandler?: (name: string, ...args: unknown[]) => unknown;
}

export type NasAppCallbackDispatcher = ((response: unknown, requestId: unknown) => void) & {
  __xmhubPending?: Map<string, (res: unknown) => void>;
};

export interface NasWindowBridgeEnv {
  microApp?: NasMicroAppBridgeLike | null;
  proxyWindow?: NasWindowBridgeEnv | null;
  rawWindow?: NasWindowBridgeEnv | null;
  __MICRO_APP_ENVIRONMENT__?: unknown;
  __MICRO_APP_NAME__?: unknown;
  __MICRO_APP_PUBLIC_PATH__?: unknown;
  hs_callHandler?: (name: string, data: Record<string, unknown>, callback?: (res: unknown) => void) => void;
  hs_requestId?: number;
  hs_appCallBackToWeb?: NasAppCallbackDispatcher | null;
  flutter_inappwebview?: NasFlutterInAppWebViewLike | null;
  android_webview?: NasAndroidWebViewLike | null;
  WebViewJavascriptBridge?: {
    callHandler?: (name: string, data: Record<string, unknown>, callback?: (res: unknown) => void) => void;
  } | null;
  navigator?: { userAgent?: string } | null;
  location?: { origin?: string; href?: string; pathname?: string; protocol?: string } | null;
  document?: Document | null;
  parent?: NasWindowBridgeEnv | null;
}

export type NasDownloadContext = Pick<WorkbenchRuntimeContext, 'basePath' | 'assetBase'>;

export interface DispatchNasDownloadOptions {
  filename: string;
  browserDownloadUrl?: string | null;
  blob?: Blob | null;
  prepareBrowserFile?: () => Promise<{ blob: Blob; filename: string }>;
  nativeFile?: NasPreparedNativeFile | null;
  prepareNativeFile?: () => Promise<NasPreparedNativeFile>;
  ctx?: NasDownloadContext | null;
  capabilities?: Partial<NasDownloadBridgeCapabilities> | null;
  win?: NasWindowBridgeEnv | null;
  fetchImpl?: typeof fetch;
  clientUnavailableHint?: string;
}

const pendingCallbacksByWindow = new WeakMap<NasWindowBridgeEnv, Map<string, (res: unknown) => void>>();
let fallbackFlutterCallSeq = 0;

function safeReadParent(win: NasWindowBridgeEnv | null | undefined): NasWindowBridgeEnv | null {
  if (!win) {
    return null;
  }
  try {
    const parent = win.parent;
    if (parent && parent !== win) {
      // A cross-origin WindowProxy can be obtained, but reading its document throws.
      void parent.document;
      return parent;
    }
  } catch {
    // Ignore cross-origin parent frame access
  }
  return null;
}

function collectSameOriginWindows(rootWin: NasWindowBridgeEnv | null | undefined): NasWindowBridgeEnv[] {
  const windows: NasWindowBridgeEnv[] = [];
  const seen = new Set<NasWindowBridgeEnv>();
  let curr: NasWindowBridgeEnv | null | undefined = rootWin;
  for (let depth = 0; depth < 4 && curr && !seen.has(curr); depth += 1) {
    windows.push(curr);
    seen.add(curr);
    curr = safeReadParent(curr);
  }
  return windows;
}

function collectMicroAppCandidates(win?: NasWindowBridgeEnv | null): NasWindowBridgeEnv[] {
  const candidates: NasWindowBridgeEnv[] = [];
  const seen = new Set<NasWindowBridgeEnv>();
  const addCandidate = (candidate: NasWindowBridgeEnv | null | undefined) => {
    if (candidate && !seen.has(candidate)) {
      seen.add(candidate);
      candidates.push(candidate);
    }
  };
  const rootWin =
    win !== undefined
      ? win
      : typeof window !== 'undefined'
        ? (window as unknown as NasWindowBridgeEnv)
        : null;
  for (const w of collectSameOriginWindows(rootWin)) {
    addCandidate(w);
    try {
      addCandidate(w.proxyWindow);
    } catch {
      // Ignore restricted micro-app proxy getters
    }
    try {
      addCandidate(w.rawWindow);
    } catch {
      // Ignore restricted micro-app rawWindow getters
    }
  }
  if (win === undefined && typeof globalThis !== 'undefined') {
    addCandidate(globalThis as unknown as NasWindowBridgeEnv);
  }
  return candidates;
}

function getMicroAppBridge(win?: NasWindowBridgeEnv | null): {
  bridge: NasMicroAppBridgeLike | null;
  isMicroAppEnv: boolean;
  candidates: NasWindowBridgeEnv[];
} {
  const candidates = collectMicroAppCandidates(win);
  for (const w of candidates) {
    const rawMicro = w.microApp;
    if (rawMicro && typeof rawMicro.dispatch === 'function') {
      return { bridge: rawMicro, isMicroAppEnv: true, candidates };
    }
  }
  for (const w of candidates) {
    if (Boolean(w.__MICRO_APP_ENVIRONMENT__) || Boolean(w.__MICRO_APP_PUBLIC_PATH__)) {
      return { bridge: w.microApp ?? null, isMicroAppEnv: true, candidates };
    }
  }
  if (win === undefined && readMicroAppPublicPath()) {
    return { bridge: null, isMicroAppEnv: true, candidates };
  }
  return { bridge: null, isMicroAppEnv: false, candidates };
}

function resolveMicroAppAssetBase(
  ctx: NasDownloadContext,
  candidates: ReadonlyArray<NasWindowBridgeEnv>,
  useGlobalFallback: boolean,
): string {
  if (ctx.assetBase) {
    return ctx.assetBase;
  }
  for (const w of candidates) {
    try {
      if (typeof w.__MICRO_APP_PUBLIC_PATH__ === 'string' && w.__MICRO_APP_PUBLIC_PATH__.trim()) {
        return w.__MICRO_APP_PUBLIC_PATH__.trim();
      }
    } catch {
      // Ignore restricted getter
    }
  }
  return useGlobalFallback ? readMicroAppPublicPath() : '';
}

function parseBridgePayload(res: unknown): Record<string, unknown> | null {
  if (res && typeof res === 'object') {
    return res as Record<string, unknown>;
  }
  if (typeof res === 'string') {
    const trimmed = res.trim();
    if (trimmed.startsWith('{')) {
      try {
        const parsed = JSON.parse(trimmed) as unknown;
        if (parsed && typeof parsed === 'object') {
          return parsed as Record<string, unknown>;
        }
      } catch {
        return null;
      }
    }
  }
  return null;
}

function isBridgeRejectionCode(rawCode: unknown): boolean {
  if (rawCode === undefined || rawCode === null) {
    return false;
  }
  if (typeof rawCode === 'number') {
    return rawCode !== 0;
  }
  if (typeof rawCode === 'string') {
    const payload = parseBridgePayload(rawCode);
    if (payload && 'code' in payload) {
      return isBridgeRejectionCode(payload.code);
    }
    const trimmed = rawCode.trim();
    if (!trimmed) {
      return false;
    }
    const parsedNum = Number(trimmed);
    return !Number.isNaN(parsedNum) && parsedNum !== 0;
  }
  if (typeof rawCode === 'object' && 'code' in (rawCode as Record<string, unknown>)) {
    return isBridgeRejectionCode((rawCode as Record<string, unknown>).code);
  }
  return false;
}

function ensureHostCallbackDispatcher(hostWin: NasWindowBridgeEnv): Map<string, (res: unknown) => void> {
  let pending = pendingCallbacksByWindow.get(hostWin);
  if (!pending) {
    pending = new Map<string, (res: unknown) => void>();
    pendingCallbacksByWindow.set(hostWin, pending);
  }
  const existing = hostWin.hs_appCallBackToWeb;
  if (typeof existing === 'function' && existing.__xmhubPending === pending) {
    return pending;
  }
  const previousHandler = typeof existing === 'function' ? existing : null;
  const activePending = pending;
  const dispatcher: NasAppCallbackDispatcher = (response: unknown, requestId: unknown) => {
    const key = String(requestId ?? '');
    const callback = activePending.get(key);
    if (callback) {
      activePending.delete(key);
      callback(response);
      return;
    }
    if (previousHandler) {
      previousHandler.call(hostWin, response, requestId);
    }
  };
  dispatcher.__xmhubPending = activePending;
  hostWin.hs_appCallBackToWeb = dispatcher;
  return activePending;
}

function nextHostRequestId(hostWin: NasWindowBridgeEnv): string {
  const current = typeof hostWin.hs_requestId === 'number' && Number.isFinite(hostWin.hs_requestId)
    ? hostWin.hs_requestId
    : 0;
  const next = current + 1;
  hostWin.hs_requestId = next;
  return String(next);
}

/** Invoke flutter_inappwebview handler, synthesizing _callHandler resolution if callHandler is absent. */
function invokeFlutterInAppWebView(
  bridge: NasFlutterInAppWebViewLike,
  handlerName: string,
  args: unknown[],
  signal: AbortSignal,
): Promise<unknown> {
  if (typeof bridge.callHandler === 'function') {
    try {
      return Promise.resolve(bridge.callHandler(handlerName, ...args));
    } catch (err) {
      return Promise.reject(err);
    }
  }
  if (typeof bridge._callHandler === 'function') {
    let callId: number | null = null;
    if (typeof globalThis.setTimeout === 'function') {
      const rawTimer = globalThis.setTimeout(() => {}, 0);
      if (typeof rawTimer === 'number' && Number.isFinite(rawTimer)) {
        callId = rawTimer;
      }
      if (typeof globalThis.clearTimeout === 'function') {
        globalThis.clearTimeout(rawTimer);
      }
    }
    while (callId === null || Object.prototype.hasOwnProperty.call(bridge, callId)) {
      fallbackFlutterCallSeq += 1;
      callId = fallbackFlutterCallSeq;
    }
    const activeCallId = callId;
    return new Promise<unknown>((resolve, reject) => {
      const cleanup = () => {
        if (bridge[activeCallId] === callback) delete bridge[activeCallId];
        signal.removeEventListener('abort', cancel);
      };
      const callback = (value: unknown) => { cleanup(); resolve(value); };
      const cancel = () => callback(undefined);
      bridge[activeCallId] = callback;
      signal.addEventListener('abort', cancel, { once: true });
      try {
        bridge._callHandler!(handlerName, activeCallId, JSON.stringify(args));
      } catch (err) {
        cleanup();
        reject(err);
      }
    });
  }
  return Promise.reject(new Error('flutter_inappwebview handler unavailable'));
}

type AndroidBridgeInvoker = (
  name: string,
  data: Record<string, unknown>,
  onResponse: (res: unknown) => void,
  onInvokeFailed: () => void,
) => () => void;

function createHostBridgeInvoker(
  hostWin: NasWindowBridgeEnv,
  send: (name: string, data: Record<string, unknown>, requestIdStr: string, signal: AbortSignal) => Promise<unknown>,
): AndroidBridgeInvoker {
  return (name, data, onResponse, onInvokeFailed) => {
    const pending = ensureHostCallbackDispatcher(hostWin);
    const requestIdStr = nextHostRequestId(hostWin);
    const control = new AbortController();
    let cleaned = false;
    const cleanup = () => {
      if (!cleaned) {
        cleaned = true;
        pending.delete(requestIdStr);
        control.abort();
      }
    };
    pending.set(requestIdStr, (res) => {
      cleanup();
      onResponse(res);
    });
    let sendPromise: Promise<unknown>;
    try {
      sendPromise = send(name, data, requestIdStr, control.signal);
    } catch (err) {
      sendPromise = Promise.reject(err);
    }
    sendPromise.then(
      (rawCode) => {
        if (isBridgeRejectionCode(rawCode)) {
          cleanup();
          onInvokeFailed();
        }
      },
      () => {
        cleanup();
        onInvokeFailed();
      },
    );
    return cleanup;
  };
}

function getAndroidBridgeTransport(win?: NasWindowBridgeEnv | null): AndroidBridgeInvoker | null {
  const rootWin =
    win !== undefined
      ? win
      : typeof window !== 'undefined'
        ? (window as unknown as NasWindowBridgeEnv)
        : null;
  const windows = collectSameOriginWindows(rootWin);

  for (const w of windows) {
    if (typeof w.hs_callHandler === 'function') {
      const handler = w.hs_callHandler.bind(w);
      return (name, data, onResponse) => {
        handler(name, data, onResponse);
        return () => {};
      };
    }
  }
  for (const w of windows) {
    const flutterBridge = w.flutter_inappwebview;
    if (
      flutterBridge &&
      (typeof flutterBridge.callHandler === 'function' || typeof flutterBridge._callHandler === 'function')
    ) {
      return createHostBridgeInvoker(w, (name, data, requestIdStr, signal) =>
        invokeFlutterInAppWebView(flutterBridge, 'hs_webCallAppHandler', [name, data, requestIdStr], signal),
      );
    }
  }
  for (const w of windows) {
    const androidBridge = w.android_webview;
    if (androidBridge && typeof androidBridge.callHandler === 'function') {
      const callHandler = androidBridge.callHandler.bind(androidBridge);
      return createHostBridgeInvoker(w, (name, data, requestIdStr) =>
        Promise.resolve(callHandler('hs_webCallAppHandler', name, JSON.stringify(data), requestIdStr)),
      );
    }
  }
  for (const w of windows) {
    const wvb = w.WebViewJavascriptBridge;
    if (wvb && typeof wvb.callHandler === 'function') {
      const callHandler = wvb.callHandler.bind(wvb);
      return (name, data, onResponse) => {
        callHandler(name, data, onResponse);
        return () => {};
      };
    }
  }
  return null;
}

export function detectNasDownloadPlatform(
  win?: NasWindowBridgeEnv | null,
  ctxBasePath?: string,
): NasDownloadPlatform {
  const rootWin =
    win !== undefined
      ? win
      : typeof window !== 'undefined'
        ? (window as unknown as NasWindowBridgeEnv)
        : null;
  if (getAndroidBridgeTransport(rootWin)) {
    return 'mobile_app_webview';
  }
  const micro = getMicroAppBridge(win);
  if (micro.isMicroAppEnv || (micro.bridge && typeof micro.bridge.dispatch === 'function')) {
    return 'desktop_micro_app';
  }
  const ua =
    rootWin?.navigator?.userAgent ??
    (win === undefined && typeof navigator !== 'undefined' ? navigator.userAgent : '');
  const channelWin = rootWin
    ? {
        location: rootWin.location ?? undefined,
        document:
          rootWin.document && typeof rootWin.document.querySelector === 'function'
            ? rootWin.document
            : undefined,
        __MICRO_APP_ENVIRONMENT__: rootWin.__MICRO_APP_ENVIRONMENT__,
        __MICRO_APP_PUBLIC_PATH__: rootWin.__MICRO_APP_PUBLIC_PATH__,
      }
    : win === undefined
      ? undefined
      : {};
  const hostChannel = detectFrontendHostChannel(channelWin, ctxBasePath);
  if (hostChannel === 'desktop_micro_app') {
    return 'desktop_micro_app';
  }
  if (
    /\bElectron\b/i.test(ua) &&
    (hostChannel === 'mobile_app_webview' ||
      Boolean(ctxBasePath?.startsWith('/plugin/')) ||
      (rootWin?.location?.protocol ?? '').toLowerCase() === 'file:')
  ) {
    return 'desktop_micro_app';
  }
  if (hostChannel === 'mobile_app_webview') {
    return 'mobile_app_webview';
  }
  if (/XiaomiSmartStorage|XiaoMiStation|Android.*(wv|WebView)/i.test(ua)) {
    return 'mobile_app_webview';
  }
  return 'lan_browser';
}

export function joinAliasRootAndFileServicePath(aliasRoot: string, fileServicePath: string): string {
  const cleanAlias = String(aliasRoot || '').trim().replace(/\\/g, '/');
  const cleanFile = String(fileServicePath || '').trim().replace(/\\/g, '/');
  if (!cleanAlias || !cleanFile || !cleanAlias.startsWith('/') || !cleanFile.startsWith('/')) {
    return '';
  }
  const segments = [...cleanAlias.split('/'), ...cleanFile.split('/')].filter(Boolean);
  // eslint-disable-next-line no-control-regex -- reject ASCII control characters in path segments
  if (segments.some((part) => part === '.' || part === '..' || /[\x00-\x1f\x7f]/.test(part))) {
    return '';
  }
  return `/${segments.join('/')}`;
}

export function extractWebdavAliasRoot(payload: unknown): string {
  if (!payload || typeof payload !== 'object') {
    return '';
  }
  const obj = payload as Record<string, unknown>;
  const candidates: Array<Record<string, unknown>> = [obj];
  if (obj.data && typeof obj.data === 'object') {
    candidates.push(obj.data as Record<string, unknown>);
  }
  if (obj.result && typeof obj.result === 'object') {
    candidates.push(obj.result as Record<string, unknown>);
  }
  for (const cand of candidates) {
    const webdav = cand.webDAV;
    if (webdav && typeof webdav === 'object') {
      const aliasRoot = (webdav as Record<string, unknown>).alias_root;
      if (typeof aliasRoot === 'string' && aliasRoot.trim().startsWith('/')) {
        return aliasRoot.trim();
      }
    }
  }
  return '';
}

function triggerAnchorDownload(
  href: string,
  filename: string,
  docOverride?: Document | null,
): boolean {
  if (!href) {
    return false;
  }
  const doc = docOverride ?? (typeof document !== 'undefined' ? document : null);
  if (!doc || typeof doc.createElement !== 'function') {
    return false;
  }
  const targetParent = doc.body ?? doc.documentElement;
  if (!targetParent || typeof targetParent.appendChild !== 'function') {
    return false;
  }
  const anchor = doc.createElement('a');
  anchor.href = href;
  anchor.download = filename || 'download';
  anchor.rel = 'noopener noreferrer';
  anchor.style.display = 'none';
  targetParent.appendChild(anchor);
  try {
    anchor.click();
  } finally {
    if (typeof anchor.remove === 'function') {
      anchor.remove();
    } else if (typeof targetParent.removeChild === 'function') {
      targetParent.removeChild(anchor);
    }
  }
  return true;
}

export function triggerBrowserStreamingDownload(
  browserDownloadUrl: string,
  filename: string,
  docOverride?: Document | null,
): boolean {
  return triggerAnchorDownload(browserDownloadUrl, filename || 'recording.mp4', docOverride);
}

export function triggerBrowserBlobDownload(
  blob: Blob,
  filename: string,
  docOverride?: Document | null,
): boolean {
  if (!blob || typeof URL === 'undefined' || typeof URL.createObjectURL !== 'function') {
    return false;
  }
  const blobUrl = URL.createObjectURL(blob);
  const triggered = triggerAnchorDownload(blobUrl, filename || 'download', docOverride);
  if (typeof globalThis.setTimeout === 'function') {
    globalThis.setTimeout(() => {
      if (typeof URL.revokeObjectURL === 'function') {
        URL.revokeObjectURL(blobUrl);
      }
    }, 1000);
  } else if (typeof URL.revokeObjectURL === 'function') {
    URL.revokeObjectURL(blobUrl);
  }
  return triggered;
}

async function resolveNativeFile(
  options: DispatchNasDownloadOptions,
): Promise<{ file: NasPreparedNativeFile | null; error: string | null }> {
  if (options.nativeFile) {
    return { file: options.nativeFile, error: null };
  }
  if (!options.prepareNativeFile) {
    return { file: null, error: '未提供客户端下载文件准备回调' };
  }
  try {
    const file = await options.prepareNativeFile();
    if (!file || !file.fileServicePath) {
      return { file: null, error: '服务端未返回可用的存储池文件路径' };
    }
    return { file, error: null };
  } catch (err) {
    return {
      file: null,
      error: err instanceof Error && err.message ? err.message : '准备客户端下载文件失败',
    };
  }
}

export async function dispatchNasDownload(
  options: DispatchNasDownloadOptions,
): Promise<NasDownloadDispatchResult> {
  const { filename, browserDownloadUrl, blob, capabilities, win, fetchImpl, clientUnavailableHint } = options;
  const ctx: NasDownloadContext = options.ctx ?? { basePath: '', assetBase: undefined };
  const rootWin =
    win !== undefined
      ? win
      : typeof window !== 'undefined'
        ? (window as unknown as NasWindowBridgeEnv)
        : null;
  const allowAndroidBridge = capabilities?.androidNormalDownload !== false;
  const allowWindowsBridge = capabilities?.windowsMicroApp !== false;
  const allowBrowserHttp = capabilities?.browserHttp !== false;
  const isServerConfirmedLan =
    capabilities?.browserHttp === true &&
    capabilities?.androidNormalDownload === false &&
    capabilities?.windowsMicroApp === false;
  const detectedPlatform = detectNasDownloadPlatform(win, ctx.basePath);
  const platform: NasDownloadPlatform =
    isServerConfirmedLan && detectedPlatform === 'mobile_app_webview' && !getAndroidBridgeTransport(rootWin)
      ? 'lan_browser'
      : detectedPlatform;
  const hintSuffix = clientUnavailableHint?.trim() ? ` ${clientUnavailableHint.trim()}` : '';

  if (platform === 'mobile_app_webview') {
    const transport = allowAndroidBridge ? getAndroidBridgeTransport(rootWin) : null;
    if (!transport || (!options.nativeFile && !options.prepareNativeFile)) {
      return {
        ok: false,
        state: 'failed',
        platform,
        dispatchedVia: 'none',
        message: `当前手机客户端页面未检测到原生下载桥接，已阻止跳转外部浏览器；请重新打开插件或改用局域网浏览器下载。${hintSuffix}`.trim(),
        error: '未检测到小米手机客户端下载桥接（flutter_inappwebview / hs_callHandler）',
        fallbackBrowserUrl: null,
      };
    }
    const preparedRes = await resolveNativeFile(options);
    if (!preparedRes.file || !preparedRes.file.fileServicePath) {
      const msg = preparedRes.error || '准备手机客户端下载文件失败';
      return {
        ok: false,
        state: 'failed',
        platform,
        dispatchedVia: 'none',
        message: `${msg}${hintSuffix}`.trim(),
        error: msg,
        fallbackBrowserUrl: null,
      };
    }
    const prepared = preparedRes.file;
    try {
      const callbackState = await new Promise<'called' | 'acknowledged' | 'failed'>((resolve) => {
        let settled = false;
        let cleanupTransport: (() => void) | null = null;
        let timer: ReturnType<typeof globalThis.setTimeout> | null = null;
        const finish = (state: 'called' | 'acknowledged' | 'failed') => {
          if (!settled) {
            settled = true;
            if (timer !== null && typeof globalThis.clearTimeout === 'function') {
              globalThis.clearTimeout(timer);
            }
            cleanupTransport?.();
            resolve(state);
          }
        };
        timer =
          typeof globalThis.setTimeout === 'function'
            ? globalThis.setTimeout(() => finish('called'), 1200)
            : null;
        try {
          cleanupTransport = transport(
            'normal_download',
            { pathList: [prepared.fileServicePath] },
            (res) => {
              const parsed = parseBridgePayload(res);
              if (parsed && 'code' in parsed && isBridgeRejectionCode(parsed.code)) {
                finish('failed');
                return;
              }
              finish('acknowledged');
            },
            () => finish('failed'),
          );
        } catch {
          finish('failed');
        }
      });
      if (callbackState !== 'failed') {
        return {
          ok: true,
          state: callbackState,
          platform,
          dispatchedVia: 'android_normal_download',
          message: callbackState === 'acknowledged'
            ? '客户端已响应下载请求，请在任务列表确认进度，并在 Download/SmartStorage 查看完成的文件。'
            : '已调用客户端下载器，尚未收到确认。请先查看客户端下载任务，避免重复提交；页面提示不代表文件已保存。',
          error: null,
          fallbackBrowserUrl: null,
        };
      }
    } catch {
      // Fall through to structured Android bridge error
    }
    return {
      ok: false,
      state: 'failed',
      platform,
      dispatchedVia: 'none',
      message: `手机客户端下载桥接调用失败，请确认小米智能存储文件访问权限后重试，或改用局域网浏览器下载。${hintSuffix}`.trim(),
      error: '未能提交到客户端 normal_download 下载任务',
      fallbackBrowserUrl: null,
    };
  }

  if (platform === 'desktop_micro_app') {
    const micro = getMicroAppBridge(win);
    const activeFetch =
      fetchImpl ?? (typeof globalThis.fetch === 'function' ? globalThis.fetch.bind(globalThis) : null);
    if (
      !allowWindowsBridge ||
      !micro.bridge ||
      typeof micro.bridge.dispatch !== 'function' ||
      !activeFetch ||
      (!options.nativeFile && !options.prepareNativeFile)
    ) {
      return {
        ok: false,
        state: 'failed',
        platform,
        dispatchedVia: 'none',
        message: `当前桌面客户端页面未检测到原生下载桥接，已隐藏并阻止直链下载；请重新打开插件重试，或改用独立局域网浏览器登录面板下载。${hintSuffix}`.trim(),
        error: '未检测到小米桌面客户端下载桥接（microApp.dispatch）',
        fallbackBrowserUrl: null,
      };
    }
    try {
      const assetBase = resolveMicroAppAssetBase(ctx, micro.candidates, win === undefined);
      const poolInfoUrl = buildEndpointUrl('', '/cgi-bin/luci/filemgr/get_pool_info', assetBase);
      const resp = await activeFetch(poolInfoUrl, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
        cache: 'no-store',
      });
      if (!resp.ok) {
        return {
          ok: false,
          state: 'failed',
          platform,
          dispatchedVia: 'none',
          message: `未从桌面客户端获取到存储目录前缀（webDAV.alias_root），无法唤醒客户端传输队列；请确认客户端连接后重试，或改用独立局域网浏览器登录面板下载。${hintSuffix}`.trim(),
          error: '缺少 webDAV.alias_root',
          fallbackBrowserUrl: null,
        };
      }
      const poolJson = (await resp.json().catch(() => null)) as unknown;
      const aliasRoot = extractWebdavAliasRoot(poolJson);
      if (!aliasRoot) {
        return {
          ok: false,
          state: 'failed',
          platform,
          dispatchedVia: 'none',
          message: `未从桌面客户端获取到存储目录前缀（webDAV.alias_root），无法唤醒客户端传输队列；请确认客户端连接后重试，或改用独立局域网浏览器登录面板下载。${hintSuffix}`.trim(),
          error: '缺少 webDAV.alias_root',
          fallbackBrowserUrl: null,
        };
      }

      const preparedRes = await resolveNativeFile(options);
      if (!preparedRes.file || !preparedRes.file.fileServicePath) {
        const msg = preparedRes.error || '准备桌面客户端下载文件失败';
        return {
          ok: false,
          state: 'failed',
          platform,
          dispatchedVia: 'none',
          message: `${msg}${hintSuffix}`.trim(),
          error: msg,
          fallbackBrowserUrl: null,
        };
      }
      const prepared = preparedRes.file;
      const sPath = joinAliasRootAndFileServicePath(aliasRoot, prepared.fileServicePath);
      if (sPath) {
        micro.bridge.dispatch({
          params: {
            cmd: 'download',
            spath: [
              {
                name: prepared.filename || filename,
                mtime: prepared.mtime,
                size: prepared.size,
                sPath,
              },
            ],
          },
        });
        return {
          ok: true,
          state: 'called',
          platform,
          dispatchedVia: 'windows_micro_app',
          message: '已调用桌面客户端下载器，请在弹出的目录选择器中确认保存位置。',
          error: null,
          fallbackBrowserUrl: null,
        };
      }
      return {
        ok: false,
        state: 'failed',
        platform,
        dispatchedVia: 'none',
        message: `桌面客户端文件传输路径无效，已阻止直链下载。${hintSuffix}`.trim(),
        error: '无效的 fileServicePath',
        fallbackBrowserUrl: null,
      };
    } catch (err) {
      return {
        ok: false,
        state: 'failed',
        platform,
        dispatchedVia: 'none',
        message: `桌面客户端下载信息获取失败，已阻止直链下载；请确认客户端连接正常后重试，或改用独立局域网浏览器登录面板下载。${hintSuffix}`.trim(),
        error: err instanceof Error ? err.message : 'get_pool_info 请求失败',
        fallbackBrowserUrl: null,
      };
    }
  }

  if (!allowBrowserHttp) {
    return {
      ok: false,
      state: 'failed',
      platform,
      dispatchedVia: 'none',
      message: `当前处于客户端通道，不支持浏览器直链下载；请通过客户端原生下载器重试，或使用独立局域网浏览器登录面板下载。${hintSuffix}`.trim(),
      error: '当前通道已禁用浏览器直链下载',
      fallbackBrowserUrl: null,
    };
  }

  if (browserDownloadUrl && triggerBrowserStreamingDownload(browserDownloadUrl, filename, rootWin?.document)) {
    return {
      ok: true,
      state: 'called',
      platform,
      dispatchedVia: 'browser_http',
      message: `已请求浏览器下载 ${filename}，请在浏览器下载列表确认完成。`,
      error: null,
      fallbackBrowserUrl: browserDownloadUrl,
    };
  }

  let browserFile = { blob, filename };
  if (options.prepareBrowserFile) {
    try {
      const prepared = await options.prepareBrowserFile();
      browserFile = { blob: prepared.blob, filename: prepared.filename || filename };
    } catch (err) {
      const message = err instanceof Error && err.message ? err.message : '准备浏览器下载文件失败';
      return { ok: false, state: 'failed', platform, dispatchedVia: 'none', message, error: message, fallbackBrowserUrl: null };
    }
  }
  if (browserFile.blob && triggerBrowserBlobDownload(browserFile.blob, browserFile.filename, rootWin?.document)) {
    return {
      ok: true,
      state: 'called',
      platform,
      dispatchedVia: 'browser_blob',
      message: `已请求浏览器保存 ${browserFile.filename}，请在浏览器下载列表确认完成。`,
      error: null,
      fallbackBrowserUrl: null,
    };
  }

  return {
    ok: false,
    state: 'failed',
    platform,
    dispatchedVia: 'none',
    message: '无法触发文件下载，请检查网络连接或重试',
    error: '缺少可用的流式下载通道',
    fallbackBrowserUrl: allowBrowserHttp ? browserDownloadUrl || null : null,
  };
}
