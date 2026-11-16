const hubPrefix = HubNavigation.basePrefix(window.location.pathname, document.querySelector('meta[name="plugin-base-path"]')?.content);
const hubUrl = path => HubNavigation.resourceUrl(hubPrefix, path);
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
const loadedPluginScriptVersions = new Map();

function inferPluginId(pkg, basePath, pluginUrl) {
  if (pkg && typeof pkg.id === 'string' && pkg.id.trim()) return pkg.id.trim();
  if (pkg && typeof pkg.uiKey === 'string' && pkg.uiKey.trim()) return pkg.uiKey.trim();
  const source = (basePath || pluginUrl || '').split('?')[0].replace(/\/index\.html$/i, '');
  const parts = source.split('/').filter(Boolean);
  return parts.length ? parts[parts.length - 1] : '';
}

function resolvePluginUiAdapter(pluginId) {
  const registry = globalThis.XiaomiNasPluginUI;
  if (registry && pluginId && registry[pluginId] && typeof registry[pluginId].mount === 'function') {
    return registry[pluginId];
  }
  return null;
}

function loadExternalScript(src, isModule, errorLabel) {
  return new Promise((resolve, reject) => {
    const script = document.createElement('script');
    if (isModule) script.type = 'module';
    script.src = src;
    script.onload = resolve;
    script.onerror = () => reject(new Error(errorLabel));
    document.body.append(script);
  });
}

function mountStandalonePluginFrame(root, container, market, pkg) {
  const assetBase = globalThis.__MICRO_APP_PUBLIC_PATH__ || window.location.href;
  const styles = document.createElement('link');
  styles.rel = 'stylesheet';
  styles.setAttribute('ignore', 'true');
  styles.href = new URL(hubUrl('/styles.css'), assetBase).href;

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

  bar.append(returnBtn, titleEl);

  const frame = document.createElement('iframe');
  frame.className = 'managed-plugin-frame';
  frame.setAttribute('sandbox', 'allow-scripts allow-same-origin allow-forms allow-downloads');
  frame.setAttribute('title', titleEl.textContent);
  frame.src = pkg.entryUrl;

  wrapper.append(bar, frame);
  root.appendChild(styles);
  root.appendChild(wrapper);

  let stopped = false;
  const stop = () => {
    if (stopped) return;
    stopped = true;
    openPluginSeq++;
    frame.src = 'about:blank';
    root.replaceChildren();
    container.hidden = true;
    market.hidden = false;
    closeManagedView = null;
  };
  returnBtn.addEventListener('click', event => {
    if (event && typeof event.preventDefault === 'function') event.preventDefault();
    stop();
  });
  return stop;
}

async function openManagedPlugin(pkg) {
  if (!pkg || !pkg.entryUrl) return;
  const seq = ++openPluginSeq;
  const pluginUrl = pkg.entryUrl.split('#')[0].replace(/^\/[A-Za-z]:(?=\/|$)/, '');
  try {
    const fetchOpts = { credentials: 'same-origin', cache: 'no-store' };
    if (hubPrefix && pluginUrl.startsWith(`${hubPrefix}/`)) {
      const hubSession = readHubToken('session-token', 'session');
      if (hubSession) {
        fetchOpts.headers = { 'X-Hub-Session': hubSession };
      }
    }
    const response = await fetch(pluginUrl, fetchOpts);
    if (seq !== openPluginSeq) return;
    if (!response.ok) throw new Error('无法打开插件');
    const page = new DOMParser().parseFromString(await response.text(), 'text/html');
    const basePathMeta = (page.querySelector('meta[name="plugin-base-path"]')?.content?.trim() || '').replace(/^\/[A-Za-z]:(?=\/|$)/, '');
    const session = page.querySelector('meta[name="session-token"]')?.content || '';
    const csrf = page.querySelector('meta[name="csrf-token"]')?.content || '';
    const shellSelector = page.querySelector('meta[name="plugin-shell-selector"]')?.content?.trim() || '';
    const hasInlineBase = Boolean(basePathMeta && basePathMeta !== '__COMMUNITY_BASE_PATH__' && shellSelector);
    const inlineShell = hasInlineBase ? page.querySelector(shellSelector) : null;

    const container = document.getElementById('managedPluginView');
    const root = container.shadowRoot || container.attachShadow({ mode: 'open' });
    const market = document.getElementById('marketView');
    closeManagedView?.();
    closeManagedView = null;
    root.replaceChildren();

    if (!inlineShell) {
      const stopFrame = mountStandalonePluginFrame(root, container, market, pkg);
      market.hidden = true;
      container.hidden = false;
      closeManagedView = stopFrame;
      return;
    }

    const pluginId = inferPluginId(pkg, basePathMeta, pluginUrl);
    const assetBase = globalThis.__MICRO_APP_PUBLIC_PATH__ || window.location.href;
    const versionKey = String(pkg.installedVersion || 'latest');
    const assetVersion = encodeURIComponent(versionKey);
    const cacheKey = `${pluginId || basePathMeta}@${versionKey}`;

    if (typeof page.querySelectorAll === 'function' && loadedPluginScriptVersions.get(`mod:${cacheKey}`) !== versionKey) {
      const moduleScripts = Array.from(page.querySelectorAll('script[type="module"][src]'));
      for (const modEl of moduleScripts) {
        const rawSrc = (modEl.getAttribute('src') || '').replace(/^\.\//, '').replace(/^\//, '');
        if (rawSrc) {
          const modUrl = new URL(`${basePathMeta}/${rawSrc}?v=${assetVersion}`, assetBase).href;
          await loadExternalScript(modUrl, true, '无法加载插件前端模块');
          if (seq !== openPluginSeq) return;
        }
      }
      loadedPluginScriptVersions.set(`mod:${cacheKey}`, versionKey);
    }

    let uiAdapter = resolvePluginUiAdapter(pluginId);
    if (!uiAdapter || loadedPluginScriptVersions.get(cacheKey) !== versionKey) {
      const scriptUrl = new URL(`${basePathMeta}/app.js?v=${assetVersion}`, assetBase).href;
      await loadExternalScript(scriptUrl, false, '无法加载插件界面');
      if (seq !== openPluginSeq) return;
      loadedPluginScriptVersions.set(cacheKey, versionKey);
      uiAdapter = resolvePluginUiAdapter(pluginId);
    }
    if (!uiAdapter) {
      throw new Error('插件界面入口未注册');
    }

    const styles = document.createElement('link');
    styles.rel = 'stylesheet';
    styles.setAttribute('ignore', 'true');
    styles.href = new URL(`${basePathMeta}/styles.css?v=${assetVersion}`, assetBase).href;
    root.appendChild(styles);
    root.appendChild(document.importNode(inlineShell, true));
    const stop = uiAdapter.mount(root, {
      basePath: basePathMeta,
      session,
      csrf,
      onReturn: () => {
        openPluginSeq++;
        stop();
        root.replaceChildren();
        container.hidden = true;
        market.hidden = false;
        closeManagedView = null;
      },
    });
    market.hidden = true;
    container.hidden = false;
    closeManagedView = stop;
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
  if (globalThis.__hgToastTimer !== undefined) {
    window.clearTimeout(globalThis.__hgToastTimer);
  }
  window.clearTimeout(showToast.timer);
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
  icon.src = hubUrl(`catalog/${pkg.icon}`);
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
