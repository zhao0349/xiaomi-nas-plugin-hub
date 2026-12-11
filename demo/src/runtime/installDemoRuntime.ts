import { STANDALONE_WORKBENCH_PLUGIN_IDS } from '../../../frontend/src/lib/pluginWorkbenches';
import {
  PLUGIN_SESSION_HEADER_MAP,
  setInlineWorkbenchRuntimeContext,
} from '../../../frontend/src/lib/workbenchClient';
import type { CatalogPackage } from '../../../frontend/src/lib/pluginCardState';
import type { DemoBackendRouter } from '../mocks/router';

export interface DemoAssetIconMap {
  hubIconDataUrl: string;
  pluginIconDataUrls: Record<string, string>;
}

export interface InstallDemoRuntimeOptions {
  router: DemoBackendRouter;
  icons: DemoAssetIconMap;
  onNavigatePlugin: (pluginId: string) => void;
  onDemoNotice?: (message: string) => void;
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
  if (/(?:^|\/)catalog\/webapp-icons\/xmhubweb[0-9]+\.png(?:[?#].*)?$/i.test(normalized)) {
    return icons.pluginIconDataUrls.dockerctl ?? icons.hubIconDataUrl;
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

function installDownloadClickInterceptor(onDemoNotice?: (message: string) => void): void {
  if (typeof document === 'undefined') return;
  const doc = document as Document & { __xmhubDemoDownloadPatched?: boolean };
  if (doc.__xmhubDemoDownloadPatched) return;
  doc.__xmhubDemoDownloadPatched = true;

  document.addEventListener(
    'click',
    (event) => {
      const target = event.target as HTMLElement | null;
      const anchor = target?.closest?.('a') as HTMLAnchorElement | null;
      if (!anchor) return;
      const href = anchor.getAttribute('href') || '';
      if (href.startsWith('/demo/nvr/media/') || href.includes('/demo/nvr/media/')) {
        event.preventDefault();
        onDemoNotice?.('演示模式：已在浏览器中模拟触发录像下载，不会下载真实媒体文件。');
      }
    },
    true,
  );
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
  const { router, icons, onNavigatePlugin, onDemoNotice } = options;

  syncDemoWorkbenchContexts();
  ensureMetaTag('hub-ui-engine', 'react-hyperglass');
  ensureMetaTag('session-token', 'demo-hub-session');
  ensureMetaTag('csrf-token', 'demo-hub-csrf');
  patchImageSrcInterceptor(icons);
  installDownloadClickInterceptor((msg) => onDemoNotice?.(msg));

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
