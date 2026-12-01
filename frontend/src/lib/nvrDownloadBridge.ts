import { resolveNvrMediaUrl, type NvrCapabilities, type NvrPrepareDownloadResponse } from './nvrState';
import { readMicroAppPublicPath, type WorkbenchRuntimeContext } from './workbenchClient';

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

export interface NvrWindowBridgeEnv {
  microApp?: NvrMicroAppBridgeLike | null;
  __MICRO_APP_ENVIRONMENT__?: unknown;
  __MICRO_APP_NAME__?: unknown;
  __MICRO_APP_PUBLIC_PATH__?: unknown;
  hs_callHandler?: (name: string, data: Record<string, unknown>, callback?: (res: unknown) => void) => void;
  WebViewJavascriptBridge?: {
    callHandler?: (name: string, data: Record<string, unknown>, callback?: (res: unknown) => void) => void;
  } | null;
  navigator?: { userAgent?: string } | null;
  location?: { origin?: string; href?: string } | null;
  document?: Document | null;
  parent?: NvrWindowBridgeEnv | null;
}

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

function getMicroAppBridge(win?: NvrWindowBridgeEnv | null): {
  bridge: NvrMicroAppBridgeLike | null;
  appName: string;
  isMicroAppEnv: boolean;
} {
  const candidates: NvrWindowBridgeEnv[] = [];
  const rootWin = win ?? (typeof window !== 'undefined' ? (window as unknown as NvrWindowBridgeEnv) : null);
  if (rootWin) {
    candidates.push(rootWin);
    const parentWin = safeReadParent(rootWin);
    if (parentWin) {
      candidates.push(parentWin);
    }
  }
  for (const w of candidates) {
    const rawMicro = w.microApp;
    const rawName =
      typeof w.__MICRO_APP_NAME__ === 'string' && w.__MICRO_APP_NAME__.trim()
        ? w.__MICRO_APP_NAME__.trim()
        : typeof rawMicro?.name === 'string' && rawMicro.name.trim()
          ? rawMicro.name.trim()
          : '';
    const hasEnv = Boolean(w.__MICRO_APP_ENVIRONMENT__) || Boolean(w.__MICRO_APP_PUBLIC_PATH__);
    if (rawMicro && typeof rawMicro.dispatch === 'function') {
      return { bridge: rawMicro, appName: rawName || 'pluginhub', isMicroAppEnv: true };
    }
    if (hasEnv) {
      return { bridge: rawMicro ?? null, appName: rawName || 'pluginhub', isMicroAppEnv: true };
    }
  }
  const publicPath = readMicroAppPublicPath();
  if (publicPath) {
    return { bridge: null, appName: 'pluginhub', isMicroAppEnv: true };
  }
  return { bridge: null, appName: 'pluginhub', isMicroAppEnv: false };
}

function getAndroidCallHandler(
  win?: NvrWindowBridgeEnv | null,
): ((name: string, data: Record<string, unknown>, cb?: (res: unknown) => void) => void) | null {
  const candidates: NvrWindowBridgeEnv[] = [];
  const rootWin = win ?? (typeof window !== 'undefined' ? (window as unknown as NvrWindowBridgeEnv) : null);
  if (rootWin) {
    candidates.push(rootWin);
    const parentWin = safeReadParent(rootWin);
    if (parentWin) {
      candidates.push(parentWin);
    }
  }
  for (const w of candidates) {
    if (typeof w.hs_callHandler === 'function') {
      return w.hs_callHandler.bind(w);
    }
    const wvb = w.WebViewJavascriptBridge;
    if (wvb && typeof wvb.callHandler === 'function') {
      return wvb.callHandler.bind(wvb);
    }
  }
  return null;
}

export function detectNvrClientPlatform(win?: NvrWindowBridgeEnv | null): NvrClientPlatform {
  const rootWin = win ?? (typeof window !== 'undefined' ? (window as unknown as NvrWindowBridgeEnv) : null);
  if (getAndroidCallHandler(rootWin)) {
    return 'mobile_app_webview';
  }
  const micro = getMicroAppBridge(rootWin);
  if (micro.isMicroAppEnv || (micro.bridge && typeof micro.bridge.dispatch === 'function')) {
    return 'desktop_micro_app';
  }
  const ua = rootWin?.navigator?.userAgent ?? (typeof navigator !== 'undefined' ? navigator.userAgent : '');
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
  const rootWin = win ?? (typeof window !== 'undefined' ? (window as unknown as NvrWindowBridgeEnv) : null);
  const platform = detectNvrClientPlatform(rootWin);
  const browserDownloadUrl = resolveNvrMediaUrl(
    ctx,
    prepared.browserDownloadUrl,
    capabilities?.mediaBasePath,
  );

  const allowAndroidBridge = capabilities?.downloadBridge?.androidNormalDownload !== false;
  const allowWindowsBridge = capabilities?.downloadBridge?.windowsMicroApp !== false;

  if (platform === 'mobile_app_webview' && allowAndroidBridge) {
    const callHandler = getAndroidCallHandler(rootWin);
    if (callHandler && prepared.fileServicePath) {
      try {
        const callbackState = await new Promise<'called' | 'acknowledged' | 'failed'>((resolve) => {
          let settled = false;
          const finish = (state: 'called' | 'acknowledged' | 'failed') => {
            if (!settled) {
              settled = true;
              resolve(state);
            }
          };
          const timer =
            typeof globalThis.setTimeout === 'function'
              ? globalThis.setTimeout(() => finish('called'), 1200)
              : null;
          try {
            callHandler(
              'normal_download',
              { pathList: [prepared.fileServicePath] },
              (res) => {
                if (timer !== null && typeof globalThis.clearTimeout === 'function') {
                  globalThis.clearTimeout(timer);
                }
                if (
                  res &&
                  typeof res === 'object' &&
                  'code' in (res as Record<string, unknown>) &&
                  Number((res as Record<string, unknown>).code) !== 0
                ) {
                  finish('failed');
                  return;
                }
                finish('acknowledged');
              },
            );
          } catch {
            if (timer !== null && typeof globalThis.clearTimeout === 'function') {
              globalThis.clearTimeout(timer);
            }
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
            fallbackBrowserUrl: browserDownloadUrl || null,
          };
        }
      } catch {
        // Fall through to error / fallback
      }
      return {
        ok: false,
        state: 'failed',
        platform,
        dispatchedVia: 'none',
        message: '手机客户端下载桥接调用失败，可改用浏览器流式下载或检查文件访问权限',
        error: '未能提交到客户端 normal_download 下载任务',
        fallbackBrowserUrl: browserDownloadUrl || null,
      };
    }
  }

  if (platform === 'desktop_micro_app' && allowWindowsBridge) {
    const micro = getMicroAppBridge(rootWin);
    const activeFetch =
      fetchImpl ?? (typeof globalThis.fetch === 'function' ? globalThis.fetch.bind(globalThis) : null);
    if (micro.bridge && typeof micro.bridge.dispatch === 'function' && activeFetch && prepared.fileServicePath) {
      try {
        const poolInfoUrl = ctx.assetBase
          ? new URL('/cgi-bin/luci/nas/get_pool_info', ctx.assetBase).href
          : '/cgi-bin/luci/nas/get_pool_info';
        const resp = await activeFetch(poolInfoUrl, {
          method: 'GET',
          credentials: 'same-origin',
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
              type: 'plugin',
              name: micro.appName,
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
              message: '已调用桌面客户端下载器，请在弹出的目录选择器中确认保存位置',
              error: null,
              fallbackBrowserUrl: browserDownloadUrl || null,
            };
          }
        }
      } catch (err) {
        return {
          ok: false,
          state: 'failed',
          platform,
          dispatchedVia: 'none',
          message: '桌面客户端下载信息获取失败，可改用流式下载链接',
          error: err instanceof Error ? err.message : 'get_pool_info 请求失败',
          fallbackBrowserUrl: browserDownloadUrl || null,
        };
      }
      return {
        ok: false,
        state: 'failed',
        platform,
        dispatchedVia: 'none',
        message: '未从客户端存储接口获取到 webDAV.alias_root，无法唤醒桌面传输队列',
        error: '缺少 webDAV.alias_root',
        fallbackBrowserUrl: browserDownloadUrl || null,
      };
    }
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
    fallbackBrowserUrl: browserDownloadUrl || null,
  };
}
