const hubPrefix = HubNavigation.basePrefix(window.location.pathname, document.querySelector('meta[name="plugin-base-path"]')?.content);
const hubUrl = path => HubNavigation.resourceUrl(hubPrefix, path);
const hostChannel = typeof HubNavigation.hostChannel === 'function' ? HubNavigation.hostChannel(window, hubPrefix) : 'lan_browser';
document.getElementById('marketView')?.setAttribute?.('data-host-channel', hostChannel);
document.getElementById('managedPluginView')?.setAttribute?.('data-host-channel', hostChannel);
const categoryFilterBar = document.getElementById('categoryFilterBar');
const pluginGrid = document.getElementById('pluginGrid');
const officialAppList = document.getElementById('officialAppList');
const summaryBadge = document.getElementById('hubSummaryBadge');
const toastBanner = document.getElementById('toastBanner');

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

let catalogState = { categories: [], packages: [], officialApps: [] };
let activeCategory = 'all';
let isPreview = false;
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
  frame.setAttribute('sandbox', 'allow-scripts allow-same-origin allow-forms allow-downloads');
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
  // Independent M5c React HyperGlass pages embed their own topbar + return control.
  // Hide the redundant outer bar once loaded and bridge return clicks / messages cleanly.
  frame.addEventListener('load', () => {
    syncIframeTheme();
    try {
      const fDoc = frame.contentDocument;
      if (fDoc?.querySelector('meta[name="m5c-ui-engine"][content="react-hyperglass"]')) {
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
  if (toastBanner) {
    toastBanner.hidden = false;
    toastBanner.textContent = msg;
    if (toastBanner.classList) {
      toastBanner.classList.add('visible');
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
      if (toastBanner) {
        if (toastBanner.classList) {
          toastBanner.classList.remove('visible');
        }
        toastBanner.hidden = true;
      }
      globalThis.__hgToastTimer = undefined;
    }, 10000);
    showToast.timer = timerId;
    globalThis.__hgToastTimer = timerId;
  }
}

function statusBadgeClass(status) {
  if (status === 'installed') return 'badge badge-success';
  if (status === 'update_available') return 'badge badge-warn';
  if (status === 'rollback_available') return 'badge badge-neutral';
  return 'badge badge-neutral';
}

function renderOfficialApps() {
  const apps = catalogState.officialApps || [];
  if (!apps.length) {
    const empty = document.createElement('span');
    empty.className = 'badge badge-neutral';
    empty.textContent = '未检测到其它官方条目';
    officialAppList.replaceChildren(empty);
    return;
  }
  officialAppList.replaceChildren(
    ...apps.map(app => {
      const badge = document.createElement('span');
      badge.className = 'badge badge-success';
      badge.textContent = `${app.name} (${app.status} · 只读保留)`;
      return badge;
    })
  );
}

function renderCategoryBar() {
  const allItem = { id: 'all', label: `全部 (${catalogState.packages.length})` };
  const items = [
    allItem,
    ...(catalogState.categories || []).map(cat => ({
      id: cat.id,
      label: `${cat.label} (${catalogState.packages.filter(p => p.category === cat.id).length})`,
    })),
  ];
  categoryFilterBar.replaceChildren(
    ...items.map(item => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = `cat-btn${activeCategory === item.id ? ' active' : ''}`;
      btn.textContent = item.label;
      btn.addEventListener('click', () => {
        activeCategory = item.id;
        renderCategoryBar();
        renderPluginGrid();
      });
      return btn;
    })
  );
}

function createPluginCard(pkg) {
  const card = document.createElement('article');
  card.className = 'plugin-card';

  const top = document.createElement('div');
  top.className = 'plugin-top';

  const icon = document.createElement('img');
  icon.className = 'plugin-icon';
  try {
    icon.src = pkg.icon ? hubUrl(`catalog/${pkg.icon}`) : '';
  } catch {
    icon.src = '';
  }
  icon.alt = pkg.name;

  const meta = document.createElement('div');
  meta.className = 'plugin-meta';

  const titleRow = document.createElement('div');
  titleRow.className = 'plugin-title-row';

  const title = document.createElement('strong');
  title.textContent = pkg.name;

  const catBadge = document.createElement('span');
  catBadge.className = 'badge badge-neutral';
  catBadge.textContent = pkg.categoryLabel || pkg.category;

  const stateBadge = document.createElement('span');
  stateBadge.className = statusBadgeClass(pkg.status);
  stateBadge.textContent = pkg.statusLabel || pkg.status;

  titleRow.append(title, catBadge, stateBadge);
  if (pkg.channel === 'candidate') {
    const chBadge = document.createElement('span');
    chBadge.className = 'badge badge-warn';
    chBadge.textContent = '候选通道';
    titleRow.append(chBadge);
  }

  const summary = document.createElement('p');
  summary.className = 'plugin-summary';
  summary.textContent = pkg.summary;

  meta.append(titleRow, summary);
  top.append(icon, meta);

  const footer = document.createElement('div');
  footer.className = 'plugin-footer';

  const verInfo = document.createElement('span');
  verInfo.className = 'plugin-version';
  verInfo.textContent = pkg.installedVersion
    ? `当前 ${pkg.installedVersion} · 仓库 ${pkg.version} · 端口 ${pkg.port}`
    : `版本 ${pkg.version} · 端口 ${pkg.port}`;

  const btnGroup = document.createElement('div');
  btnGroup.className = 'plugin-btn-group';

  if (pkg.installedVersion && pkg.entryUrl) {
    const openLink = document.createElement('button');
    openLink.type = 'button';
    openLink.className = 'btn btn-secondary';
    openLink.textContent = '打开插件';
    openLink.addEventListener('click', event => {
      event.preventDefault();
      openManagedPlugin(pkg);
    });
    btnGroup.append(openLink);
  }

  const installBtn = document.createElement('button');
  installBtn.type = 'button';
  installBtn.className = 'btn btn-primary';
  if (pkg.status === 'entry_missing') {
    installBtn.textContent = '入口不可用';
    installBtn.disabled = true;
  } else if (pkg.status === 'installed') {
    installBtn.textContent = '已安装';
    installBtn.disabled = true;
  } else if (pkg.status === 'update_available') {
    installBtn.textContent = '升级';
    installBtn.addEventListener('click', () => runMutation('install', pkg, installBtn));
  } else if (pkg.status === 'rollback_available') {
    installBtn.className = 'btn btn-secondary';
    installBtn.textContent = '回退';
    installBtn.addEventListener('click', () => runMutation('install', pkg, installBtn));
  } else {
    installBtn.textContent = '安装';
    installBtn.addEventListener('click', () => runMutation('install', pkg, installBtn));
  }
  btnGroup.append(installBtn);

  if (pkg.managed) {
    const removeBtn = document.createElement('button');
    removeBtn.type = 'button';
    removeBtn.className = 'btn btn-danger';
    removeBtn.textContent = '卸载';
    removeBtn.addEventListener('click', () => runMutation('uninstall', pkg, removeBtn));
    btnGroup.append(removeBtn);
  }

  footer.append(verInfo, btnGroup);
  card.append(top, footer);
  return card;
}

function renderPluginGrid() {
  const filtered =
    activeCategory === 'all'
      ? catalogState.packages
      : catalogState.packages.filter(pkg => pkg.category === activeCategory);
  pluginGrid.replaceChildren(...filtered.map(createPluginCard));
}

async function refreshCatalog() {
  try {
    const activeSession = readHubToken('session-token', 'session');
    const headers = activeSession ? { 'X-Hub-Session': activeSession } : {};
    const resp = await fetch(hubUrl('api/catalog'), {
      credentials: 'same-origin',
      cache: 'no-store',
      headers,
    });
    const body = await resp.json();
    if (!resp.ok || !body.ok) {
      throw new Error(body.error || '无法加载插件目录');
    }
    catalogState = body.catalog;
    isPreview = Boolean(body.preview);
    const installedCount = catalogState.packages.filter(p => p.installedVersion).length;
    summaryBadge.textContent = `${installedCount}/${catalogState.packages.length} 已安装${isPreview ? ' · 预览模式' : ''}`;
    renderOfficialApps();
    renderCategoryBar();
    renderPluginGrid();
  } catch (err) {
    showToast(err.message);
  }
}

async function runMutation(action, pkg, btn) {
  if (isPreview) {
    showToast('预览模式不会修改 NAS');
    return;
  }
  const prevText = btn.textContent;
  btn.disabled = true;
  btn.textContent = action === 'install' ? '处理中…' : '卸载中…';
  try {
    const activeSession = readHubToken('session-token', 'session');
    const activeCsrf = readHubToken('csrf-token', 'csrf');
    const headers = { 'Content-Type': 'application/json' };
    if (activeSession) headers['X-Hub-Session'] = activeSession;
    if (activeCsrf) headers['X-CSRF-Token'] = activeCsrf;
    const resp = await fetch(hubUrl(`api/${action}`), {
      method: 'POST',
      credentials: 'same-origin',
      headers,
      body: JSON.stringify({ id: pkg.id }),
    });
    const body = await resp.json();
    if (!resp.ok || !body.ok) {
      throw new Error(body.error || '操作失败');
    }
    showToast(action === 'install' ? `${pkg.name} 已部署完成` : `${pkg.name} 已卸载（用户数据已保留）`);
    await refreshCatalog();
  } catch (err) {
    showToast(err.message);
    btn.disabled = false;
    btn.textContent = prevText;
  }
}

globalThis.openManagedPlugin = openManagedPlugin;
if (document.querySelector('meta[name="hub-ui-engine"]')?.content !== 'react-hyperglass') {
  document.getElementById('refreshBtn')?.addEventListener('click', refreshCatalog);
  refreshCatalog();
}
