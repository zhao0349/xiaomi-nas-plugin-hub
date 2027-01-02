import { STANDALONE_WORKBENCH_PLUGIN_IDS } from '../../../frontend/src/lib/pluginWorkbenches';
import { triggerBrowserBlobDownload } from '../../../frontend/src/lib/nasDownload';
import {
  PLUGIN_SESSION_HEADER_MAP,
  setInlineWorkbenchRuntimeContext,
} from '../../../frontend/src/lib/workbenchClient';
import type { CatalogPackage } from '../../../frontend/src/lib/pluginCardState';
import type { WebAppCardItem, WebAppOpenMode } from '../../../frontend/src/lib/webApps';
import type { DemoBackendRouter } from '../mocks/router';

export interface DemoAssetIconMap {
  hubIconDataUrl: string;
  pluginIconDataUrls: Record<string, string>;
  resolveWebAppIcon?: (key: string) => string | null;
}

export interface DemoWebAppPreview {
  id: number;
  channel: 'proxy' | 'lan_direct';
  card: WebAppCardItem | null;
  title: string;
  key: string | null;
  targetUrl: string;
  openMode: WebAppOpenMode | null;
  requestedUrl: string;
  simulatedRealUrl: string;
}

export interface DemoAnchorInterception {
  intercepted: boolean;
  message?: string;
}

export interface InstallDemoRuntimeOptions {
  router: DemoBackendRouter;
  icons: DemoAssetIconMap;
  onNavigatePlugin: (pluginId: string) => void;
  onDemoNotice?: (message: string) => void;
  onOpenDemoWebApp?: (preview: DemoWebAppPreview) => void;
}

function isSyntheticOrPrivateHost(hostname: string): boolean {
  const clean = String(hostname || '').trim().toLowerCase().replace(/^\[|\]$/g, '');
  if (!clean) return false;
  if (
    clean === 'localhost' ||
    clean === '::1' ||
    clean === 'demo.local' ||
    clean === 'nas.local' ||
    clean === 'example.com' ||
    clean === 'example.org' ||
    clean === 'example.invalid' ||
    clean.endsWith('.example.com') ||
    clean.endsWith('.example.org') ||
    clean.endsWith('.example.net') ||
    clean.endsWith('.home.arpa') ||
    clean.endsWith('.example.duckdns.org')
  ) {
    return true;
  }
  return /^(127\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)/.test(clean);
}

export function classifyDemoAnchorInterception(rawHref: string): DemoAnchorInterception {
  const trimmed = String(rawHref ?? '').trim();
  if (
    !trimmed ||
    trimmed.startsWith('#') ||
    trimmed.startsWith('data:') ||
    trimmed.startsWith('blob:')
  ) {
    return { intercepted: false };
  }
  if (/^\.?\/?xiaomi-nas-plugin-hub-demo-offline\.zip(?:[?#].*)?$/i.test(trimmed)) {
    return { intercepted: false };
  }
  if (/^xmhub-pcbackup:\/\//i.test(trimmed)) {
    return {
      intercepted: true,
      message: '演示模式：已模拟拉起自定义协议 xmhub-pcbackup://open，实机环境将在已安装伴侣的 Windows 电脑上直接打开客户端。',
    };
  }
  if (/^https:\/\/account\.xiaomi\.com\/pass\/serviceLogin\?demo=/i.test(trimmed)) {
    return {
      intercepted: true,
      message: '演示模式：已模拟打开小米账号 OAuth 授权页，演示环境无需真实跳转登录。',
    };
  }
  if (/\/demo\/nvr\/media\//i.test(trimmed) || /(?:^|\/)recordings\/[^/?#]+\/file\b/i.test(trimmed)) {
    return {
      intercepted: true,
      message: '演示模式：已在浏览器中模拟触发录像下载，不会下载真实媒体文件。',
    };
  }
  if (/(?:^|\/)api\/diagnostics\/download(?:\?|$)/i.test(trimmed)) {
    return {
      intercepted: true,
      message: '演示模式：已生成完整模拟诊断文件并触发浏览器下载。',
    };
  }
  if (/(?:^|\/)assets\/mibee-source-and-licenses\.zip(?:[?#]|$)/i.test(trimmed)) {
    return {
      intercepted: true,
      message: '演示模式：未打包实机 GPL 源码与许可证归档（mibee-source-and-licenses.zip），完整补丁与脚本可在项目 GitHub 仓库查看。',
    };
  }
  if (/^https?:\/\//i.test(trimmed)) {
    try {
      const parsed = new URL(trimmed);
      if (isSyntheticOrPrivateHost(parsed.hostname)) {
        return {
          intercepted: true,
          message: '演示模式：该演示地址仅用于界面展示，当前沙箱中无对应真实服务。',
        };
      }
    } catch {
      return { intercepted: false };
    }
  }
  return { intercepted: false };
}

export function classifyDemoWindowOpen(
  rawUrl: string,
  ctx: { currentHref: string; webApps: readonly WebAppCardItem[] },
): Omit<DemoWebAppPreview, 'id'> | null {
  const trimmed = String(rawUrl ?? '').trim();
  if (!trimmed) {
    return null;
  }
  const proxyMatch = trimmed.match(/(?:^|\/)web-apps\/(xmhubweb[0-9]+)\/app(?:\/|$|[?#])/i);
  if (proxyMatch) {
    const key = proxyMatch[1].toLowerCase();
    const card = ctx.webApps.find((a) => a.key.toLowerCase() === key) ?? null;
    const entryPath = card?.target.entryPath || '/';
    return {
      channel: 'proxy',
      card,
      title: card?.name ?? key,
      key: card?.key ?? key,
      targetUrl: card
        ? `${card.target.scheme}://127.0.0.1:${card.target.port}${entryPath}`
        : trimmed,
      openMode: card?.openMode ?? 'proxy_direct',
      requestedUrl: trimmed,
      simulatedRealUrl: `https://192.168.31.10/plugin/10001/pluginhub/web-apps/${card?.key ?? key}/app${entryPath}`,
    };
  }
  try {
    const parsed = new URL(trimmed, ctx.currentHref || 'https://demo.local/');
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
      return null;
    }
    const parsedPort = parsed.port || (parsed.protocol === 'https:' ? '443' : '80');
    let curHost = '';
    let curPort = '';
    try {
      const curParsed = new URL(ctx.currentHref);
      curHost = curParsed.hostname;
      curPort = curParsed.port;
    } catch {
      curHost = '';
      curPort = '';
    }
    const sameHostDifferentPort = Boolean(curHost && parsed.hostname === curHost && parsed.port !== curPort);
    if (!sameHostDifferentPort && !isSyntheticOrPrivateHost(parsed.hostname)) {
      return null;
    }
    const portMatches = ctx.webApps.filter((a) => String(a.target.port) === parsedPort);
    if (portMatches.length === 0) {
      return null;
    }
    const matchedCard =
      portMatches.find(
        (a) =>
          `${a.target.scheme}:` === parsed.protocol &&
          (a.target.entryPath || '/') === parsed.pathname,
      ) ??
      portMatches.find((a) => `${a.target.scheme}:` === parsed.protocol) ??
      portMatches[0];
    return {
      channel: 'lan_direct',
      card: matchedCard,
      title: matchedCard.name,
      key: matchedCard.key,
      targetUrl: `${matchedCard.target.scheme}://127.0.0.1:${matchedCard.target.port}${matchedCard.target.entryPath}`,
      openMode: matchedCard.openMode,
      requestedUrl: trimmed,
      simulatedRealUrl: `${matchedCard.target.scheme}://192.168.31.10:${matchedCard.target.port}${matchedCard.target.entryPath}`,
    };
  } catch {
    return null;
  }
}

export function resolveDemoImageDataUrl(rawUrl: string, icons: DemoAssetIconMap): string {
  if (!rawUrl || rawUrl.startsWith('data:') || rawUrl.startsWith('blob:')) {
    return rawUrl;
  }
  const normalized = rawUrl.trim();
  const pluginIconMatch = normalized.match(/(?:^|\/)demo\/([^/?#]+)\/icon\.(?:svg|png)(?:[?#].*)?$/i);
  if (pluginIconMatch) {
    return icons.pluginIconDataUrls[pluginIconMatch[1]] ?? rawUrl;
  }
  const catalogIconMatch = normalized.match(/(?:^|\/)catalog\/icons\/([^/.?#]+)\.(?:png|svg)(?:[?#].*)?$/i);
  if (catalogIconMatch) {
    return icons.pluginIconDataUrls[catalogIconMatch[1]] ?? rawUrl;
  }
  const webAppIconMatch = normalized.match(/(?:^|\/)catalog\/webapp-icons\/(xmhubweb[0-9]+)\.png(?:[?#].*)?$/i);
  if (webAppIconMatch) {
    return icons.resolveWebAppIcon?.(webAppIconMatch[1]) ?? icons.pluginIconDataUrls.dockerctl ?? icons.hubIconDataUrl;
  }
  if (/(?:^|\/)icon\.png(?:[?#].*)?$/i.test(normalized)) {
    return icons.hubIconDataUrl;
  }
  return rawUrl;
}

export function syncDemoWorkbenchContexts(): void {
  for (const pluginId of STANDALONE_WORKBENCH_PLUGIN_IDS) {
    setInlineWorkbenchRuntimeContext(pluginId, {
      pluginId,
      basePath: `/demo/${pluginId}`,
      marketPath: '#/',
      sessionToken: `demo-${pluginId}-session`,
      csrfToken: `demo-${pluginId}-csrf`,
      sessionHeaderName: PLUGIN_SESSION_HEADER_MAP[pluginId] ?? '',
    });
  }
}

function ensureMetaTag(name: string, content: string): void {
  if (typeof document === 'undefined' || !document.head) return;
  let meta = document.querySelector(`meta[name="${name}"]`) as HTMLMetaElement | null;
  if (!meta) {
    meta = document.createElement('meta');
    meta.name = name;
    document.head.appendChild(meta);
  }
  meta.content = content;
}

export function restoreDemoHubSession(): void {
  ensureMetaTag('session-token', 'demo-hub-session');
  ensureMetaTag('csrf-token', 'demo-hub-csrf');
  if (typeof window !== 'undefined') {
    try {
      const storage = window.sessionStorage;
      const keysToRemove: string[] = [];
      for (let i = 0; i < storage.length; i += 1) {
        const key = storage.key(i);
        if (key && (key.startsWith('hg_session:') || key.startsWith('hg_csrf:'))) {
          keysToRemove.push(key);
        }
      }
      for (const key of keysToRemove) {
        storage.removeItem(key);
      }
    } catch {
      // Ignore storage access errors in restricted sandboxes
    }
  }
}

function patchImageSrcInterceptor(icons: DemoAssetIconMap): void {
  if (typeof window === 'undefined' || typeof HTMLImageElement === 'undefined') {
    return;
  }
  const win = window as unknown as {
    __xmhubDemoImgPatched?: boolean;
    __xmhubDemoIcons?: DemoAssetIconMap;
  };
  win.__xmhubDemoIcons = icons;
  if (win.__xmhubDemoImgPatched) return;
  win.__xmhubDemoImgPatched = true;

  const srcDesc = Object.getOwnPropertyDescriptor(HTMLImageElement.prototype, 'src');
  if (srcDesc?.set) {
    const nativeSet = srcDesc.set;
    Object.defineProperty(HTMLImageElement.prototype, 'src', {
      configurable: srcDesc.configurable ?? true,
      enumerable: srcDesc.enumerable ?? true,
      get: srcDesc.get,
      set(value: string) {
        const activeIcons = win.__xmhubDemoIcons ?? icons;
        nativeSet.call(this, resolveDemoImageDataUrl(String(value ?? ''), activeIcons));
      },
    });
  }

  const nativeSetAttribute = Element.prototype.setAttribute;
  Element.prototype.setAttribute = function patchedSetAttribute(name: string, value: string): void {
    if (this instanceof HTMLImageElement && name.toLowerCase() === 'src') {
      const activeIcons = win.__xmhubDemoIcons ?? icons;
      nativeSetAttribute.call(this, name, resolveDemoImageDataUrl(String(value ?? ''), activeIcons));
      return;
    }
    nativeSetAttribute.call(this, name, value);
  };
}

function installDemoLinkClickInterceptor(
  router: DemoBackendRouter,
  onDemoNotice?: (message: string) => void,
): void {
  if (typeof document === 'undefined') return;
  const doc = document as Document & {
    __xmhubDemoDownloadPatched?: boolean;
    __xmhubDemoLinkNotice?: (message: string) => void;
    __xmhubDemoLinkRouter?: DemoBackendRouter;
  };
  doc.__xmhubDemoLinkNotice = onDemoNotice;
  doc.__xmhubDemoLinkRouter = router;
  if (doc.__xmhubDemoDownloadPatched) return;
  doc.__xmhubDemoDownloadPatched = true;

  document.addEventListener(
    'click',
    (event) => {
      const target = event.target as HTMLElement | null;
      const anchor = target?.closest?.('a') as HTMLAnchorElement | null;
      if (!anchor) return;
      const href = anchor.getAttribute('href') || '';
      const result = classifyDemoAnchorInterception(href);
      if (result.intercepted && result.message) {
        event.preventDefault();
        if (/(?:^|\/)api\/diagnostics\/download(?:\?|$)/i.test(href)) {
          const activeRouter = doc.__xmhubDemoLinkRouter ?? router;
          const dlName = anchor.getAttribute('download') || 'xiaomi-nas-plugin-hub-demo-diagnostics.json';
          void activeRouter.handleFetch(href).then(async (resp) => {
            if (!resp.ok) return;
            triggerBrowserBlobDownload(
              await resp.blob(),
              dlName,
              doc,
            );
          }).catch(() => {});
        }
        doc.__xmhubDemoLinkNotice?.(result.message);
      }
    },
    true,
  );
}

let demoPreviewSeq = 0;

export interface DemoReservedPopupHandle {
  opener: unknown;
  closed: boolean;
  close: () => void;
  location: { replace: (nextUrl: string) => void };
}

export function createDemoReservedPopup(onNavigate: (nextUrl: string) => void): DemoReservedPopupHandle {
  const handle: DemoReservedPopupHandle = {
    opener: typeof window !== 'undefined' ? window : null,
    closed: false,
    close() {
      handle.closed = true;
    },
    location: {
      replace(nextUrl: string) {
        if (handle.closed) return;
        const cleanUrl = String(nextUrl ?? '').trim();
        if (!cleanUrl) return;
        onNavigate(cleanUrl);
      },
    },
  };
  return handle;
}

function installWindowOpenInterceptor(
  router: DemoBackendRouter,
  onDemoNotice?: (message: string) => void,
  onOpenDemoWebApp?: (preview: DemoWebAppPreview) => void,
): void {
  if (typeof window === 'undefined') return;
  const win = window as unknown as {
    __xmhubDemoOpenPatched?: boolean;
    __xmhubDemoRouter?: DemoBackendRouter;
    __xmhubDemoNotice?: (message: string) => void;
    __xmhubDemoOpenWebApp?: (preview: DemoWebAppPreview) => void;
  };
  win.__xmhubDemoRouter = router;
  win.__xmhubDemoNotice = onDemoNotice;
  win.__xmhubDemoOpenWebApp = onOpenDemoWebApp;
  if (win.__xmhubDemoOpenPatched) return;
  win.__xmhubDemoOpenPatched = true;
  const nativeOpen = window.open.bind(window);
  window.open = function patchedDemoOpen(
    url?: string | URL,
    target?: string,
    features?: string,
  ): Window | null {
    const rawUrl = typeof url === 'string' ? url : url instanceof URL ? url.href : '';
    const notify = win.__xmhubDemoNotice ?? onDemoNotice;
    const openPreview = win.__xmhubDemoOpenWebApp ?? onOpenDemoWebApp;
    const dispatchUrl = (targetUrl: string): Window | null => {
      const activeRouter = win.__xmhubDemoRouter ?? router;
      const webAppMatch = classifyDemoWindowOpen(targetUrl, {
        currentHref: window.location.href,
        webApps: activeRouter.hubStore.getWebApps(),
      });
      if (webAppMatch) {
        if (openPreview) {
          demoPreviewSeq += 1;
          openPreview({ id: demoPreviewSeq, ...webAppMatch });
        } else {
          const modeText = webAppMatch.channel === 'proxy' ? '内嵌反代预览' : '局域网直连';
          notify?.(
            `演示模式：模拟${modeText}「${webAppMatch.title}」（${webAppMatch.simulatedRealUrl}），实机环境将直通 ${webAppMatch.targetUrl}。`,
          );
        }
        return null;
      }
      const anchorResult = classifyDemoAnchorInterception(targetUrl);
      if (anchorResult.intercepted && anchorResult.message) {
        notify?.(anchorResult.message);
        return null;
      }
      return nativeOpen(targetUrl, target, features);
    };
    if (rawUrl.trim().toLowerCase() === 'about:blank') {
      return createDemoReservedPopup((nextUrl) => {
        void dispatchUrl(nextUrl);
      }) as unknown as Window;
    }
    if (rawUrl) {
      return dispatchUrl(rawUrl);
    }
    return nativeOpen(url, target, features);
  };
}

function normalizeHeaders(raw?: HeadersInit): Record<string, string> {
  const out: Record<string, string> = {};
  if (!raw) return out;
  if (raw instanceof Headers) {
    raw.forEach((value, key) => {
      out[key] = value;
    });
    return out;
  }
  if (Array.isArray(raw)) {
    for (const [k, v] of raw) {
      out[String(k)] = String(v);
    }
    return out;
  }
  for (const [k, v] of Object.entries(raw)) {
    if (v !== undefined) out[k] = String(v);
  }
  return out;
}

export function installDemoRuntime(options: InstallDemoRuntimeOptions): () => void {
  const { router, icons, onNavigatePlugin, onDemoNotice, onOpenDemoWebApp } = options;

  syncDemoWorkbenchContexts();
  ensureMetaTag('hub-ui-engine', 'react-hyperglass');
  restoreDemoHubSession();
  patchImageSrcInterceptor(icons);
  installDemoLinkClickInterceptor(router, onDemoNotice);
  installWindowOpenInterceptor(router, onDemoNotice, onOpenDemoWebApp);

  if (typeof window !== 'undefined') {
    const win = window as unknown as {
      openManagedPlugin?: (pkg: CatalogPackage) => Promise<void>;
      __xmhubDemoFetchPatched?: boolean;
      __xmhubDemoRouter?: DemoBackendRouter;
      __xmhubDemoNavigate?: (pluginId: string) => void;
    };
    win.__xmhubDemoRouter = router;
    win.__xmhubDemoNavigate = onNavigatePlugin;
    win.openManagedPlugin = async (pkg: CatalogPackage) => {
      win.__xmhubDemoNavigate?.(pkg.id);
    };

    if (!win.__xmhubDemoFetchPatched) {
      win.__xmhubDemoFetchPatched = true;
      const nativeFetch = window.fetch.bind(window);
      window.fetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
        const rawUrl =
          typeof input === 'string'
            ? input
            : input instanceof URL
              ? input.href
              : input.url;
        const activeRouter = win.__xmhubDemoRouter ?? router;
        if (!activeRouter.canHandle(rawUrl)) {
          return nativeFetch(input, init);
        }

        const method = (init?.method ?? (input instanceof Request ? input.method : 'GET')).toUpperCase();
        const signal = init?.signal ?? (input instanceof Request ? input.signal : undefined);
        const headers = normalizeHeaders(init?.headers ?? (input instanceof Request ? input.headers : undefined));

        let bodyText = '';
        let bodyBytesLength = 0;
        const rawBody = init?.body;
        if (typeof rawBody === 'string') {
          bodyText = rawBody;
          bodyBytesLength = new TextEncoder().encode(rawBody).length;
        } else if (rawBody instanceof Blob) {
          bodyBytesLength = rawBody.size;
          const fileName = 'name' in rawBody && typeof (rawBody as File).name === 'string'
            ? (rawBody as File).name
            : 'plugin-package.mihub';
          bodyText = JSON.stringify({ __fileName: fileName, __fileSize: rawBody.size });
        } else if (rawBody instanceof ArrayBuffer) {
          bodyBytesLength = rawBody.byteLength;
        } else if (ArrayBuffer.isView(rawBody)) {
          bodyBytesLength = rawBody.byteLength;
        } else if (input instanceof Request && method !== 'GET' && method !== 'HEAD') {
          try {
            bodyText = await input.clone().text();
            bodyBytesLength = new TextEncoder().encode(bodyText).length;
          } catch {
            bodyText = '';
          }
        }

        return activeRouter.handleFetch(rawUrl, {
          method,
          headers,
          bodyText,
          bodyBytesLength,
          signal,
        });
      };
    }
  }

  return () => {
    // Keep fetch/image interceptors active across React StrictMode double mounts
  };
}
