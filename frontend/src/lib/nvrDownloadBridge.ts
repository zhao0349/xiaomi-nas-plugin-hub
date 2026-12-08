import { detectFrontendHostChannel } from './navigation';
import { resolveNvrMediaUrl, type NvrCapabilities, type NvrPrepareDownloadResponse } from './nvrState';
import { buildEndpointUrl, readMicroAppPublicPath, type WorkbenchRuntimeContext } from './workbenchClient';

export type NvrClientPlatform = 'mobile_app_webview' | 'desktop_micro_app' | 'lan_browser';

export interface NvrDownloadDispatchResult {
  ok: boolean;
  state: 'called' | 'acknowledged' | 'failed';
  platform: NvrClientPlatform;
  dispatchedVia: 'android_normal_download' | 'windows_micro_app' | 'browser_http' | 'none';
  message: string;
  error: string | null;
  fallbackBrowserUrl: string | null;
}

export interface NvrMicroAppBridgeLike {
  name?: string;
  dispatch?: (payload: Record<string, unknown>, callback?: (res: unknown) => void) => unknown;
}

export interface NvrFlutterInAppWebViewLike {
  callHandler?: (name: string, ...args: unknown[]) => unknown;
  _callHandler?: (name: string, callHandlerId: number, argsJson: string) => void;
  [callId: number]: ((res: unknown) => void) | undefined;
}

export interface NvrAndroidWebViewLike {
  callHandler?: (name: string, ...args: unknown[]) => unknown;
}

export type NvrAppCallbackDispatcher = ((response: unknown, requestId: unknown) => void) & {
  __xmhubPending?: Map<string, (res: unknown) => void>;
};

export interface NvrWindowBridgeEnv {
  microApp?: NvrMicroAppBridgeLike | null;
  proxyWindow?: NvrWindowBridgeEnv | null;
  rawWindow?: NvrWindowBridgeEnv | null;
  __MICRO_APP_ENVIRONMENT__?: unknown;
  __MICRO_APP_NAME__?: unknown;
  __MICRO_APP_PUBLIC_PATH__?: unknown;
  hs_callHandler?: (name: string, data: Record<string, unknown>, callback?: (res: unknown) => void) => void;
  hs_requestId?: number;
  hs_appCallBackToWeb?: NvrAppCallbackDispatcher | null;
  flutter_inappwebview?: NvrFlutterInAppWebViewLike | null;
  android_webview?: NvrAndroidWebViewLike | null;
  WebViewJavascriptBridge?: {
    callHandler?: (name: string, data: Record<string, unknown>, callback?: (res: unknown) => void) => void;
  } | null;
  navigator?: { userAgent?: string } | null;
  location?: { origin?: string; href?: string; pathname?: string; protocol?: string } | null;
  document?: Document | null;
  parent?: NvrWindowBridgeEnv | null;
}

const pendingCallbacksByWindow = new WeakMap<NvrWindowBridgeEnv, Map<string, (res: unknown) => void>>();
let fallbackFlutterCallSeq = 0;

function safeReadParent(win: NvrWindowBridgeEnv | null | undefined): NvrWindowBridgeEnv | null {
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

function collectSameOriginWindows(rootWin: NvrWindowBridgeEnv | null | undefined): NvrWindowBridgeEnv[] {
  const windows: NvrWindowBridgeEnv[] = [];
  const seen = new Set<NvrWindowBridgeEnv>();
  let curr: NvrWindowBridgeEnv | null | undefined = rootWin;
  for (let depth = 0; depth < 4 && curr && !seen.has(curr); depth += 1) {
    windows.push(curr);
    seen.add(curr);
    curr = safeReadParent(curr);
  }
  return windows;
}

function collectMicroAppCandidates(win?: NvrWindowBridgeEnv | null): NvrWindowBridgeEnv[] {
  const candidates: NvrWindowBridgeEnv[] = [];
  const seen = new Set<NvrWindowBridgeEnv>();
  const addCandidate = (candidate: NvrWindowBridgeEnv | null | undefined) => {
    if (candidate && !seen.has(candidate)) {
      seen.add(candidate);
      candidates.push(candidate);
    }
  };
  const rootWin =
    win !== undefined
      ? win
      : typeof window !== 'undefined'
        ? (window as unknown as NvrWindowBridgeEnv)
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
    addCandidate(globalThis as unknown as NvrWindowBridgeEnv);
  }
  return candidates;
}

function getMicroAppBridge(win?: NvrWindowBridgeEnv | null): {
  bridge: NvrMicroAppBridgeLike | null;
  isMicroAppEnv: boolean;
  candidates: NvrWindowBridgeEnv[];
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
  ctx: Pick<WorkbenchRuntimeContext, 'assetBase'>,
  candidates: ReadonlyArray<NvrWindowBridgeEnv>,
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

function ensureHostCallbackDispatcher(hostWin: NvrWindowBridgeEnv): Map<string, (res: unknown) => void> {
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
  const dispatcher: NvrAppCallbackDispatcher = (response: unknown, requestId: unknown) => {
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

function nextHostRequestId(hostWin: NvrWindowBridgeEnv): string {
  const current = typeof hostWin.hs_requestId === 'number' && Number.isFinite(hostWin.hs_requestId)
    ? hostWin.hs_requestId
    : 0;
  const next = current + 1;
  hostWin.hs_requestId = next;
  return String(next);
}

/** Invoke flutter_inappwebview handler, synthesizing _callHandler resolution if callHandler is absent. */
function invokeFlutterInAppWebView(
  bridge: NvrFlutterInAppWebViewLike,
  handlerName: string,
  args: unknown[],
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
    const hadOwnSlot = Object.prototype.hasOwnProperty.call(bridge, activeCallId);
    const prevSlot = bridge[activeCallId];
    return new Promise<unknown>((resolve, reject) => {
      bridge[activeCallId] = (res: unknown) => {
        if (hadOwnSlot) {
          bridge[activeCallId] = prevSlot;
        } else {
          delete bridge[activeCallId];
        }
        resolve(res);
      };
      try {
        bridge._callHandler!(handlerName, activeCallId, JSON.stringify(args));
      } catch (err) {
        if (hadOwnSlot) {
          bridge[activeCallId] = prevSlot;
        } else {
          delete bridge[activeCallId];
        }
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
  hostWin: NvrWindowBridgeEnv,
  send: (name: string, data: Record<string, unknown>, requestIdStr: string) => Promise<unknown>,
): AndroidBridgeInvoker {
  return (name, data, onResponse, onInvokeFailed) => {
    const pending = ensureHostCallbackDispatcher(hostWin);
    const requestIdStr = nextHostRequestId(hostWin);
    let cleaned = false;
    const cleanup = () => {
      if (!cleaned) {
        cleaned = true;
        pending.delete(requestIdStr);
      }
    };
    pending.set(requestIdStr, (res) => {
      cleanup();
      onResponse(res);
    });
    let sendPromise: Promise<unknown>;
    try {
      sendPromise = send(name, data, requestIdStr);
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

function getAndroidBridgeTransport(win?: NvrWindowBridgeEnv | null): AndroidBridgeInvoker | null {
  const rootWin =
    win !== undefined
      ? win
      : typeof window !== 'undefined'
        ? (window as unknown as NvrWindowBridgeEnv)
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
      return createHostBridgeInvoker(w, (name, data, requestIdStr) =>
        invokeFlutterInAppWebView(flutterBridge, 'hs_webCallAppHandler', [name, data, requestIdStr]),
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

export function detectNvrClientPlatform(
  win?: NvrWindowBridgeEnv | null,
  ctxBasePath?: string,
): NvrClientPlatform {
  const rootWin =
    win !== undefined
      ? win
      : typeof window !== 'undefined'
        ? (window as unknown as NvrWindowBridgeEnv)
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

export function triggerBrowserStreamingDownload(
  browserDownloadUrl: string,
  filename: string,
  docOverride?: Document | null,
): boolean {
  if (!browserDownloadUrl) {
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
  anchor.href = browserDownloadUrl;
  anchor.download = filename || 'recording.mp4';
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

export async function dispatchNvrPreparedDownload(options: {
  prepared: NvrPrepareDownloadResponse;
  ctx: Pick<WorkbenchRuntimeContext, 'basePath' | 'assetBase'>;
  capabilities?: Partial<NvrCapabilities> | null;
  win?: NvrWindowBridgeEnv | null;
  fetchImpl?: typeof fetch;
}): Promise<NvrDownloadDispatchResult> {
  const { prepared, ctx, capabilities, win, fetchImpl } = options;
  const rootWin =
    win !== undefined
      ? win
      : typeof window !== 'undefined'
        ? (window as unknown as NvrWindowBridgeEnv)
        : null;
  const allowAndroidBridge = capabilities?.downloadBridge?.androidNormalDownload !== false;
  const allowWindowsBridge = capabilities?.downloadBridge?.windowsMicroApp !== false;
  const allowBrowserHttp = capabilities?.downloadBridge?.browserHttp !== false;
  const isServerConfirmedLan =
    capabilities?.downloadBridge?.browserHttp === true &&
    capabilities?.downloadBridge?.androidNormalDownload === false &&
    capabilities?.downloadBridge?.windowsMicroApp === false;
  const detectedPlatform = detectNvrClientPlatform(win, ctx.basePath);
  const platform: NvrClientPlatform =
    isServerConfirmedLan && detectedPlatform === 'mobile_app_webview' && !getAndroidBridgeTransport(rootWin)
      ? 'lan_browser'
      : detectedPlatform;
  const browserDownloadUrl = resolveNvrMediaUrl(
    ctx,
    prepared.browserDownloadUrl,
    capabilities?.mediaBasePath,
  );

  if (platform === 'mobile_app_webview') {
    const transport = allowAndroidBridge ? getAndroidBridgeTransport(rootWin) : null;
    if (!transport || !prepared.fileServicePath) {
      return {
        ok: false,
        state: 'failed',
        platform,
        dispatchedVia: 'none',
        message: '当前手机客户端页面未检测到原生下载桥接，已阻止跳转外部浏览器；请重新打开插件或改用局域网浏览器下载。',
        error: '未检测到小米手机客户端下载桥接（flutter_inappwebview / hs_callHandler）',
        fallbackBrowserUrl: null,
      };
    }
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
      message: '手机客户端下载桥接调用失败，请确认小米智能存储文件访问权限后重试，或改用局域网浏览器下载。',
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
      !prepared.fileServicePath
    ) {
      return {
        ok: false,
        state: 'failed',
        platform,
        dispatchedVia: 'none',
        message: '当前桌面客户端页面未检测到原生下载桥接，已隐藏并阻止直链下载；请重新打开插件重试，或改用独立局域网浏览器登录面板下载。',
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
      if (resp.ok) {
        const poolJson = (await resp.json().catch(() => null)) as unknown;
        const aliasRoot = extractWebdavAliasRoot(poolJson);
        const sPath = aliasRoot
          ? joinAliasRootAndFileServicePath(aliasRoot, prepared.fileServicePath)
          : '';
        if (sPath) {
          micro.bridge.dispatch({
            params: {
              cmd: 'download',
              spath: [
                {
                  name: prepared.filename,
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
      }
      return {
        ok: false,
        state: 'failed',
        platform,
        dispatchedVia: 'none',
        message: '未从桌面客户端获取到存储目录前缀（webDAV.alias_root），无法唤醒客户端传输队列；请确认客户端连接后重试，或改用独立局域网浏览器登录面板下载。',
        error: '缺少 webDAV.alias_root',
        fallbackBrowserUrl: null,
      };
    } catch (err) {
      return {
        ok: false,
        state: 'failed',
        platform,
        dispatchedVia: 'none',
        message: '桌面客户端下载信息获取失败，已阻止直链下载；请确认客户端连接正常后重试，或改用独立局域网浏览器登录面板下载。',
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
      message: '当前处于客户端通道，不支持浏览器直链下载；请通过客户端原生下载器重试，或使用独立局域网浏览器登录面板下载。',
      error: '当前通道已禁用浏览器直链下载',
      fallbackBrowserUrl: null,
    };
  }

  if (browserDownloadUrl && triggerBrowserStreamingDownload(browserDownloadUrl, prepared.filename, rootWin?.document)) {
    return {
      ok: true,
      state: 'called',
      platform,
      dispatchedVia: 'browser_http',
      message: `已请求浏览器下载 ${prepared.filename}，请在浏览器下载列表确认完成。`,
      error: null,
      fallbackBrowserUrl: browserDownloadUrl,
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
