const hubPrefix = HubNavigation.basePrefix(window.location.pathname, document.querySelector('meta[name="plugin-base-path"]')?.content);
const hubUrl = path => HubNavigation.resourceUrl(hubPrefix, path);
const hostChannel = typeof HubNavigation.hostChannel === 'function' ? HubNavigation.hostChannel(window, hubPrefix) : 'lan_browser';
document.getElementById('marketView')?.setAttribute?.('data-host-channel', hostChannel);
document.getElementById('managedPluginView')?.setAttribute?.('data-host-channel', hostChannel);

function readHubToken(metaName, storageKind) {
  const raw = document.querySelector(`meta[name="${metaName}"]`)?.content?.trim() || '';
  if (raw && raw !== '__CSRF_TOKEN__' && raw !== '__SESSION_TOKEN__') {
    return raw;
  }
  try {
    return window.sessionStorage?.getItem(`hg_${storageKind}:${hubPrefix || '/'}`)?.trim() || '';
  } catch {
    return '';
  }
}

let closeManagedView = null;
let openPluginSeq = 0;
const loadedPluginAdapters = new Map();

function inferPluginId(pkg, basePath, pluginUrl) {
  if (pkg && typeof pkg.id === 'string' && pkg.id.trim()) return pkg.id.trim();
  if (pkg && typeof pkg.uiKey === 'string' && pkg.uiKey.trim()) return pkg.uiKey.trim();
  const source = (basePath || pluginUrl || '').split('?')[0].replace(/\/index\.html$/i, '');
  const parts = source.split('/').filter(Boolean);
  return parts.length ? parts[parts.length - 1] : '';
}

function resolvePluginUiAdapter(pluginId) {
  if (!pluginId) return null;
  const realms = [globalThis];
  if (typeof window !== 'undefined') {
    realms.push(window);
    try {
      if (window.rawWindow) realms.push(window.rawWindow);
      if (window.proxyWindow) realms.push(window.proxyWindow);
    } catch {
      // Ignore sandbox bridge getter errors
    }
  }
  try {
    if (globalThis.rawWindow) realms.push(globalThis.rawWindow);
    if (globalThis.proxyWindow) realms.push(globalThis.proxyWindow);
  } catch {
    // Ignore sandbox bridge getter errors
  }
  for (const realm of realms) {
    if (!realm) continue;
    try {
      const registry = realm.XiaomiNasPluginUI;
      if (registry && registry[pluginId] && typeof registry[pluginId].mount === 'function') {
        return registry[pluginId];
      }
    } catch {
      // Ignore cross-realm access errors
    }
  }
  return null;
}

function resolveAssetBase() {
  const microBase =
    (typeof globalThis !== 'undefined' && globalThis.__MICRO_APP_PUBLIC_PATH__) ||
    (typeof window !== 'undefined' && window.__MICRO_APP_PUBLIC_PATH__) ||
    '';
  const candidate = String(microBase || (typeof window !== 'undefined' && window.location?.href) || '').trim();
  if (!candidate || typeof URL !== 'function') {
    return '';
  }
  try {
    const parsed = new URL(candidate);
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      return parsed.href;
    }
  } catch {
    // Ignore non-HTTP(S) location href (e.g. file:// in desktop Electron shell)
  }
  return '';
}

function resolveAssetHref(pathOrUrl, assetBase) {
  if (assetBase && typeof URL === 'function') {
    try {
      return new URL(pathOrUrl, assetBase).href;
    } catch {
      return pathOrUrl;
    }
  }
  return pathOrUrl;
}

function resolveHostChannel() {
  if (typeof HubNavigation !== 'undefined' && typeof HubNavigation.hostChannel === 'function') {
    return HubNavigation.hostChannel(typeof window !== 'undefined' ? window : null, hubPrefix);
  }
  return hubPrefix ? 'mobile_app_webview' : 'lan_browser';
}

function loadExternalScript(src, isModule, errorLabel) {
  return new Promise((resolve, reject) => {
    const script = document.createElement('script');
    if (isModule) script.type = 'module';
    script.src = src;
    script.onload = resolve;
    script.onerror = () => reject(new Error(errorLabel));
    if (typeof document.body.appendChild === 'function') {
      document.body.appendChild(script);
    } else {
      document.body.append(script);
    }
  });
}

function isSafeRelativePluginAsset(rawSrc) {
  const cleaned = String(rawSrc || '').trim().replace(/^\.\//, '').replace(/^\//, '');
  if (
    !cleaned ||
    /[\x00-\x1f\x7f\\]/.test(cleaned) ||
    /^\/\//.test(cleaned) ||
    /^[A-Za-z][A-Za-z0-9+.-]*:/.test(cleaned)
  ) {
    return null;
  }
  const pathOnly = cleaned.split(/[?#]/)[0];
  let decodedPath = pathOnly;
  try {
    decodedPath = decodeURIComponent(pathOnly);
  } catch {
    return null;
  }
  if (
    decodedPath.includes('\\') ||
    /(?:^|\/)\.\.(?:\/|$)/.test(pathOnly) ||
    /(?:^|\/)\.\.(?:\/|$)/.test(decodedPath)
  ) {
    return null;
  }
  return cleaned;
}

function isPluginEntryPath(path) {
  return path.startsWith('/plugin/') || (!hubPrefix && /^\/apps\/[a-z0-9-]+(?:\/|$)/.test(path));
}

function resolveSafePluginUrl(rawUrl) {
  const stripped = String(rawUrl || '')
    .trim()
    .replace(/^\/[A-Za-z]:(?=\/|$)/, '');
  if (!stripped || /[\x00-\x1f\x7f\\]/.test(stripped) || /^\/\//.test(stripped)) {
    return null;
  }
  const assetBase = globalThis.__MICRO_APP_PUBLIC_PATH__ || window.location?.href || '';
  if (/^[A-Za-z][A-Za-z0-9+.-]*:/.test(stripped)) {
    if (!assetBase || typeof URL !== 'function') {
      return null;
    }
    try {
      const baseParsed = new URL(assetBase);
      const targetParsed = new URL(stripped);
      if (targetParsed.origin !== baseParsed.origin) {
        return null;
      }
      const pathOnly = targetParsed.pathname;
      const decodedPath = decodeURIComponent(pathOnly);
      if (
        !isPluginEntryPath(pathOnly) ||
        decodedPath.includes('\\') ||
        /(?:^|\/)\.\.(?:\/|$)/.test(pathOnly) ||
        /(?:^|\/)\.\.(?:\/|$)/.test(decodedPath)
      ) {
        return null;
      }
      return `${pathOnly}${targetParsed.search}${targetParsed.hash}`;
    } catch {
      return null;
    }
  }
  const pathOnly = stripped.split(/[?#]/)[0];
  if (!isPluginEntryPath(pathOnly)) return null;
  let decodedPath = pathOnly;
  try {
    decodedPath = decodeURIComponent(pathOnly);
  } catch {
    return null;
  }
  if (
    decodedPath.includes('\\') ||
    /(?:^|\/)\.\.(?:\/|$)/.test(pathOnly) ||
    /(?:^|\/)\.\.(?:\/|$)/.test(decodedPath)
  ) {
    return null;
  }
  return stripped;
}

function syncManagedContainerTheme(container) {
  if (!container || typeof container.setAttribute !== 'function') {
    return () => {};
  }
  const docEl = typeof document !== 'undefined' ? document.documentElement : null;
  const applyTheme = () => {
    if (!docEl || typeof docEl.getAttribute !== 'function') {
      return;
    }
    const theme = docEl.getAttribute('data-theme');
    const mode = docEl.getAttribute('data-theme-mode');
    if (theme) {
      container.setAttribute('data-theme', theme);
    } else if (typeof container.removeAttribute === 'function') {
      container.removeAttribute('data-theme');
    }
    if (mode) {
      container.setAttribute('data-theme-mode', mode);
    } else if (typeof container.removeAttribute === 'function') {
      container.removeAttribute('data-theme-mode');
    }
  };
  applyTheme();
  let observer = null;
  if (docEl && typeof MutationObserver === 'function') {
    observer = new MutationObserver(applyTheme);
    observer.observe(docEl, { attributes: true, attributeFilter: ['data-theme', 'data-theme-mode'] });
  }
  return () => {
    observer?.disconnect();
    if (typeof container.removeAttribute === 'function') {
      container.removeAttribute('data-theme');
      container.removeAttribute('data-theme-mode');
    }
  };
}

function mountStandalonePluginFrame(root, container, market, pkg, validatedEntryUrl) {
  const safeEntryUrl = resolveSafePluginUrl(validatedEntryUrl || (pkg && pkg.entryUrl));
  if (!safeEntryUrl) {
    throw new Error('插件入口地址不合法');
  }
  const assetBase = resolveAssetBase();
  const styles = document.createElement('link');
  styles.rel = 'stylesheet';
  styles.setAttribute('ignore', 'true');
  styles.href = resolveAssetHref(hubUrl('/styles.css'), assetBase);

  const wrapper = document.createElement('div');
  wrapper.className = 'managed-plugin-host';

  const bar = document.createElement('header');
  bar.className = 'managed-plugin-bar';

  const returnBtn = document.createElement('button');
  returnBtn.id = 'returnToMarket';
  returnBtn.type = 'button';
  returnBtn.className = 'managed-plugin-return';
  returnBtn.textContent = '返回插件市场';

  const titleEl = document.createElement('span');
  titleEl.className = 'managed-plugin-title';
  titleEl.textContent = (pkg && (pkg.name || pkg.id)) || '已安装插件';

  if (typeof bar.appendChild === 'function') {
    bar.appendChild(returnBtn);
    bar.appendChild(titleEl);
  } else {
    bar.append(returnBtn, titleEl);
  }

  const frame = document.createElement('iframe');
  frame.className = 'managed-plugin-frame';
  frame.setAttribute(
    'sandbox',
    'allow-scripts allow-same-origin allow-forms allow-downloads allow-popups allow-popups-to-escape-sandbox',
  );
  frame.setAttribute('allowfullscreen', 'true');
  frame.setAttribute('allow', 'fullscreen; autoplay');
  frame.setAttribute('title', titleEl.textContent);
  frame.src = resolveAssetHref(safeEntryUrl, assetBase);

  if (typeof wrapper.appendChild === 'function') {
    wrapper.appendChild(bar);
    wrapper.appendChild(frame);
  } else {
    wrapper.append(bar, frame);
  }
  root.appendChild(styles);
  root.appendChild(wrapper);
  const cleanupThemeSync = syncManagedContainerTheme(container);

  const docEl = typeof document !== 'undefined' ? document.documentElement : null;
  const syncIframeTheme = () => {
    try {
      const targetDocEl = frame.contentDocument?.documentElement;
      if (docEl && targetDocEl) {
        const theme = docEl.getAttribute('data-theme');
        const mode = docEl.getAttribute('data-theme-mode');
        if (theme) {
          targetDocEl.setAttribute('data-theme', theme);
        } else {
          targetDocEl.removeAttribute('data-theme');
        }
        if (mode) {
          targetDocEl.setAttribute('data-theme-mode', mode);
        } else {
          targetDocEl.removeAttribute('data-theme-mode');
        }
        if (theme && frame.contentWindow && typeof frame.contentWindow.CustomEvent === 'function') {
          frame.contentWindow.dispatchEvent(
            new frame.contentWindow.CustomEvent('hg-theme-change', { detail: { mode: mode || theme } }),
          );
        }
      }
    } catch {
      // Ignore cross-origin frame access if sandbox restricts contentDocument
    }
  };

  let iframeThemeObserver = null;
  if (docEl && typeof MutationObserver === 'function') {
    iframeThemeObserver = new MutationObserver(syncIframeTheme);
    iframeThemeObserver.observe(docEl, {
      attributes: true,
      attributeFilter: ['data-theme', 'data-theme-mode'],
    });
  }

  let stopped = false;
  const onPluginMessage = event => {
    if (!event || !event.data || event.data.type !== 'xiaomi-nas-return-to-market') {
      return;
    }
    if (
      typeof window !== 'undefined' &&
      event.origin === window.location.origin &&
      event.source === frame.contentWindow
    ) {
      openPluginSeq++;
      stop();
    }
  };
  if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
    window.addEventListener('message', onPluginMessage);
  }

  const stop = () => {
    if (stopped) return;
    stopped = true;
    iframeThemeObserver?.disconnect();
    if (typeof window !== 'undefined' && typeof window.removeEventListener === 'function') {
      window.removeEventListener('message', onPluginMessage);
    }
    cleanupThemeSync();
    frame.src = 'about:blank';
    root.replaceChildren();
    container.hidden = true;
    market.hidden = false;
    closeManagedView = null;
  };
  returnBtn.addEventListener('click', event => {
    if (event && typeof event.preventDefault === 'function') event.preventDefault();
    openPluginSeq++;
    stop();
  });
  // Standalone React HyperGlass workbench pages embed their own topbar + return control.
  // Hide the redundant outer bar once loaded and bridge return clicks / messages cleanly.
  frame.addEventListener('load', () => {
    syncIframeTheme();
    try {
      const fDoc = frame.contentDocument;
      if (
        fDoc?.querySelector('meta[name="plugin-ui-engine"][content="react-hyperglass"]') ||
        fDoc?.querySelector('meta[name="m5c-ui-engine"][content="react-hyperglass"]')
      ) {
        bar.hidden = true;
        wrapper.classList.add('has-embedded-topbar');
      }
      fDoc?.addEventListener('click', event => {
        const target = event?.target;
        const returnTrigger =
          target && typeof target.closest === 'function'
            ? target.closest('[data-return-to-market]')
            : null;
        if (returnTrigger) {
          event.preventDefault();
          returnBtn.click();
        }
      });
    } catch {
      // Fall back to postMessage handler if contentDocument is inaccessible
    }
  });
  return stop;
}

// Keep the desktop market's measured scrollport in layout while a plugin is open.
// Shadow DOM styles can otherwise size a plugin against the full Electron window.
function showDesktopInlineView(market, container, mount) {
  const viewport = market.querySelector('#marketViewport');
  const catalog = viewport.querySelector('#hubRoot');
  const trigger = document.activeElement;
  viewport.style.position = 'relative';
  catalog.inert = true;
  catalog.style.visibility = 'hidden';
  Object.assign(container.style, { position: 'absolute', inset: '0', height: '100%', maxHeight: '100%', minHeight: '0' });
  Object.assign(mount.style, { display: 'flex', flexDirection: 'column', height: '100%', minHeight: '0' });
  viewport.appendChild(container);
  return () => {
    market.after(container);
    for (const name of ['position', 'inset', 'height', 'max-height', 'min-height']) container.style.removeProperty(name);
    catalog.style.removeProperty('visibility');
    catalog.inert = false;
    if (catalog.contains(trigger)) trigger.focus({ preventScroll: true });
  };
}

async function openManagedPlugin(pkg) {
  if (!pkg || !pkg.entryUrl) return;
  const safeEntryUrl = resolveSafePluginUrl(pkg.entryUrl);
  if (!safeEntryUrl) {
    showToast('插件入口地址不合法');
    return;
  }
  const hostChannel = resolveHostChannel();
  const assetBase = resolveAssetBase();
  if (hostChannel === 'lan_browser') {
    const directHref = resolveAssetHref(safeEntryUrl, assetBase);
    if (typeof window !== 'undefined' && window.location && typeof window.location.assign === 'function') {
      window.location.assign(directHref);
      return;
    }
  }
  const seq = ++openPluginSeq;
  const pluginUrl = safeEntryUrl.split('#')[0];
  try {
    const fetchOpts = { credentials: 'same-origin', cache: 'no-store' };
    if (pluginUrl.startsWith(`${hubPrefix}/apps/`)) {
      const hubSession = readHubToken('session-token', 'session');
      if (hubSession) {
        fetchOpts.headers = { 'X-Hub-Session': hubSession };
      }
    }
    const response = await fetch(resolveAssetHref(pluginUrl, assetBase), fetchOpts);
    if (seq !== openPluginSeq) return;
    if (!response.ok) {
      let errMsg = '无法打开插件';
      if (typeof response.text === 'function') {
        try {
          const errData = JSON.parse(await response.text());
          if (errData && typeof errData.error === 'string' && errData.error) {
            errMsg = errData.error;
          } else if (errData && errData.errorCode === 'PLUGIN_GATEWAY_TOKEN_MISSING') {
            errMsg = '插件网关凭证未就绪，请更新或重装该插件';
          }
        } catch (_e) {
          // Non-JSON gateway/backend error body
        }
      }
      throw new Error(errMsg);
    }
    const html = await response.text();
    if (seq !== openPluginSeq) return;
    const page = new DOMParser().parseFromString(html, 'text/html');
    const rawBasePathMeta = page.querySelector('meta[name="plugin-base-path"]')?.content?.trim() || '';
    const safeBasePath = resolveSafePluginUrl(rawBasePathMeta);
    const basePathMeta = safeBasePath ? safeBasePath.split(/[?#]/)[0].replace(/\/+$/, '') : '';
    const session = page.querySelector('meta[name="session-token"]')?.content || '';
    const csrf = page.querySelector('meta[name="csrf-token"]')?.content || '';
    const rawMarketMeta = page.querySelector('meta[name="plugin-market-path"]')?.content?.trim() || '';
    const safeMarketMeta = rawMarketMeta && rawMarketMeta.startsWith('/') ? rawMarketMeta : (hubPrefix ? `${hubPrefix}/` : '/');
    let shellSelector = '';
    switch (hostChannel) {
      case 'desktop_micro_app':
        shellSelector =
          page.querySelector('meta[name="plugin-shell-selector"]')?.content?.trim() ||
          page.querySelector('meta[name="plugin-inline-selector"]')?.content?.trim() ||
          '';
        break;
      case 'mobile_app_webview':
      default:
        shellSelector = page.querySelector('meta[name="plugin-shell-selector"]')?.content?.trim() || '';
        break;
    }
    const hasInlineBase = Boolean(basePathMeta && shellSelector);
    const inlineShell = hasInlineBase ? page.querySelector(shellSelector) : null;

    const container = document.getElementById('managedPluginView');
    container?.setAttribute?.('data-host-channel', hostChannel);
    const root = container.shadowRoot || container.attachShadow({ mode: 'open' });
    const market = document.getElementById('marketView');
    closeManagedView?.();
    closeManagedView = null;
    root.replaceChildren();

    if (!inlineShell) {
      const stopFrame = mountStandalonePluginFrame(root, container, market, pkg, safeEntryUrl);
      market.hidden = true;
      container.hidden = false;
      closeManagedView = stopFrame;
      return;
    }

    const pluginId = inferPluginId(pkg, basePathMeta, pluginUrl);
    const versionKey = String(pkg.installedVersion || 'latest');
    const assetVersion = encodeURIComponent(versionKey);
    const assetUrl = asset => resolveAssetHref(
      `${basePathMeta}/${asset.includes('?') ? asset : `${asset}?v=${assetVersion}`}`, assetBase,
    );
    const moduleScripts =
      typeof page.querySelectorAll === 'function'
        ? Array.from(page.querySelectorAll('script[type="module"][src]'))
        : [];
    const moduleUrls = moduleScripts.map(el => isSafeRelativePluginAsset(el.getAttribute('src')))
      .filter(Boolean).map(assetUrl);
    const legacyUrl = assetUrl('app.js');
    const cacheKey = JSON.stringify([pluginId, moduleUrls.length ? moduleUrls : legacyUrl]);
    let uiAdapter = loadedPluginAdapters.get(cacheKey);
    if (!uiAdapter) {
      for (const url of moduleUrls) await loadExternalScript(url, true, '无法加载插件前端模块');
      if (moduleUrls.length) uiAdapter = resolvePluginUiAdapter(pluginId);
      if (!uiAdapter) {
        await loadExternalScript(legacyUrl, false, '无法加载插件界面');
        uiAdapter = resolvePluginUiAdapter(pluginId);
      }
      if (uiAdapter) loadedPluginAdapters.set(cacheKey, uiAdapter);
    }
    if (seq !== openPluginSeq) return;
    if (!uiAdapter) {
      throw new Error('插件界面入口未注册');
    }

    const styles = document.createElement('link');
    styles.rel = 'stylesheet';
    styles.setAttribute('ignore', 'true');
    const declaredStyles = page.querySelector('link[rel="stylesheet"][href]')?.getAttribute?.('href');
    styles.href = assetUrl(isSafeRelativePluginAsset(declaredStyles) || 'styles.css');
    root.appendChild(styles);
    if (!styles.sheet && typeof styles.addEventListener === 'function') {
      await new Promise(resolve => {
        let settled = false;
        const done = () => {
          if (settled) return;
          settled = true;
          styles.removeEventListener('load', done);
          styles.removeEventListener('error', done);
          resolve();
        };
        styles.addEventListener('load', done, { once: true });
        styles.addEventListener('error', done, { once: true });
        if (typeof window !== 'undefined' && typeof window.setTimeout === 'function') {
          window.setTimeout(done, 1500);
        }
      });
    }
    if (seq !== openPluginSeq) return;
    const mount = document.importNode(inlineShell, true);
    root.appendChild(mount);
    const restoreDesktopView = hostChannel === 'desktop_micro_app'
      ? showDesktopInlineView(market, container, mount) : null;
    const cleanupThemeSync = syncManagedContainerTheme(container);
    let stopped = false;
    let unmountAdapter = null;
    const teardown = () => {
      if (stopped) return;
      stopped = true;
      cleanupThemeSync();
      try {
        unmountAdapter?.();
      } finally {
        root.replaceChildren();
        container.hidden = true;
        restoreDesktopView?.();
        market.hidden = false;
        if (closeManagedView === teardown) {
          closeManagedView = null;
        }
      }
    };
    try {
      unmountAdapter = uiAdapter.mount(root, {
        basePath: basePathMeta,
        marketPath: safeMarketMeta,
        assetBase,
        session,
        csrf,
        onReturn: () => {
          openPluginSeq++;
          teardown();
        },
      });
    } catch (mountErr) {
      teardown();
      throw mountErr;
    }
    if (stopped) {
      try {
        unmountAdapter?.();
      } finally {
        unmountAdapter = null;
      }
      return;
    }
    if (!restoreDesktopView) market.hidden = true;
    container.hidden = false;
    closeManagedView = teardown;
  } catch (err) {
    if (seq !== openPluginSeq) return;
    showToast((err && err.message) || '无法打开插件');
  }
}

window.addEventListener('unmount', () => {
  openPluginSeq++;
  closeManagedView?.();
  closeManagedView = null;
});

function showToast(msg) {
  if (typeof globalThis.__hgShowToast === 'function') {
    globalThis.__hgShowToast(msg);
    return;
  }
  const bannerEl = document.getElementById('toastBanner');
  if (bannerEl) {
    bannerEl.hidden = false;
    bannerEl.textContent = msg;
    if (bannerEl.classList) {
      bannerEl.classList.add('visible');
    }
  }
  if (globalThis.__hgToastTimer !== undefined && typeof window.clearTimeout === 'function') {
    window.clearTimeout(globalThis.__hgToastTimer);
  }
  if (typeof window.clearTimeout === 'function') {
    window.clearTimeout(showToast.timer);
  }
  if (typeof window.setTimeout === 'function') {
    const timerId = window.setTimeout(() => {
      const currentEl = document.getElementById('toastBanner');
      if (currentEl) {
        if (currentEl.classList) {
          currentEl.classList.remove('visible');
        }
        currentEl.hidden = true;
      }
      globalThis.__hgToastTimer = undefined;
    }, 5000);
    showToast.timer = timerId;
    globalThis.__hgToastTimer = timerId;
  }
}

globalThis.openManagedPlugin = openManagedPlugin;
