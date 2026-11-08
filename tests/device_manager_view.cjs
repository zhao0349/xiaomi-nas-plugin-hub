const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const timers = new Set();
const listeners = new Set();
const requests = [];
let nextTimer = 0;
const document = {
  hidden: false,
  addEventListener(name, handler) { if (name === 'visibilitychange') listeners.add(handler); },
  removeEventListener(name, handler) { if (name === 'visibilitychange') listeners.delete(handler); },
};
const context = vm.createContext({
  document,
  window: {
    location: Object.freeze({ pathname: '/C:/plugin/10001/pluginhub/index.html' }),
    setInterval() { const id = ++nextTimer; timers.add(id); return id; },
    clearInterval(id) { timers.delete(id); },
  },
  fetch(url, options) { requests.push({ url, options }); return new Promise(() => {}); },
});
vm.runInContext(fs.readFileSync('adapters/devicemanager/ui/app.js', 'utf8'), context);
assert.equal(requests.length, 0, 'loading the component must not mount it into the host document');
function makeRoot() {
  const elements = new Map();
  return {
    querySelector(selector) {
      if (!elements.has(selector)) elements.set(selector, {
        events: {}, addEventListener(name, handler) { this.events[name] = handler; },
      });
      return elements.get(selector);
    },
  };
}
for (let cycle = 0; cycle < 2; cycle++) {
  const root = makeRoot();
  let returned = false;
  const stop = context.DeviceManagerUI.mount(root, {
    basePath: '/plugin/10001/pluginhub/apps/devicemanager', session: 'child-session', csrf: 'child-csrf',
    onReturn() { returned = true; },
  });
  assert.equal(timers.size, 2);
  assert.equal(listeners.size, 1);
  for (const request of requests.slice(-2)) {
    assert.match(request.url, /^\/plugin\/10001\/pluginhub\/apps\/devicemanager\/api\//);
    assert.equal(request.options.headers['X-DeviceManager-Session'], 'child-session');
    assert.equal(request.options.headers['X-Hub-Session'], undefined);
  }
  let prevented = false;
  root.querySelector('#returnToMarket').events.click({ preventDefault() { prevented = true; } });
  assert.equal(prevented && returned, true);
  stop();
  assert.equal(timers.size, 0);
  assert.equal(listeners.size, 0);
}
console.log('Device Manager component mounting, return action and polling cleanup passed');

function element(tagName) {
  return {
    tagName: tagName.toUpperCase(), children: [], events: {}, attributes: {},
    setAttribute(name, value) { this.attributes[name] = value; },
    append(...items) { this.children.push(...items); },
    addEventListener(name, handler) { this.events[name] = handler; },
  };
}
const hubContext = vm.createContext({
  document: {
    createElement: element,
    querySelector() { return { content: '/plugin/10001/pluginhub' }; },
    getElementById() { return element('div'); },
  },
  window: { location: Object.freeze({ pathname: '/C:/plugin/10001/pluginhub/index.html' }), addEventListener() {} },
  HubNavigation: require('../hub/web/navigation.js'),
  fetch() { return new Promise(() => {}); },
});
vm.runInContext(fs.readFileSync('hub/web/app.js', 'utf8'), hubContext);
const card = hubContext.createPluginCard({ installedVersion: '1.0.0-hub.4', entryUrl: '/plugin/10001/pluginhub/apps/devicemanager/index.html#/' });
function findOpen(node) {
  if (node.textContent === '打开插件') return node;
  for (const child of node.children || []) { const found = findOpen(child); if (found) return found; }
}
const open = findOpen(card);
assert.equal(open.tagName, 'BUTTON', 'Electron intercepts anchors before their click handlers');
assert.equal(open.href, undefined);
console.log('Plugin opening uses a button and cannot trigger host anchor navigation');

async function verifyContainedOpening() {
  const shadow = Object.assign(makeRoot(), {
    children: [],
    append() { throw new TypeError('Illegal invocation'); },
    appendChild(node) { this.children.push(node); return node; },
    replaceChildren() { this.children = []; },
  });
  const market = { hidden: false };
  const container = { hidden: true, shadowRoot: null, attachShadow() { this.shadowRoot = shadow; return shadow; } };
  let scriptsLoaded = 0;
  hubContext.URL = URL;
  hubContext.__MICRO_APP_PUBLIC_PATH__ = 'https://127.0.0.1:12345/plugin/10001/pluginhub/';
  hubContext.DeviceManagerUI = context.DeviceManagerUI;
  hubContext.DOMParser = class {
    parseFromString() {
      return { querySelector(selector) {
        if (selector === '.dm-shell') return element('div');
        const name = selector.match(/name="([^"]+)"/)[1];
        return { content: { 'plugin-base-path': '/plugin/10001/pluginhub/apps/devicemanager', 'session-token': 'child-session', 'csrf-token': 'child-csrf' }[name] };
      } };
    }
  };
  hubContext.document.getElementById = id => id === 'marketView' ? market : container;
  hubContext.document.importNode = node => node;
  hubContext.document.body = { append(script) {
    assert.match(script.src, /^https:\/\/127\.0\.0\.1:12345\/plugin\/10001\/pluginhub\/apps\/devicemanager\/app\.js\?v=/);
    scriptsLoaded++;
    queueMicrotask(() => script.onload());
  } };
  hubContext.fetch = async () => ({ ok: true, text: async () => '<html></html>' });
  const errors = [];
  hubContext.showToast = message => errors.push(message);
  for (const outcome of ['error', 'load', 'load']) {
    const opening = open.events.click({ preventDefault() {} });
    assert.equal(open.disabled, true);
    assert.equal(open.textContent, '正在打开…');
    // Complete the fixture's HTML/script microtasks, but leave CSS loading pending.
    await new Promise(setImmediate);
    assert.equal(market.hidden, false, 'the market remains visible while CSS loads');
    assert.equal(container.hidden, true, 'the unstyled plugin must never be shown');
    assert.equal(shadow.children.length, 1, 'only the pending stylesheet is attached');
    assert.equal(timers.size, 0, 'polling starts only after CSS is ready');
    assert.equal(listeners.size, 0);
    const styles = shadow.children[0];
    assert.equal(styles.attributes.ignore, 'true', 'Shadow DOM styles must bypass host CSS selector rewriting');
    styles['on' + outcome]();
    await opening;
    assert.equal(open.disabled, false);
    assert.equal(open.textContent, '打开插件');
    if (outcome === 'error') {
      assert.deepEqual(errors, ['无法加载设备管家样式，请重试']);
      assert.equal(market.hidden, false);
      assert.equal(container.hidden, true);
      assert.equal(timers.size, 0);
      assert.equal(listeners.size, 0);
      continue;
    }
    assert.equal(market.hidden, true);
    assert.equal(container.hidden, false);
    assert.equal(shadow.children.length, 2);
    assert.equal(timers.size, 2);
    shadow.querySelector('#returnToMarket').events.click({ preventDefault() {} });
    assert.equal(market.hidden, false);
    assert.equal(container.hidden, true);
    assert.equal(shadow.children.length, 0);
    assert.equal(timers.size, 0);
    assert.equal(listeners.size, 0);
  }
  assert.equal(scriptsLoaded, 1);
  console.log('Full contained opening and return work with the Electron ShadowRoot append limitation');
  console.log('Delayed CSS stays hidden; CSS failure preserves the market and allows a successful retry');
}
verifyContainedOpening().catch(error => { console.error(error); process.exitCode = 1; });
