const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function makeElement(tagName) {
  const classes = new Set();
  return {
    tagName: tagName.toUpperCase(),
    style: { removeProperty(name) { delete this[name]; } },
    classList: { add(c) { classes.add(c); }, contains(c) { return classes.has(c); } },
    children: [],
    events: {},
    attributes: {},
    setAttribute(name, value) { this.attributes[name] = String(value); },
    append(...items) { this.children.push(...items); },
    addEventListener(name, handler) { this.events[name] = handler; },
  };
}

function makeShadowHost(containerAttrs = {}) {
  const shadow = {
    children: [],
    append() { throw new TypeError('Illegal invocation'); },
    appendChild(node) { this.children.push(node); return node; },
    replaceChildren() { this.children = []; },
    querySelector() { return null; },
  };
  const attrs = { ...containerAttrs };
  const container = {
    hidden: true,
    shadowRoot: null,
    attrs,
    setAttribute(k, v) { this.attrs[k] = String(v); },
    removeAttribute(k) { delete this.attrs[k]; },
    attachShadow() { this.shadowRoot = shadow; return shadow; },
  };
  return { shadow, container };
}

const nav = require('../hub/web/navigation.js');
const hubAppSource = fs.readFileSync('hub/web/app.js', 'utf8');

// 1. hub/web/app.js must stay plugin-agnostic (no hardcoded devicemanager fallback)
assert.equal(hubAppSource.includes('devicemanager'), false, 'hub/web/app.js must not hardcode devicemanager');
assert.equal(hubAppSource.includes('DeviceManagerUI'), false, 'hub/web/app.js must not reference DeviceManagerUI');
assert.equal(hubAppSource.includes('.dm-shell'), false, 'hub/web/app.js must not hardcode .dm-shell');

// 2. Navigation helper: Windows /C: drive prefix normalization and traversal/scheme blocking
assert.equal(nav.basePrefix('/C:/plugin/10001/pluginhub/index.html', '/C:/plugin/10001/pluginhub/'), '/plugin/10001/pluginhub');
assert.equal(nav.basePrefix('/C:/index.html', '__COMMUNITY_BASE_PATH__'), '');
assert.equal(nav.resourceUrl('/C:/plugin/10001/pluginhub/', 'api/catalog'), '/plugin/10001/pluginhub/api/catalog');
assert.equal(nav.resourceUrl('', 'api/catalog'), './api/catalog');
assert.throws(() => nav.resourceUrl('javascript:alert(1)', 'api/catalog'), /Invalid Hub base prefix/);
assert.throws(() => nav.resourceUrl('https://evil.example/x', 'api/catalog'), /Invalid Hub base prefix/);
assert.throws(() => nav.resourceUrl('/plugin/10001/pluginhub', '../secret'), /Invalid Hub resource path/);
assert.throws(() => nav.resourceUrl('/plugin/10001/pluginhub', 'catalog/%2e%2e/secret'), /Invalid Hub resource path/);
assert.throws(() => nav.resourceUrl('/plugin/10001/pluginhub', 'https://evil.example/x'), /Invalid Hub resource path/);

async function verifyHubBridge() {
  // 3. createPluginCard opens plugins with a <button>, and resolveSafePluginUrl rejects /api/
  const basicMarket = { hidden: false };
  const { shadow: s1, container: c1 } = makeShadowHost();
  const basicCtx = vm.createContext({
    URL,
    HubNavigation: nav,
    document: {
      createElement: makeElement,
      querySelector() { return { content: '/plugin/10001/pluginhub' }; },
      getElementById(id) { return id === 'marketView' ? basicMarket : id === 'managedPluginView' ? c1 : makeElement('div'); },
    },
    window: { location: Object.freeze({ pathname: '/C:/plugin/10001/pluginhub/index.html' }), addEventListener() {} },
    fetch() { return new Promise(() => {}); },
  });
  vm.runInContext(hubAppSource, basicCtx);
  const card = basicCtx.createPluginCard({ installedVersion: '1.0.0', entryUrl: '/plugin/10001/pluginhub/apps/demo/index.html#/' });
  const findOpen = (node) => {
    if (node.textContent === '打开插件') return node;
    for (const child of node.children || []) { const hit = findOpen(child); if (hit) return hit; }
  };
  const openBtn = findOpen(card);
  assert.equal(openBtn.tagName, 'BUTTON');
  assert.equal(openBtn.href, undefined);
  assert.equal(
    basicCtx.resolveSafePluginUrl('/plugin/10001/pluginhub/apps/demo/index.html#/'),
    '/plugin/10001/pluginhub/apps/demo/index.html#/',
  );
  assert.equal(basicCtx.resolveSafePluginUrl('/api/catalog'), null);

  const rootHub = vm.createContext({
    document: { querySelector() { return null; }, getElementById() { return null; } },
    window: { location: { pathname: '/', href: 'https://nas.test/' }, addEventListener() {} },
    HubNavigation: nav,
    URL,
  });
  vm.runInContext(hubAppSource, rootHub);
  assert.equal(rootHub.resolveSafePluginUrl('/apps/webdav/index.html#/'), '/apps/webdav/index.html#/');
  assert.equal(rootHub.resolveSafePluginUrl('/api/catalog'), null);

  // 4. Module-based inline Shadow DOM opening syncs dark theme, skips app.js, and cleans up on return / window unmount
  const loadedScriptUrls = [];
  let scriptRevision = '';
  let styleRevision = '';
  let mountedScript = '';
  let unmountCount = 0;
  let capturedReturn = null;
  let capturedWindowUnmount = null;
  const themeMarket = { hidden: false };
  const { shadow: modShadow, container: modContainer } = makeShadowHost();
  const modCtx = vm.createContext({
    URL,
    HubNavigation: nav,
    __MICRO_APP_PUBLIC_PATH__: 'https://127.0.0.1:12345/plugin/10001/pluginhub/',
    document: {
      documentElement: { attrs: { 'data-theme': 'dark', 'data-theme-mode': 'dark' }, getAttribute(k) { return this.attrs[k] || null; } },
      createElement: makeElement,
      importNode: (node) => node,
      body: {
        append(script) {
          loadedScriptUrls.push(script.src);
          modCtx.XiaomiNasPluginUI = {
            mockinline: {
              mount(_root, ctx) {
                mountedScript = script.src;
                capturedReturn = ctx.onReturn;
                return () => { unmountCount += 1; };
              },
            },
          };
          queueMicrotask(() => script.onload());
        },
      },
      querySelector(sel) {
        if (String(sel).includes('hub-ui-engine')) return { content: 'react-hyperglass' };
        return { content: '/plugin/10001/pluginhub' };
      },
      getElementById(id) { return id === 'marketView' ? themeMarket : id === 'managedPluginView' ? modContainer : makeElement('div'); },
    },
    window: {
      location: Object.freeze({ pathname: '/plugin/10001/pluginhub/index.html' }),
      addEventListener(ev, fn) { if (ev === 'unmount') capturedWindowUnmount = fn; },
    },
    DOMParser: class {
      parseFromString(html) {
        if (html === 'standalone') return { querySelector() { return null; } };
        return {
          querySelector(sel) {
            if (sel === '.mock-shell') return makeElement('div');
            if (sel === 'link[rel="stylesheet"][href]') return { getAttribute: () => './styles.css' + styleRevision };
            const name = (sel.match(/name="([^"]+)"/) || [])[1];
            return {
              content: {
                'plugin-base-path': '/plugin/10001/pluginhub/apps/mockinline',
                'plugin-shell-selector': '.mock-shell',
                'session-token': 's',
                'csrf-token': 'c',
              }[name],
            };
          },
          querySelectorAll() { return [{ getAttribute: () => './assets/mockinline.js' + scriptRevision }]; },
        };
      }
    },
    fetch: async (url) => ({ ok: true, text: async () => (String(url).includes('/pcbackup/') ? 'standalone' : 'inline') }),
  });
  vm.runInContext(hubAppSource, modCtx);
  const toasts = [];
  modCtx.showToast = (m) => toasts.push(m);

  await modCtx.openManagedPlugin({ id: 'bad', name: 'Bad', entryUrl: 'https://evil.example/plugin/10001/bad/' });
  assert.equal(toasts[0], '插件入口地址不合法');

  await modCtx.openManagedPlugin({ id: 'mockinline', name: 'Mock', installedVersion: '1.0.0', entryUrl: '/plugin/10001/pluginhub/apps/mockinline/index.html#/' });
  assert.equal(loadedScriptUrls.length, 1);
  assert.match(loadedScriptUrls[0], /assets\/mockinline\.js\?v=1\.0\.0$/);
  assert.equal(modShadow.children[0].attributes.ignore, 'true');
  assert.equal(modContainer.attrs['data-theme'], 'dark');
  assert.equal(modContainer.attrs['data-theme-mode'], 'dark');
  assert.equal(modContainer.hidden, false);
  capturedReturn();
  assert.equal(unmountCount, 1);
  assert.equal(modContainer.attrs['data-theme'], undefined);
  assert.equal(modContainer.hidden, true);

  // Switching standalone iframe <-> inline version upgrade works without clobbering openPluginSeq
  modShadow.children = [];
  await modCtx.openManagedPlugin({ id: 'pcbackup', name: 'PC', installedVersion: '1.0.0', entryUrl: '/plugin/10001/pcbackup/index.html#/' });
  const frameEl = modShadow.children[1].children[1];
  assert.equal(frameEl.tagName, 'IFRAME');
  assert.equal(frameEl.attributes.sandbox, 'allow-scripts allow-same-origin allow-forms allow-downloads');
  assert.equal(frameEl.src, 'https://127.0.0.1:12345/plugin/10001/pcbackup/index.html#/');

  loadedScriptUrls.length = 0;
  modShadow.children = [];
  await modCtx.openManagedPlugin({ id: 'mockinline', name: 'Mock', installedVersion: '2.0.0', entryUrl: '/plugin/10001/pluginhub/apps/mockinline/index.html#/' });
  assert.match(loadedScriptUrls[0], /assets\/mockinline\.js\?v=2\.0\.0$/);
  capturedWindowUnmount();
  assert.equal(unmountCount, 2);
  assert.equal(modContainer.hidden, true);

  // The host can stay open while a plugin is rebuilt or rolled back.
  const sameVersion = { id: 'mockinline', installedVersion: '2.0.0', entryUrl: '/plugin/10001/pluginhub/apps/mockinline/index.html#/' };
  for (const rev of ['aaaa', 'bbbb', 'aaaa']) {
    scriptRevision = '?v=' + rev;
    styleRevision = '?v=' + rev + '99';
    await modCtx.openManagedPlugin(sameVersion);
    assert.ok(mountedScript.endsWith('mockinline.js' + scriptRevision));
    assert.ok(modShadow.children[0].href.endsWith('/styles.css' + styleRevision));
    capturedReturn();
  }
  assert.equal(loadedScriptUrls.length, 3, 'each distinct module URL loads once');

  const fastFetch = modCtx.fetch;
  let finishFirst;
  let started;
  const readingFirst = new Promise(resolve => { started = resolve; });
  modCtx.fetch = async () => ({
    ok: true,
    text: () => new Promise(resolve => { finishFirst = resolve; started(); }),
  });
  const slowOpen = modCtx.openManagedPlugin(sameVersion);
  await readingFirst;
  modCtx.fetch = fastFetch;
  await modCtx.openManagedPlugin(sameVersion);
  const activeShell = modShadow.children[1];
  finishFirst('inline');
  await slowOpen;
  assert.ok(activeShell && modShadow.children[1] === activeShell, 'late HTML must leave the newer view mounted');
  capturedReturn();

  // 5. Dynamic meta token reads & X-Hub-Session isolation (never sent to standalone plugin routes)
  const metaTokens = { 'plugin-base-path': '/plugin/10001/pluginhub', 'session-token': '', 'csrf-token': '' };
  const hubCalls = [];
  const dynCtx = vm.createContext({
    URL,
    HubNavigation: nav,
    document: {
      createElement: makeElement,
      querySelector(sel) {
        const m = String(sel).match(/name="([^"]+)"/);
        return m ? { content: metaTokens[m[1]] || '' } : null;
      },
      getElementById() { return makeElement('div'); },
    },
    window: { location: Object.freeze({ pathname: '/C:/plugin/10001/pluginhub/index.html' }), addEventListener() {}, setTimeout() { return 1; }, clearTimeout() {} },
    DOMParser: class { parseFromString() { return { querySelector() { return null; } }; } },
    fetch(url, options) {
      hubCalls.push({ url, options });
      return Promise.resolve({ ok: true, json: async () => ({ ok: true, catalog: { categories: [], packages: [], officialApps: [] } }), text: async () => '<html></html>' });
    },
  });
  vm.runInContext(hubAppSource, dynCtx);
  metaTokens['session-token'] = 'fresh-hub-sess';
  metaTokens['csrf-token'] = 'fresh-hub-csrf';
  await dynCtx.refreshCatalog();
  assert.equal(hubCalls[hubCalls.length - 1].options.headers['X-Hub-Session'], 'fresh-hub-sess');
  await dynCtx.runMutation('install', { id: 'dockerctl', name: 'Docker' }, { disabled: false, textContent: '安装' });
  const mutCall = hubCalls.find((c) => c.url.endsWith('/api/install'));
  assert.equal(mutCall.options.headers['X-CSRF-Token'], 'fresh-hub-csrf');

  await dynCtx.openManagedPlugin({ id: 'pcbackup', name: 'PC', installedVersion: '1.0', entryUrl: '/plugin/10001/pcbackup/index.html#/' });
  assert.equal(hubCalls[hubCalls.length - 1].options.headers, undefined);
  await dynCtx.openManagedPlugin({ id: 'devicemanager', name: 'DM', installedVersion: '1.0', entryUrl: '/plugin/10001/pluginhub/apps/devicemanager/index.html#/' });
  assert.equal(hubCalls[hubCalls.length - 1].options.headers['X-Hub-Session'], 'fresh-hub-sess');

  // 6. 3-way hostChannel switch: desktop_micro_app (cross-realm rawWindow + assetBase), mobile_app_webview (iframe), lan_browser (top-level assign)
  assert.equal(nav.hostChannel({ location: { pathname: '/plugin/10001/pluginhub/' }, __MICRO_APP_ENVIRONMENT__: true }), 'desktop_micro_app');
  assert.equal(nav.hostChannel({ location: { pathname: '/plugin/10001/pluginhub/' } }), 'mobile_app_webview');
  assert.equal(nav.hostChannel({ location: { pathname: '/' } }), 'lan_browser');

  const desktopCalls = [];
  const catalog = { ...makeElement('div'), contains: () => false };
  const viewport = { ...makeElement('div'), querySelector: () => catalog, appendChild(el) { this.plugin = el; } };
  const desktopMarket = { hidden: false, querySelector: () => viewport, after() { delete viewport.plugin; } };
  const { shadow: deskShadow, container: deskContainer } = makeShadowHost();
  deskContainer.style = makeElement('div').style;
  const deskCtx = vm.createContext({
    URL,
    HubNavigation: nav,
    __MICRO_APP_ENVIRONMENT__: true,
    __MICRO_APP_PUBLIC_PATH__: 'https://127.0.0.1:24443/plugin/10001/pluginhub/',
    document: {
      documentElement: { getAttribute() { return 'light'; } },
      body: { append(el) { if (el.onload) el.onload(); }, appendChild(el) { if (el.onload) el.onload(); return el; } },
      createElement: makeElement,
      importNode: (n) => n,
      querySelector(sel) {
        if (String(sel).includes('plugin-base-path')) return { content: '/plugin/10001/pluginhub' };
        if (String(sel).includes('hub-ui-engine')) return { content: 'react-hyperglass' };
        return null;
      },
      getElementById(id) { return id === 'marketView' ? desktopMarket : id === 'managedPluginView' ? deskContainer : makeElement('div'); },
    },
    window: {
      location: Object.freeze({ pathname: '/C:/plugin/10001/pluginhub/index.html', protocol: 'file:' }),
      rawWindow: { XiaomiNasPluginUI: { dockerctl: { mount(_r, ctx) { desktopCalls.push(ctx); return () => {}; } } } },
      addEventListener() {},
    },
    DOMParser: class {
      parseFromString() {
        return {
          querySelector(sel) {
            if (sel === '[data-workbench-root]') return makeElement('div');
            const name = (sel.match(/name="([^"]+)"/) || [])[1];
            return {
              content: {
                'plugin-base-path': '/plugin/10001/pluginhub/apps/dockerctl',
                'plugin-market-path': '/plugin/10001/pluginhub/',
                'plugin-inline-selector': '[data-workbench-root]',
                'session-token': 'docker-sess',
                'csrf-token': 'docker-csrf',
              }[name],
            };
          },
          querySelectorAll() { return [{ getAttribute: () => './assets/dockerctl.js' }]; },
        };
      }
    },
    fetch: async () => ({ ok: true, text: async () => '<html></html>' }),
  });
  vm.runInContext(hubAppSource, deskCtx);
  await deskCtx.openManagedPlugin({ id: 'dockerctl', name: 'Docker', installedVersion: '1.0.0', entryUrl: '/plugin/10001/pluginhub/apps/dockerctl/index.html#/' });
  assert.equal(desktopCalls.length, 1);
  assert.equal(desktopCalls[0].assetBase, 'https://127.0.0.1:24443/plugin/10001/pluginhub/');
  assert.equal(desktopCalls[0].basePath, '/plugin/10001/pluginhub/apps/dockerctl');
  assert.equal(deskShadow.children[0].attributes.ignore, 'true');
  assert.equal(viewport.plugin, deskContainer);
  assert.equal(desktopMarket.hidden, false);
  assert.equal(catalog.inert, true);
  desktopCalls[0].onReturn();
  assert.equal(viewport.plugin, undefined);
  assert.equal(catalog.inert, false);
  assert.equal(deskContainer.hidden, true);

  const lanAssigned = [];
  const lanCtx = vm.createContext({
    URL,
    HubNavigation: nav,
    document: { querySelector() { return null; }, getElementById() { return null; } },
    window: { location: Object.freeze({ pathname: '/', href: 'https://nas.local:18443/', assign(u) { lanAssigned.push(u); } }), addEventListener() {} },
  });
  vm.runInContext(hubAppSource, lanCtx);
  await lanCtx.openManagedPlugin({ id: 'dockerctl', name: 'Docker', installedVersion: '1.0.0', entryUrl: '/apps/dockerctl/index.html#/' });
  assert.deepEqual(lanAssigned, ['https://nas.local:18443/apps/dockerctl/index.html#/']);

  // 7. Backward-compatible HTML contract: current & legacy engine meta tags hide redundant iframe topbar
  // and legacy [data-m5c-workbench-root] still mounts inline in desktop Shadow DOM.
  for (const engineMeta of ['plugin-ui-engine', 'm5c-ui-engine']) {
    modShadow.children = [];
    await modCtx.openManagedPlugin({ id: 'pcbackup', name: 'PC', installedVersion: '1.0.0', entryUrl: '/plugin/10001/pcbackup/index.html#/' });
    const wrapper = modShadow.children[1];
    const bar = wrapper.children[0];
    const frame = wrapper.children[1];
    frame.contentDocument = {
      documentElement: makeElement('html'),
      querySelector(sel) {
        return sel === `meta[name="${engineMeta}"][content="react-hyperglass"]` ? { content: 'react-hyperglass' } : null;
      },
      addEventListener() {},
    };
    frame.events.load();
    assert.equal(bar.hidden, true, engineMeta);
    assert.equal(wrapper.classList.contains('has-embedded-topbar'), true, engineMeta);
  }
  deskCtx.DOMParser = class {
    parseFromString() {
      return {
        querySelector(sel) {
          if (sel === '[data-m5c-workbench-root]') return makeElement('div');
          const name = (sel.match(/name="([^"]+)"/) || [])[1];
          return {
            content: {
              'plugin-base-path': '/plugin/10001/pluginhub/apps/dockerctl',
              'plugin-market-path': '/plugin/10001/pluginhub/',
              'plugin-inline-selector': '[data-m5c-workbench-root]',
              'session-token': 'docker-sess',
              'csrf-token': 'docker-csrf',
            }[name],
          };
        },
        querySelectorAll() { return [{ getAttribute: () => './assets/dockerctl.js' }]; },
      };
    }
  };
  await deskCtx.openManagedPlugin({ id: 'dockerctl', name: 'Docker', installedVersion: '1.0.0', entryUrl: '/plugin/10001/pluginhub/apps/dockerctl/index.html#/' });
  assert.equal(desktopCalls.length, 2, 'legacy [data-m5c-workbench-root] must still mount inline');
  desktopCalls[1].onReturn();

  console.log('Hub bridge & navigation checks passed');
}

verifyHubBridge().catch((error) => { console.error(error); process.exitCode = 1; });
