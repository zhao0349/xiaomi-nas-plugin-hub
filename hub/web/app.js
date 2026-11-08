const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content || '';
const sessionToken = document.querySelector('meta[name="session-token"]')?.content || '';
const hubPrefix = HubNavigation.basePrefix(window.location.pathname, document.querySelector('meta[name="plugin-base-path"]')?.content);
const hubUrl = path => HubNavigation.resourceUrl(hubPrefix, path);
const categoryFilterBar = document.getElementById('categoryFilterBar');
const pluginGrid = document.getElementById('pluginGrid');
const officialAppList = document.getElementById('officialAppList');
const summaryBadge = document.getElementById('hubSummaryBadge');
const toastBanner = document.getElementById('toastBanner');

let catalogState = { categories: [], packages: [], officialApps: [] };
let activeCategory = 'all';
let isPreview = false;
let closeManagedView = null;
let deviceManagerUiVersion = null;

async function openManagedPlugin(pkg) {
  const pluginUrl = pkg.entryUrl.split('#')[0];
  try {
    const response = await fetch(pluginUrl, { credentials: 'same-origin', cache: 'no-store' });
    if (!response.ok) throw new Error('无法打开插件');
    const page = new DOMParser().parseFromString(await response.text(), 'text/html');
    const basePath = page.querySelector('meta[name="plugin-base-path"]').content;
    const session = page.querySelector('meta[name="session-token"]').content;
    const csrf = page.querySelector('meta[name="csrf-token"]').content;
    const assetBase = globalThis.__MICRO_APP_PUBLIC_PATH__ || window.location.href;
    const assetVersion = encodeURIComponent(pkg.installedVersion);
    if (!globalThis.DeviceManagerUI || deviceManagerUiVersion !== pkg.installedVersion) {
      await new Promise((resolve, reject) => {
        const script = document.createElement('script');
        script.src = new URL(basePath + '/app.js?v=' + assetVersion, assetBase).href;
        script.onload = resolve;
        script.onerror = () => reject(new Error('无法加载设备管家界面'));
        document.body.append(script);
      });
      deviceManagerUiVersion = pkg.installedVersion;
    }
    const container = document.getElementById('managedPluginView');
    const root = container.shadowRoot || container.attachShadow({ mode: 'open' });
    closeManagedView?.();
    closeManagedView = null;
    root.replaceChildren();
    const styles = document.createElement('link');
    styles.rel = 'stylesheet';
    styles.setAttribute('ignore', 'true');
    styles.href = new URL(basePath + '/styles.css?v=' + assetVersion, assetBase).href;
    root.appendChild(styles);
    root.appendChild(document.importNode(page.querySelector('.dm-shell'), true));
    const market = document.getElementById('marketView');
    const stop = globalThis.DeviceManagerUI.mount(root, {
      basePath, session, csrf,
      onReturn: () => {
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
    showToast(err.message);
  }
}

window.addEventListener('unmount', () => closeManagedView?.());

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
    const resp = await fetch(hubUrl('api/catalog'), {
      credentials: 'same-origin',
      cache: 'no-store',
      headers: { 'X-Hub-Session': sessionToken },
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
    const resp = await fetch(hubUrl(`api/${action}`), {
      method: 'POST',
      credentials: 'same-origin',
      headers: {
        'Content-Type': 'application/json',
        'X-Hub-Session': sessionToken,
        'X-CSRF-Token': csrfToken,
      },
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
