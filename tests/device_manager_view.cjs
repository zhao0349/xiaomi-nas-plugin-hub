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
    tagName: tagName.toUpperCase(), children: [], events: {},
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
const card = hubContext.createPluginCard({ installedVersion: '1.0.0-hub.3', entryUrl: '/plugin/10001/pluginhub/apps/devicemanager/index.html#/' });
function findOpen(node) {
  if (node.textContent === '打开插件') return node;
  for (const child of node.children || []) { const found = findOpen(child); if (found) return found; }
}
const open = findOpen(card);
assert.equal(open.tagName, 'BUTTON', 'Electron intercepts anchors before their click handlers');
assert.equal(open.href, undefined);
console.log('Plugin opening uses a button and cannot trigger host anchor navigation');
