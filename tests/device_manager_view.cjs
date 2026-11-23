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
        style: {}, events: {}, addEventListener(name, handler) { this.events[name] = handler; },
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
  hubContext.XiaomiNasPluginUI = context.XiaomiNasPluginUI;
  hubContext.DOMParser = class {
    parseFromString() {
      return { querySelector(selector) {
        if (selector === '.dm-shell') return element('div');
        const name = selector.match(/name="([^"]+)"/)[1];
        return { content: { 'plugin-base-path': '/plugin/10001/pluginhub/apps/devicemanager', 'plugin-shell-selector': '.dm-shell', 'session-token': 'child-session', 'csrf-token': 'child-csrf' }[name] };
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
  hubContext.showToast = message => { throw new Error(message); };
  for (let cycle = 0; cycle < 2; cycle++) {
    await hubContext.openManagedPlugin({ installedVersion: '1.0.0-hub.4', entryUrl: '/plugin/10001/pluginhub/apps/devicemanager/index.html#/' });
    assert.equal(market.hidden, true);
    assert.equal(container.hidden, false);
    assert.equal(shadow.children.length, 2);
    assert.equal(shadow.children[0].attributes.ignore, 'true', 'Shadow DOM styles must bypass host CSS selector rewriting');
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

  // Verify slow-poll backpressure, GET<->POST UPS interleaving, timer.active=false, and partial UCI states
  const timerCallbacks = new Map();
  let customFetch = () => new Promise(() => {});
  const interleaveContext = vm.createContext({
    document: {
      hidden: false,
      addEventListener() {},
      removeEventListener() {},
    },
    window: {
      location: Object.freeze({ pathname: '/plugin/10001/devicemanager/index.html' }),
      setInterval(fn, ms) {
        const id = ++nextTimer;
        timerCallbacks.set(id, { fn, ms });
        return id;
      },
      clearInterval(id) {
        timerCallbacks.delete(id);
      },
    },
    fetch(url, options) {
      return customFetch(url, options);
    },
  });
  vm.runInContext(fs.readFileSync('adapters/devicemanager/ui/app.js', 'utf8'), interleaveContext);

  const liveResolvers = [];
  let postResolver = null;
  const fetchLog = [];
  customFetch = (url, options) => {
    fetchLog.push({ url, method: (options && options.method) || 'GET' });
    if (url.endsWith('/api/ups/policy')) {
      return new Promise(resolve => {
        postResolver = resolve;
      });
    }
    if (url.endsWith('/api/live')) {
      return new Promise(resolve => {
        liveResolvers.push(resolve);
      });
    }
    return new Promise(() => {});
  };

  const uiRoot = makeRoot();
  const stopUi = interleaveContext.DeviceManagerUI.mount(uiRoot, {
    basePath: '/plugin/10001/devicemanager',
    session: 'sess-1',
    csrf: 'csrf-1',
  });

  // Initial mount fires 1 live GET and 1 details GET
  assert.equal(liveResolvers.length, 1);
  const liveInterval = [...timerCallbacks.values()].find(t => t.ms === 2000);
  // Firing the 2s interval while live GET #1 is still in flight must NOT issue overlapping live GET
  liveInterval.fn();
  assert.equal(liveResolvers.length, 1, 'in-flight backpressure must prevent overlapping 2s live GETs');

  // Trigger UPS policy POST while GET #1 is still in flight
  uiRoot.querySelector('#upsPolicyToggle').events.change({ target: { checked: true } });
  assert.notEqual(postResolver, null);

  // Resolve POST with state=UPS, policyEnabled=true, timer.active=false (snapshot before next tick)
  postResolver({
    status: 200,
    json: async () => ({
      ok: true,
      ups: {
        available: true,
        state: 'UPS',
        health: 'HEALTH',
        policyEnabled: true,
        shutdownAfterSec: 300,
        timer: { active: false, elapsedSec: 0, remainingSec: null },
      },
    }),
  });
  await new Promise(r => setImmediate(r));
  assert.equal(uiRoot.querySelector('#upsPolicyToggle').checked, true);
  assert.equal(
    uiRoot.querySelector('#upsCountdown').textContent,
    '已开启保护（等待后端确认启动计时）'
  );

  // Now resolve stale GET #1 (issued before POST) with policyEnabled=false and partial UCI state=null, health=HEALTH
  liveResolvers[0]({
    status: 200,
    json: async () => ({
      ok: true,
      updatedAt: '12:00:00',
      cpu: {},
      memory: {},
      storage: {},
      network: {},
      diskIo: {},
      sensors: {},
      ups: {
        available: true,
        state: null,
        health: 'HEALTH',
        policyEnabled: false,
        shutdownAfterSec: 300,
        timer: { active: false, elapsedSec: 0, remainingSec: null },
      },
    }),
  });
  await new Promise(r => setImmediate(r));
  assert.equal(
    uiRoot.querySelector('#upsPolicyToggle').checked,
    true,
    'stale pre-POST GET must not overwrite POST policyEnabled state'
  );

  // Resolve post-mutation forced GET #2 with partial UCI (state=null, health=HEALTH) to verify non-green badge
  assert.equal(liveResolvers.length, 2);
  liveResolvers[1]({
    status: 200,
    json: async () => ({
      ok: true,
      updatedAt: '12:00:02',
      cpu: {},
      memory: {},
      storage: {},
      network: {},
      diskIo: {},
      sensors: {},
      ups: {
        available: true,
        state: null,
        health: 'HEALTH',
        policyEnabled: true,
        shutdownAfterSec: 300,
        timer: { active: false, elapsedSec: 0, remainingSec: null },
      },
    }),
  });
  await new Promise(r => setImmediate(r));
  assert.equal(uiRoot.querySelector('#upsBadge').textContent, '状态未确认');
  assert.equal(uiRoot.querySelector('#upsBadge').className, 'dm-pill warn');

  // Verify fallback 24h history chart breaks segments across null samples and >180s time gaps
  let detailsResolver = null;
  customFetch = (url) => {
    if (url.endsWith('/api/details')) {
      return new Promise(resolve => {
        detailsResolver = resolve;
      });
    }
    return new Promise(() => {});
  };
  uiRoot.querySelector('#refreshBtn').events.click();
  assert.notEqual(detailsResolver, null);
  const t0 = 1700000000000;
  detailsResolver({
    status: 200,
    json: async () => ({
      ok: true,
      drives: { available: false, items: [] },
      docker: { available: false, containers: [] },
      history: {
        points: [
          { at: t0, cpuPercent: 20 },
          { at: t0 + 60000, cpuPercent: 25 },
          { at: t0 + 120000, cpuPercent: null },
          { at: t0 + 180000, cpuPercent: 50 },
          { at: t0 + 7320000, cpuPercent: 80 },
        ],
      },
    }),
  });
  await new Promise(r => setImmediate(r));
  const chartHtml = uiRoot.querySelector('#historyBox').innerHTML;
  assert.match(chartHtml, /<path /);
  assert.doesNotMatch(chartHtml, /<polyline /);
  const moveCount = (chartHtml.match(/M /g) || []).length;
  assert.equal(moveCount, 3, 'Fallback history chart must break into 3 segments across null and 2h gap');

  stopUi();

  // Verify hung GET timeout recovery in fallback app.js
  const watchdogTimers = new Map();
  const pollTimers = new Map();
  let hungAttempt = 0;
  let abortedCount = 0;
  const timeoutCtx = vm.createContext({
    AbortController,
    document: { hidden: false, addEventListener() {}, removeEventListener() {} },
    window: {
      location: Object.freeze({ pathname: '/plugin/10001/devicemanager/index.html' }),
      setInterval(fn, ms) {
        const id = ++nextTimer;
        pollTimers.set(id, { fn, ms });
        return id;
      },
      clearInterval(id) {
        pollTimers.delete(id);
      },
      setTimeout(fn, ms) {
        const id = ++nextTimer;
        watchdogTimers.set(id, { fn, ms });
        return id;
      },
      clearTimeout(id) {
        watchdogTimers.delete(id);
      },
    },
    fetch(url, options) {
      if (url.endsWith('/api/live')) {
        hungAttempt++;
        if (hungAttempt === 1) {
          return new Promise(() => {
            if (options && options.signal) {
              options.signal.addEventListener('abort', () => {
                abortedCount++;
              });
            }
          });
        }
        return Promise.resolve({
          status: 200,
          json: async () => ({
            ok: true,
            updatedAt: '12:05:00',
            hostname: 'recovered-nas',
            cpu: {},
            memory: {},
            storage: {},
            network: {},
            diskIo: {},
            sensors: {},
            ups: { available: true, state: 'ADAPTER', health: 'HEALTH', policyEnabled: false },
          }),
        });
      }
      return new Promise(() => {});
    },
  });
  vm.runInContext(fs.readFileSync('adapters/devicemanager/ui/app.js', 'utf8'), timeoutCtx);
  const timeoutRoot = makeRoot();
  const stopTimeoutUi = timeoutCtx.DeviceManagerUI.mount(timeoutRoot, {
    basePath: '/plugin/10001/devicemanager',
    session: 'sess-1',
    csrf: 'csrf-1',
    liveTimeoutMs: 5000,
  });
  assert.equal(hungAttempt, 1);
  // Trigger live watchdog timeout (5000ms)
  const liveWatchdog = [...watchdogTimers.values()].find(t => t.ms === 5000);
  liveWatchdog.fn();
  await new Promise(r => setImmediate(r));
  assert.equal(abortedCount, 1, 'Hung live GET must be aborted by timeout watchdog');

  // Next 2s poll interval must automatically recover and succeed
  const livePoll = [...pollTimers.values()].find(t => t.ms === 2000);
  livePoll.fn();
  await new Promise(r => setImmediate(r));
  assert.equal(hungAttempt, 2);
  assert.equal(timeoutRoot.querySelector('#updatedAt').textContent, '更新于 12:05:00');
  assert.equal(timeoutRoot.querySelector('#upsBadge').textContent, '供电正常');
  stopTimeoutUi();

  // Verify single-flight UPS policy guard, disabled toggle lock during reconciliation GET, and POST timeout reconciliation in fallback app.js
  const postWatchdogs = new Map();
  let postCalls = 0;
  let postAborted = 0;
  let liveCallsAfterPostTimeout = 0;
  let serverCommittedPolicy = false;
  let pendingReconcileResolver = null;
  const postBodies = [];
  const policyCtx = vm.createContext({
    AbortController,
    document: { hidden: false, addEventListener() {}, removeEventListener() {} },
    window: {
      location: Object.freeze({ pathname: '/plugin/10001/devicemanager/index.html' }),
      setInterval() { return ++nextTimer; },
      clearInterval() {},
      setTimeout(fn, ms) {
        const id = ++nextTimer;
        postWatchdogs.set(id, { fn, ms });
        return id;
      },
      clearTimeout(id) {
        postWatchdogs.delete(id);
      },
    },
    fetch(url, options) {
      if (url.endsWith('/api/ups/policy') && options && options.method === 'POST') {
        postCalls++;
        const parsed = JSON.parse(options.body);
        postBodies.push(parsed);
        // Server commits policy before network response hangs
        serverCommittedPolicy = parsed.enabled;
        return new Promise(() => {
          if (options.signal) {
            options.signal.addEventListener('abort', () => {
              postAborted++;
            });
          }
        });
      }
      if (url.endsWith('/api/live')) {
        if (postAborted > 0) {
          liveCallsAfterPostTimeout++;
          return new Promise(resolve => {
            pendingReconcileResolver = resolve;
          });
        }
        return Promise.resolve({
          status: 200,
          json: async () => ({
            ok: true,
            updatedAt: '12:09:00',
            hostname: 'reconciled-nas',
            cpu: {},
            memory: {},
            storage: {},
            network: {},
            diskIo: {},
            sensors: {},
            ups: {
              available: true,
              state: 'ADAPTER',
              health: 'HEALTH',
              policyEnabled: serverCommittedPolicy,
              shutdownAfterSec: 300,
            },
          }),
        });
      }
      return Promise.resolve({
        status: 200,
        json: async () => ({ ok: true, drives: { available: false, items: [] }, docker: { available: false, containers: [] }, history: { points: [] } }),
      });
    },
  });
  vm.runInContext(fs.readFileSync('adapters/devicemanager/ui/app.js', 'utf8'), policyCtx);
  const policyRoot = makeRoot();
  const stopPolicyUi = policyCtx.DeviceManagerUI.mount(policyRoot, {
    basePath: '/plugin/10001/devicemanager',
    session: 'sess-1',
    csrf: 'csrf-1',
    policyTimeoutMs: 4000,
  });
  await new Promise(r => setImmediate(r));

  const upsToggleEl = policyRoot.querySelector('#upsPolicyToggle');
  assert.equal(upsToggleEl.checked, false);
  assert.equal(upsToggleEl.disabled, false);

  // 1st click: enable UPS policy (POST hangs after server commits true)
  upsToggleEl.checked = true;
  upsToggleEl.events.change({ target: upsToggleEl });
  assert.equal(postCalls, 1);
  assert.equal(postBodies[0].clientSeq, 1);
  assert.equal(upsToggleEl.disabled, true, 'Toggle must be disabled while POST /api/ups/policy is in flight');

  // Rapid 2nd click while 1st POST is still in flight: must be blocked & reverted to lastRenderedUpsPolicy
  upsToggleEl.checked = false;
  upsToggleEl.events.change({ target: upsToggleEl });
  assert.equal(postCalls, 1, 'Concurrent toggle while upsMutating is true must not send a second POST');

  // Fire the 4000ms policy POST timeout watchdog
  const policyDog = [...postWatchdogs.values()].find(t => t.ms === 4000);
  assert.notEqual(policyDog, undefined, 'Fallback app.js must register a policyTimeoutMs watchdog');
  policyDog.fn();
  await new Promise(r => setImmediate(r));

  assert.equal(postAborted, 1, 'Hung POST /api/ups/policy must be aborted on timeout');
  assert.equal(liveCallsAfterPostTimeout, 1, 'Timeout handler must trigger fetchLive(true) to reconcile state');
  // CRITICAL Round 4 check: While reconciliation GET is still in flight, toggle MUST remain disabled!
  assert.equal(upsToggleEl.disabled, true, 'Toggle must remain disabled until reconciliation GET completes');
  assert.match(policyRoot.querySelector('#upsPolicyState').textContent, /正在向服务端对账/);
  upsToggleEl.checked = false;
  upsToggleEl.events.change({ target: upsToggleEl });
  assert.equal(postCalls, 1, 'Toggling during in-flight reconciliation GET must be blocked');

  // Now resolve the reconciliation GET
  pendingReconcileResolver({
    status: 200,
    json: async () => ({
      ok: true,
      updatedAt: '12:09:10',
      hostname: 'reconciled-nas',
      cpu: {},
      memory: {},
      storage: {},
      network: {},
      diskIo: {},
      sensors: {},
      ups: {
        available: true,
        state: 'ADAPTER',
        health: 'HEALTH',
        policyEnabled: serverCommittedPolicy,
        shutdownAfterSec: 300,
      },
    }),
  });
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));

  assert.equal(upsToggleEl.disabled, false, 'Toggle must be unlocked after reconciliation GET completes');
  assert.equal(postCalls, 1, 'POST must not be auto-retried on timeout');
  assert.equal(upsToggleEl.checked, true, 'Reconciled live snapshot must update toggle to server-committed state');
  assert.match(policyRoot.querySelector('#upsPolicyState').textContent, /已启用/);
  stopPolicyUi();

  // Verify same-session remount in fallback app.js generates distinct clientId so seq=1 after remount is applied
  const serverSeqByClient = new Map();
  let remountServerPolicy = false;
  const remountCtx = vm.createContext({
    AbortController,
    document: {
      hidden: false,
      addEventListener() {},
      removeEventListener() {},
      querySelector(sel) {
        if (sel === 'meta[name="session-token"]') return { getAttribute: () => 'sess-same-cookie' };
        if (sel === 'meta[name="csrf-token"]') return { getAttribute: () => 'csrf-same-cookie' };
        return null;
      },
    },
    window: {
      location: Object.freeze({ pathname: '/plugin/10001/devicemanager/index.html' }),
      setInterval() { return ++nextTimer; },
      clearInterval() {},
      setTimeout() { return ++nextTimer; },
      clearTimeout() {},
    },
    fetch(url, options) {
      if (url.endsWith('/api/ups/policy') && options && options.method === 'POST') {
        const body = JSON.parse(options.body);
        const prevSeq = serverSeqByClient.get(body.clientId) || 0;
        if (body.clientSeq <= prevSeq) {
          return Promise.resolve({
            status: 409,
            json: async () => ({
              ok: false,
              applied: false,
              error: '忽略过期的乱序 UPS 策略请求',
              ups: { available: true, state: 'ADAPTER', health: 'HEALTH', policyEnabled: remountServerPolicy, shutdownAfterSec: 300 },
            }),
          });
        }
        serverSeqByClient.set(body.clientId, body.clientSeq);
        remountServerPolicy = Boolean(body.enabled);
        return Promise.resolve({
          status: 200,
          json: async () => ({
            ok: true,
            applied: true,
            ups: { available: true, state: 'ADAPTER', health: 'HEALTH', policyEnabled: remountServerPolicy, shutdownAfterSec: 300 },
          }),
        });
      }
      if (url.endsWith('/api/live')) {
        return Promise.resolve({
          status: 200,
          json: async () => ({
            ok: true,
            updatedAt: '12:15:00',
            hostname: 'remount-nas',
            cpu: {},
            memory: {},
            storage: {},
            network: {},
            diskIo: {},
            sensors: {},
            ups: { available: true, state: 'ADAPTER', health: 'HEALTH', policyEnabled: remountServerPolicy, shutdownAfterSec: 300 },
          }),
        });
      }
      return Promise.resolve({
        status: 200,
        json: async () => ({ ok: true, drives: { available: false, items: [] }, docker: { available: false, containers: [] }, history: { points: [] } }),
      });
    },
  });
  vm.runInContext(fs.readFileSync('adapters/devicemanager/ui/app.js', 'utf8'), remountCtx);

  // Mount #1 with session 'sess-same-cookie': enable UPS policy (seq=1)
  const remountRoot1 = makeRoot();
  const stopRemount1 = remountCtx.DeviceManagerUI.mount(remountRoot1, {
    basePath: '/plugin/10001/devicemanager',
    session: 'sess-same-cookie',
    csrf: 'csrf-same-cookie',
  });
  await new Promise(r => setImmediate(r));
  const toggle1 = remountRoot1.querySelector('#upsPolicyToggle');
  toggle1.checked = true;
  toggle1.events.change({ target: toggle1 });
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.equal(remountServerPolicy, true);
  assert.equal(toggle1.checked, true);
  stopRemount1();

  // Mount #2 with the SAME session 'sess-same-cookie': disable UPS policy (seq=1 on new mount)
  const remountRoot2 = makeRoot();
  const stopRemount2 = remountCtx.DeviceManagerUI.mount(remountRoot2, {
    basePath: '/plugin/10001/devicemanager',
    session: 'sess-same-cookie',
    csrf: 'csrf-same-cookie',
  });
  await new Promise(r => setImmediate(r));
  const toggle2 = remountRoot2.querySelector('#upsPolicyToggle');
  assert.equal(toggle2.checked, true);
  toggle2.checked = false;
  toggle2.events.change({ target: toggle2 });
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.equal(remountServerPolicy, false, 'Second mount with same session must apply seq=1 disable action');
  assert.equal(toggle2.checked, false);
  assert.match(remountRoot2.querySelector('#upsPolicyState').textContent, /已关闭/);
  assert.equal(serverSeqByClient.size, 2, 'Fallback mount() must generate a unique per-mount clientId');
  stopRemount2();

  // Mount #3 in fallback app.js: pre-seed clientId seq=5 so seq=1 hits HTTP 409 (applied=false)
  serverSeqByClient.set('legacy-stale-client', 5);
  const remountRoot3 = makeRoot();
  const stopRemount3 = remountCtx.DeviceManagerUI.mount(remountRoot3, {
    basePath: '/plugin/10001/devicemanager',
    session: 'sess-same-cookie',
    csrf: 'csrf-same-cookie',
    clientId: 'legacy-stale-client',
  });
  await new Promise(r => setImmediate(r));
  const toggle3 = remountRoot3.querySelector('#upsPolicyToggle');
  assert.equal(toggle3.checked, false);
  toggle3.checked = true;
  toggle3.events.change({ target: toggle3 });
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.equal(remountServerPolicy, false, '409 stale request must not mutate server policy');
  assert.equal(toggle3.checked, false, '409 reconciliation GET must restore toggle to server false');
  assert.match(remountRoot3.querySelector('#upsPolicyState').textContent, /已关闭/);
  stopRemount3();

  // Verify standalone HTML plugin (e.g. pcbackup without plugin-shell-selector or plugin-base-path meta)
  // opens cleanly inside #managedPluginView using CSP-compliant external stylesheet + sandboxed iframe
  const hubAppSource = fs.readFileSync('hub/web/app.js', 'utf8');
  assert.equal(hubAppSource.includes('devicemanager'), false, 'hub/web/app.js must not hardcode devicemanager');
  assert.equal(hubAppSource.includes('DeviceManagerUI'), false, 'hub/web/app.js must not fallback to DeviceManagerUI');
  assert.equal(hubAppSource.includes('.dm-shell'), false, 'hub/web/app.js must not hardcode .dm-shell');

  let adapterMountInvokedOnStandalone = false;
  const origRegistry = hubContext.XiaomiNasPluginUI;
  hubContext.XiaomiNasPluginUI = { pcbackup: { mount() { adapterMountInvokedOnStandalone = true; return () => {}; } } };
  hubContext.DOMParser = class {
    parseFromString() {
      return { querySelector() { return null; } };
    }
  };
  await hubContext.openManagedPlugin({
    id: 'pcbackup',
    name: 'PC 备份',
    installedVersion: '1.6.4-hub.1',
    entryUrl: '/plugin/10001/pcbackup/index.html#/',
  });
  assert.equal(adapterMountInvokedOnStandalone, false, 'Standalone plugin must NOT invoke inline UI adapter');
  assert.equal(market.hidden, true);
  assert.equal(container.hidden, false);
  assert.equal(shadow.children.length, 2, 'Standalone plugin mounts external stylesheet link + wrapper via appendChild');
  const styleLink = shadow.children[0];
  assert.equal(styleLink.tagName, 'LINK', 'Standalone host must load external CSS link to comply with strict style-src self CSP');
  assert.equal(styleLink.rel, 'stylesheet');
  assert.equal(styleLink.attributes.ignore, 'true');
  assert.equal(styleLink.href, 'https://127.0.0.1:12345/plugin/10001/pluginhub/styles.css');
  const hostWrapper = shadow.children[1];
  const headerBar = hostWrapper.children[0];
  const frameEl = hostWrapper.children[1];
  assert.equal(frameEl.tagName, 'IFRAME');
  assert.equal(frameEl.attributes.sandbox, 'allow-scripts allow-same-origin allow-forms allow-downloads');
  assert.equal(frameEl.src, 'https://127.0.0.1:12345/plugin/10001/pcbackup/index.html#/');
  const standaloneReturnBtn = headerBar.children[0];
  assert.equal(standaloneReturnBtn.id, 'returnToMarket');
  assert.equal(standaloneReturnBtn.textContent, '返回插件市场');
  standaloneReturnBtn.events.click({ preventDefault() {} });
  assert.equal(frameEl.src, 'about:blank');
  assert.equal(market.hidden, false);
  assert.equal(container.hidden, true);
  assert.equal(shadow.children.length, 0);
  hubContext.XiaomiNasPluginUI = origRegistry;

  const dmAppSource = fs.readFileSync('adapters/devicemanager/ui/app.js', 'utf8');
  assert.equal(/\bstyle\s*=/.test(dmAppSource), false, 'adapters/devicemanager/ui/app.js must not emit inline style= attributes under style-src self CSP');

  // Verify Windows /C: drive prefix stripping and path traversal rejection in hub/web/navigation.js and fallback adapters/devicemanager/ui/app.js
  const nav = require('../hub/web/navigation.js');
  assert.equal(nav.basePrefix('/C:/plugin/10001/pluginhub/index.html', '/C:/plugin/10001/pluginhub/'), '/plugin/10001/pluginhub');
  assert.equal(nav.basePrefix('/C:/index.html', '__COMMUNITY_BASE_PATH__'), '');
  assert.equal(nav.resourceUrl('/C:/plugin/10001/pluginhub/', 'api/catalog'), '/plugin/10001/pluginhub/api/catalog');
  assert.equal(nav.resourceUrl('', 'api/catalog'), './api/catalog');
  assert.equal(nav.resourceUrl('', ''), './');
  const rootHub = vm.createContext({
    document: { querySelector() { return null; }, getElementById() { return null; } },
    window: { location: { pathname: '/', href: 'https://nas.test/' }, addEventListener() {} },
    HubNavigation: nav, URL,
  });
  vm.runInContext(hubAppSource, rootHub);
  assert.equal(rootHub.resolveSafePluginUrl('/apps/webdav/index.html#/'), '/apps/webdav/index.html#/');
  assert.equal(rootHub.resolveSafePluginUrl('/api/catalog'), null);
  assert.throws(() => nav.resourceUrl('javascript:alert(1)', 'api/catalog'), /Invalid Hub base prefix/);
  assert.throws(() => nav.resourceUrl('https://evil.example/x', 'api/catalog'), /Invalid Hub base prefix/);
  assert.throws(() => nav.resourceUrl('/plugin/10001/pluginhub', '../secret'), /Invalid Hub resource path/);
  assert.throws(() => nav.resourceUrl('/plugin/10001/pluginhub', 'catalog/%2e%2e/secret'), /Invalid Hub resource path/);
  assert.throws(() => nav.resourceUrl('/plugin/10001/pluginhub', 'https://evil.example/x'), /Invalid Hub resource path/);

  // Verify standalone iframe syncs data-theme on #managedPluginView, blocks unsafe entryUrls, and skips redundant app.js when module adapter registers
  const themeDocEl = {
    attrs: { 'data-theme': 'dark', 'data-theme-mode': 'dark' },
    getAttribute(k) { return this.attrs[k] || null; },
  };
  const themedContainer = {
    hidden: true,
    shadowRoot: null,
    attrs: {},
    setAttribute(k, v) { this.attrs[k] = v; },
    removeAttribute(k) { delete this.attrs[k]; },
    attachShadow() { this.shadowRoot = shadow; return shadow; },
  };
  const themedHubCtx = vm.createContext({
    URL,
    document: {
      documentElement: themeDocEl,
      createElement: element,
      querySelector(sel) {
        if (String(sel).includes('hub-ui-engine')) return { content: 'react-hyperglass' };
        return { content: '/plugin/10001/pluginhub' };
      },
      getElementById(id) { return id === 'marketView' ? market : id === 'managedPluginView' ? themedContainer : element('div'); },
    },
    window: { location: Object.freeze({ pathname: '/plugin/10001/pluginhub/index.html' }), addEventListener() {} },
    HubNavigation: nav,
    DOMParser: class { parseFromString() { return { querySelector() { return null; } }; } },
    fetch: async () => ({ ok: true, text: async () => '<html></html>' }),
  });
  themedHubCtx.__MICRO_APP_PUBLIC_PATH__ = 'https://127.0.0.1:12345/plugin/10001/pluginhub/';
  const toastMsgs = [];
  vm.runInContext(hubAppSource, themedHubCtx);
  themedHubCtx.showToast = m => toastMsgs.push(m);
  shadow.children = [];
  await themedHubCtx.openManagedPlugin({ id: 'bad', name: 'Bad', entryUrl: 'https://evil.example/plugin/10001/bad/' });
  assert.equal(toastMsgs[0], '插件入口地址不合法');
  await themedHubCtx.openManagedPlugin({ id: 'pcbackup', name: 'PC', entryUrl: '/C:/plugin/10001/pcbackup/index.html#/' });
  assert.equal(themedContainer.attrs['data-theme'], 'dark');
  assert.equal(themedContainer.attrs['data-theme-mode'], 'dark');
  shadow.children[1].children[0].children[0].events.click({ preventDefault() {} });
  assert.equal(themedContainer.attrs['data-theme'], undefined);

  // Verify module-based inline plugin skips legacy app.js when module registers XiaomiNasPluginUI adapter
  const loadedScriptUrls = [];
  const modContainer = {
    hidden: true,
    shadowRoot: null,
    attachShadow() { return shadow; },
  };
  const modHubCtx = vm.createContext({
    URL,
    document: {
      createElement: element,
      importNode: node => node,
      body: {
        append(script) {
          loadedScriptUrls.push(script.src);
          modHubCtx.XiaomiNasPluginUI = {
            mockinline: { mount() { return () => {}; } },
          };
          queueMicrotask(() => script.onload());
        },
      },
      querySelector(sel) {
        if (String(sel).includes('hub-ui-engine')) return { content: 'react-hyperglass' };
        return { content: '/plugin/10001/pluginhub' };
      },
      getElementById(id) { return id === 'marketView' ? market : id === 'managedPluginView' ? modContainer : element('div'); },
    },
    window: { location: Object.freeze({ pathname: '/plugin/10001/pluginhub/index.html' }), addEventListener() {} },
    HubNavigation: nav,
    DOMParser: class {
      parseFromString(html) {
        if (html === 'standalone') {
          return { querySelector() { return null; } };
        }
        return {
          querySelector(sel) {
            if (sel === '.mock-shell') return element('div');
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
          querySelectorAll() {
            return [{ getAttribute() { return './assets/mockinline.js'; } }];
          },
        };
      }
    },
    fetch: async url => ({ ok: true, text: async () => (String(url).includes('/pcbackup/') ? 'standalone' : 'inline') }),
  });
  modHubCtx.__MICRO_APP_PUBLIC_PATH__ = 'https://127.0.0.1:12345/plugin/10001/pluginhub/';
  vm.runInContext(hubAppSource, modHubCtx);
  modHubCtx.showToast = m => { throw new Error(m); };
  shadow.children = [];
  await modHubCtx.openManagedPlugin({ id: 'mockinline', name: 'Mock', installedVersion: '1.0.0', entryUrl: '/plugin/10001/pluginhub/apps/mockinline/index.html#/' });
  assert.equal(loadedScriptUrls.length, 1);
  assert.match(loadedScriptUrls[0], /assets\/mockinline\.js\?v=1\.0\.0$/);
  // Verify switching directly from a standalone iframe plugin to a module-based inline ShadowRoot plugin does not clobber openPluginSeq
  shadow.children = [];
  await modHubCtx.openManagedPlugin({ id: 'pcbackup', name: 'PC', entryUrl: '/plugin/10001/pcbackup/index.html#/' });
  assert.equal(modContainer.hidden, false);
  assert.equal(shadow.children[1].children[1].tagName, 'IFRAME');
  loadedScriptUrls.length = 0;
  shadow.children = [];
  await modHubCtx.openManagedPlugin({ id: 'mockinline', name: 'Mock', installedVersion: '2.0.0', entryUrl: '/plugin/10001/pluginhub/apps/mockinline/index.html#/' });
  assert.equal(loadedScriptUrls.length, 1);
  assert.match(loadedScriptUrls[0], /assets\/mockinline\.js\?v=2\.0\.0$/);
  assert.equal(modContainer.hidden, false);
  assert.equal(market.hidden, true);
  assert.equal(shadow.children.length, 2);
  shadow.children = [];

  // Verify standalone adapters/devicemanager/ui/app.js hides #returnToMarket without context.onReturn and filters __...__ meta placeholders
  const standaloneDmRoot = makeRoot();
  const stopStandaloneDm = timeoutCtx.DeviceManagerUI.mount(standaloneDmRoot, {
    basePath: '/plugin/10001/devicemanager',
    session: '__SESSION_TOKEN__',
    csrf: '__CSRF_TOKEN__',
  });
  assert.equal(standaloneDmRoot.querySelector('#returnToMarket').hidden, true);
  stopStandaloneDm();

  const winPrefixRequests = [];
  const winPrefixCtx = vm.createContext({
    document: { hidden: false, addEventListener() {}, removeEventListener() {} },
    window: {
      location: Object.freeze({ pathname: '/C:/index.html' }),
      setInterval() { return ++nextTimer; },
      clearInterval() {},
    },
    fetch(url, options) { winPrefixRequests.push({ url, options }); return new Promise(() => {}); },
  });
  vm.runInContext(dmAppSource, winPrefixCtx);
  const winPrefixRoot = makeRoot();
  winPrefixRoot.querySelector = sel =>
    String(sel).indexOf('meta[') === 0 ? null : makeRoot().querySelector(sel);
  const stopWin = winPrefixCtx.DeviceManagerUI.mount(winPrefixRoot, {});
  assert.equal(winPrefixRequests[0].url, '/api/live');
  stopWin();

  // Verify sub-app pathname (/plugin/<uid>/pluginhub/apps/devicemanager/index.html) without meta basePath resolves sub-app API,
  // and fallback adapters/devicemanager/ui/app.js guards non-finite metrics and escapes single quotes.
  const subAppRequests = [];
  const subAppCtx = vm.createContext({
    document: { hidden: false, addEventListener() {}, removeEventListener() {} },
    window: {
      location: Object.freeze({ pathname: '/plugin/10001/pluginhub/apps/devicemanager/index.html' }),
      setInterval() { return ++nextTimer; },
      clearInterval() {},
    },
    fetch(url, options) { subAppRequests.push({ url, options }); return new Promise(() => {}); },
  });
  vm.runInContext(dmAppSource, subAppCtx);
  const subAppRoot = makeRoot();
  subAppRoot.querySelector = sel =>
    String(sel).indexOf('meta[') === 0 ? null : makeRoot().querySelector(sel);
  const stopSubApp = subAppCtx.DeviceManagerUI.mount(subAppRoot, {});
  assert.equal(subAppRequests[0].url, '/plugin/10001/pluginhub/apps/devicemanager/api/live');
  assert.ok(dmAppSource.includes("replace(/'/g, \"&#39;\")"));
  assert.ok(dmAppSource.includes('finiteNumberOrNull'));
  stopSubApp();

  // Verify hub/web/app.js reads updated meta tokens dynamically (not frozen at boot) and isolates Hub token from standalone plugins
  let currentMetaTokens = { 'plugin-base-path': '/plugin/10001/pluginhub', 'session-token': '', 'csrf-token': '' };
  const hubCalls = [];
  const dynHubCtx = vm.createContext({
    document: {
      createElement: element,
      querySelector(sel) {
        const m = String(sel).match(/name="([^"]+)"/);
        return m ? { content: currentMetaTokens[m[1]] || '' } : null;
      },
      getElementById() { return element('div'); },
    },
    window: {
      location: Object.freeze({ pathname: '/C:/plugin/10001/pluginhub/index.html' }),
      addEventListener() {},
      setTimeout() { return 1; },
      clearTimeout() {},
    },
    HubNavigation: nav,
    fetch(url, options) {
      hubCalls.push({ url, options });
      return Promise.resolve({ ok: true, json: async () => ({ ok: true, catalog: { categories: [], packages: [], officialApps: [] } }), text: async () => '<html></html>' });
    },
  });
  vm.runInContext(hubAppSource, dynHubCtx);
  currentMetaTokens['session-token'] = 'fresh-hub-sess-2026';
  currentMetaTokens['csrf-token'] = 'fresh-hub-csrf-2026';
  await dynHubCtx.refreshCatalog();
  assert.equal(hubCalls[hubCalls.length - 1].options.headers['X-Hub-Session'], 'fresh-hub-sess-2026');
  await dynHubCtx.runMutation('install', { id: 'dockerctl', name: 'Docker' }, { disabled: false, textContent: '安装' });
  const mutCall = hubCalls.find(c => c.url.endsWith('/api/install'));
  assert.equal(mutCall.options.headers['X-Hub-Session'], 'fresh-hub-sess-2026');
  assert.equal(mutCall.options.headers['X-CSRF-Token'], 'fresh-hub-csrf-2026');

  // Verify openManagedPlugin sends X-Hub-Session ONLY to Hub-scoped /pluginhub/ routes, never to standalone plugin routes
  dynHubCtx.DOMParser = class { parseFromString() { return { querySelector() { return null; } }; } };
  await dynHubCtx.openManagedPlugin({ id: 'pcbackup', name: 'PC', installedVersion: '1.0', entryUrl: '/plugin/10001/pcbackup/index.html#/' });
  const standaloneFetch = hubCalls[hubCalls.length - 1];
  assert.equal(standaloneFetch.url, '/plugin/10001/pcbackup/index.html');
  assert.equal(standaloneFetch.options.headers, undefined);
  await dynHubCtx.openManagedPlugin({ id: 'devicemanager', name: 'DM', installedVersion: '1.0', entryUrl: '/plugin/10001/pluginhub/apps/devicemanager/index.html#/' });
  const hubChildFetch = hubCalls[hubCalls.length - 1];
  assert.equal(hubChildFetch.options.headers['X-Hub-Session'], 'fresh-hub-sess-2026');


  // Verify inline ShadowRoot plugin mount syncs data-theme / data-theme-mode onto container and cleans up on return & unmount
  const inlineThemeDocEl = {
    attrs: { 'data-theme': 'dark', 'data-theme-mode': 'dark' },
    getAttribute(k) { return this.attrs[k] || null; },
  };
  const inlineThemeContainer = {
    hidden: true,
    shadowRoot: null,
    attrs: {},
    setAttribute(k, v) { this.attrs[k] = String(v); },
    removeAttribute(k) { delete this.attrs[k]; },
    attachShadow() { this.shadowRoot = shadow; return shadow; },
  };
  let inlineUnmountCount = 0;
  let capturedReturn = null;
  let capturedWindowUnmount = null;
  const inlineThemeHubCtx = vm.createContext({
    URL,
    document: {
      documentElement: inlineThemeDocEl,
      createElement: element,
      importNode: node => node,
      body: {
        append(script) {
          inlineThemeHubCtx.XiaomiNasPluginUI = {
            themedinline: {
              mount(_root, ctx) {
                capturedReturn = ctx.onReturn;
                return () => { inlineUnmountCount += 1; };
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
      getElementById(id) {
        return id === 'marketView' ? market : id === 'managedPluginView' ? inlineThemeContainer : element('div');
      },
    },
    window: {
      location: Object.freeze({ pathname: '/plugin/10001/pluginhub/index.html' }),
      addEventListener(ev, fn) { if (ev === 'unmount') capturedWindowUnmount = fn; },
    },
    HubNavigation: nav,
    DOMParser: class {
      parseFromString() {
        return {
          querySelector(sel) {
            if (sel === '.themed-shell') return element('div');
            const name = (sel.match(/name="([^"]+)"/) || [])[1];
            return {
              content: {
                'plugin-base-path': '/plugin/10001/pluginhub/apps/themedinline',
                'plugin-shell-selector': '.themed-shell',
                'session-token': 's',
                'csrf-token': 'c',
              }[name],
            };
          },
          querySelectorAll() {
            return [{ getAttribute() { return './assets/themedinline.js'; } }];
          },
        };
      }
    },
    fetch: async () => ({ ok: true, text: async () => '<html></html>' }),
  });
  inlineThemeHubCtx.__MICRO_APP_PUBLIC_PATH__ = 'https://127.0.0.1:12345/plugin/10001/pluginhub/';
  vm.runInContext(hubAppSource, inlineThemeHubCtx);
  inlineThemeHubCtx.showToast = m => { throw new Error(m); };
  shadow.children = [];
  await inlineThemeHubCtx.openManagedPlugin({
    id: 'themedinline',
    name: 'ThemedInline',
    installedVersion: '1.0.0',
    entryUrl: '/plugin/10001/pluginhub/apps/themedinline/index.html#/',
  });
  assert.equal(inlineThemeContainer.attrs['data-theme'], 'dark');
  assert.equal(inlineThemeContainer.attrs['data-theme-mode'], 'dark');
  assert.equal(inlineThemeContainer.hidden, false);
  capturedReturn();
  assert.equal(inlineUnmountCount, 1);
  assert.equal(inlineThemeContainer.attrs['data-theme'], undefined);
  assert.equal(inlineThemeContainer.hidden, true);
  // External unmount also cleans up theme & adapter idempotently
  await inlineThemeHubCtx.openManagedPlugin({
    id: 'themedinline',
    name: 'ThemedInline',
    installedVersion: '1.0.0',
    entryUrl: '/plugin/10001/pluginhub/apps/themedinline/index.html#/',
  });
  assert.equal(inlineThemeContainer.attrs['data-theme'], 'dark');
  capturedWindowUnmount();
  assert.equal(inlineUnmountCount, 2);
  assert.equal(inlineThemeContainer.attrs['data-theme'], undefined);
  assert.equal(inlineThemeContainer.hidden, true);

  // Synchronous onReturn() during uiAdapter.mount() must leave market visible, container hidden, and invoke returned cleanup
  let syncReturnUnmountCount = 0;
  inlineThemeHubCtx.XiaomiNasPluginUI.themedinline = {
    mount(_root, ctx) {
      ctx.onReturn();
      return () => { syncReturnUnmountCount += 1; };
    },
  };
  await inlineThemeHubCtx.openManagedPlugin({
    id: 'themedinline',
    name: 'ThemedInline',
    installedVersion: '1.0.0',
    entryUrl: '/plugin/10001/pluginhub/apps/themedinline/index.html#/',
  });
  assert.equal(syncReturnUnmountCount, 1);
  assert.equal(market.hidden, false);
  assert.equal(inlineThemeContainer.hidden, true);
  assert.equal(inlineThemeContainer.attrs['data-theme'], undefined);

  // Verify 3-way hostChannel switch: desktop_micro_app (inline Shadow DOM + cross-realm rawWindow + assetBase),
  // mobile_app_webview (iframe with resolved frame.src), and lan_browser (direct top-level navigation)
  assert.equal(
    nav.hostChannel({ location: { pathname: '/plugin/10001/pluginhub/' }, __MICRO_APP_ENVIRONMENT__: true }),
    'desktop_micro_app',
  );
  assert.equal(
    nav.hostChannel({ location: { pathname: '/plugin/10001/pluginhub/' } }),
    'mobile_app_webview',
  );
  assert.equal(
    nav.hostChannel({ location: { pathname: '/' } }),
    'lan_browser',
  );

  // 1) desktop_micro_app mounts M5c plugin-inline-selector inline in Shadow DOM and resolves adapter from rawWindow
  const desktopMountCalls = [];
  let desktopUnmounted = false;
  const desktopShadow = {
    children: [],
    appendChild(node) { this.children.push(node); return node; },
    replaceChildren(...nodes) { this.children = nodes; },
    querySelector() { return null; },
  };
  const desktopContainer = {
    hidden: true,
    shadowRoot: null,
    attrs: {},
    setAttribute(k, v) { this.attrs[k] = v; },
    removeAttribute(k) { delete this.attrs[k]; },
    attachShadow() { this.shadowRoot = desktopShadow; return desktopShadow; },
  };
  const desktopMarket = { hidden: false };
  const rawWinRealm = {
    XiaomiNasPluginUI: {
      dockerctl: {
        mount(_root, ctx) {
          desktopMountCalls.push(ctx);
          return () => { desktopUnmounted = true; };
        },
      },
    },
  };
  const desktopHubCtx = vm.createContext({
    URL,
    HubNavigation: nav,
    __MICRO_APP_ENVIRONMENT__: true,
    __MICRO_APP_PUBLIC_PATH__: 'https://127.0.0.1:24443/plugin/10001/pluginhub/',
    document: {
      documentElement: { getAttribute() { return 'light'; } },
      body: {
        appendChild(el) { if (el.onload) el.onload(); return el; },
        append(el) { if (el.onload) el.onload(); },
      },
      createElement: element,
      importNode: node => node,
      querySelector(sel) {
        if (String(sel).includes('plugin-base-path')) return { content: '/plugin/10001/pluginhub' };
        if (String(sel).includes('hub-ui-engine')) return { content: 'react-hyperglass' };
        return null;
      },
      getElementById(id) {
        if (id === 'marketView') return desktopMarket;
        if (id === 'managedPluginView') return desktopContainer;
        return element('div');
      },
    },
    window: {
      location: Object.freeze({ pathname: '/C:/plugin/10001/pluginhub/index.html', protocol: 'file:', href: 'file:///C:/index.html' }),
      rawWindow: rawWinRealm,
      addEventListener() {},
    },
    DOMParser: class {
      parseFromString() {
        return {
          querySelector(sel) {
            if (sel === 'meta[name="plugin-base-path"]') return { content: '/plugin/10001/pluginhub/apps/dockerctl' };
            if (sel === 'meta[name="plugin-market-path"]') return { content: '/plugin/10001/pluginhub/' };
            if (sel === 'meta[name="plugin-inline-selector"]') return { content: '[data-m5c-workbench-root]' };
            if (sel === 'meta[name="session-token"]') return { content: 'docker-sess' };
            if (sel === 'meta[name="csrf-token"]') return { content: 'docker-csrf' };
            if (sel === '[data-m5c-workbench-root]') return element('div');
            return null;
          },
          querySelectorAll() {
            return [{ getAttribute: () => './assets/dockerctl.js' }];
          },
        };
      }
    },
    fetch: async () => ({ ok: true, text: async () => '<html></html>' }),
  });
  vm.runInContext(hubAppSource, desktopHubCtx);
  await desktopHubCtx.openManagedPlugin({
    id: 'dockerctl',
    name: 'Docker',
    installedVersion: '1.0.0',
    entryUrl: '/plugin/10001/pluginhub/apps/dockerctl/index.html#/',
  });
  assert.equal(desktopMountCalls.length, 1, 'desktop_micro_app must mount M5c plugin inline via Shadow DOM adapter');
  assert.equal(desktopMountCalls[0].assetBase, 'https://127.0.0.1:24443/plugin/10001/pluginhub/');
  assert.equal(desktopMountCalls[0].basePath, '/plugin/10001/pluginhub/apps/dockerctl');
  assert.equal(desktopMountCalls[0].session, 'docker-sess');
  assert.equal(desktopMountCalls[0].csrf, 'docker-csrf');
  assert.equal(desktopShadow.children[0].attributes.ignore, 'true');
  assert.equal(desktopMarket.hidden, true);
  assert.equal(desktopContainer.hidden, false);
  desktopMountCalls[0].onReturn();
  assert.equal(desktopUnmounted, true);
  assert.equal(desktopMarket.hidden, false);
  assert.equal(desktopContainer.hidden, true);

  // 2) mobile_app_webview keeps same-origin iframe for plugin-inline-selector with base-resolved frame.src
  const mobileShadow = {
    children: [],
    appendChild(node) { this.children.push(node); return node; },
    replaceChildren(...nodes) { this.children = nodes; },
    querySelector() { return null; },
  };
  const mobileContainer = {
    hidden: true,
    shadowRoot: null,
    attrs: {},
    setAttribute(k, v) { this.attrs[k] = v; },
    removeAttribute(k) { delete this.attrs[k]; },
    attachShadow() { this.shadowRoot = mobileShadow; return mobileShadow; },
  };
  const mobileMarket = { hidden: false };
  const mobileHubCtx = vm.createContext({
    URL,
    HubNavigation: nav,
    document: {
      documentElement: { getAttribute() { return 'light'; } },
      createElement: element,
      querySelector(sel) {
        if (String(sel).includes('plugin-base-path')) return { content: '/plugin/10001/pluginhub' };
        if (String(sel).includes('hub-ui-engine')) return { content: 'react-hyperglass' };
        return null;
      },
      getElementById(id) {
        if (id === 'marketView') return mobileMarket;
        if (id === 'managedPluginView') return mobileContainer;
        return element('div');
      },
    },
    window: {
      location: Object.freeze({
        pathname: '/plugin/10001/pluginhub/index.html',
        protocol: 'https:',
        origin: 'https://nas.local',
        href: 'https://nas.local/plugin/10001/pluginhub/index.html',
      }),
      addEventListener() {},
      removeEventListener() {},
    },
    DOMParser: class {
      parseFromString() {
        return {
          querySelector(sel) {
            if (sel === 'meta[name="plugin-base-path"]') return { content: '/plugin/10001/pluginhub/apps/dockerctl' };
            if (sel === 'meta[name="plugin-inline-selector"]') return { content: '[data-m5c-workbench-root]' };
            if (sel === '[data-m5c-workbench-root]') return element('div');
            return null;
          },
          querySelectorAll() { return []; },
        };
      }
    },
    fetch: async () => ({ ok: true, text: async () => '<html></html>' }),
  });
  vm.runInContext(hubAppSource, mobileHubCtx);
  await mobileHubCtx.openManagedPlugin({
    id: 'dockerctl',
    name: 'Docker',
    installedVersion: '1.0.0',
    entryUrl: '/plugin/10001/pluginhub/apps/dockerctl/index.html#/',
  });
  assert.equal(mobileShadow.children.length, 2);
  assert.equal(mobileShadow.children[1].children[1].tagName, 'IFRAME');
  assert.equal(
    mobileShadow.children[1].children[1].src,
    'https://nas.local/plugin/10001/pluginhub/apps/dockerctl/index.html#/',
  );

  // 3) lan_browser opens plugin via direct top-level window.location.assign without Shadow DOM
  const lanAssigned = [];
  const lanHubCtx = vm.createContext({
    URL,
    HubNavigation: nav,
    document: {
      querySelector() { return null; },
      getElementById() { return null; },
    },
    window: {
      location: Object.freeze({
        pathname: '/',
        protocol: 'https:',
        href: 'https://nas.local:18443/',
        assign(u) { lanAssigned.push(u); },
      }),
      addEventListener() {},
    },
  });
  vm.runInContext(hubAppSource, lanHubCtx);
  await lanHubCtx.openManagedPlugin({
    id: 'dockerctl',
    name: 'Docker',
    installedVersion: '1.0.0',
    entryUrl: '/apps/dockerctl/index.html#/',
  });
  assert.deepEqual(lanAssigned, ['https://nas.local:18443/apps/dockerctl/index.html#/']);

  console.log('Slow-poll backpressure, timeout auto-recovery, GET<->POST UPS interleaving, policy timeout reconciliation lock, same-session remount clientId isolation, standalone plugin opening, timer.active=false, partial UCI, and segmented chart checks passed');
}

verifyContainedOpening().catch(error => { console.error(error); process.exitCode = 1; });
