import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { monitorSampleUrl } from './components/UpsMonitorConnection.tsx';
import { InteractiveChart } from './components/InteractiveChart.tsx';
import { DeviceManagerApp } from './DeviceManagerApp.tsx';
import {
  createDeviceManagerRuntimeController,
  receiveUps,
  resolveDeviceManagerBasePath,
  resolveMetaToken,
  selectUpsReading,
} from './runtime/controller.ts';
import type {
  DetailsSnapshotPayload,
  LiveSnapshotPayload,
} from './runtime/types.ts';
import { mergeHistoryPoints, type HistoryPoint } from './state/chartGeometry.ts';
import { deriveUpsPanelModel } from './state/hardwareModels.ts';

function fakeRes(body: unknown, ok = true, status = 200): Response {
  return { ok, status, json: async () => body } as Response;
}

describe('DeviceManagerRuntimeController & SSR App Integration', () => {
  it('handles slow polls, hung GET timeout watchdog, and timer/listener cleanup on stop()', async () => {
    const intervals = new Map<number, { fn: () => void; ms: number }>();
    const timeouts = new Map<number, { fn: () => void; ms: number }>();
    const listeners = new Map<string, () => void>();
    let tid = 1;
    let attempt = 0;
    const aborted: boolean[] = [];
    const resolvers: Array<(p: LiveSnapshotPayload) => void> = [];
    const liveUpdates: LiveSnapshotPayload[] = [];
    const toasts: string[] = [];

    const ctrl = createDeviceManagerRuntimeController({
      basePath: '/plugin/10001/pluginhub/apps/devicemanager',
      sessionToken: 'sess-1',
      csrfToken: 'csrf-1',
      liveTimeoutMs: 5000,
      setIntervalImpl: (fn, ms) => { const id = tid++; intervals.set(id, { fn, ms }); return id; },
      clearIntervalImpl: (id) => { intervals.delete(id as number); },
      setTimeoutImpl: (fn, ms) => { const id = tid++; timeouts.set(id, { fn, ms }); return id; },
      clearTimeoutImpl: (id) => { timeouts.delete(id as number); },
      documentLike: {
        hidden: false,
        addEventListener: (t, fn) => listeners.set(t, fn),
        removeEventListener: (t) => listeners.delete(t),
      },
      fetchImpl: (async (url: string, init?: RequestInit) => {
        if (!url.endsWith('/api/live')) return fakeRes({ ok: true });
        attempt += 1;
        if (attempt === 1) {
          return fakeRes(await new Promise<LiveSnapshotPayload>((r) => resolvers.push(r)));
        }
        if (attempt === 2 || attempt === 4) {
          return new Promise<Response>(() => init?.signal?.addEventListener('abort', () => aborted.push(true)));
        }
        return fakeRes({ ok: true, updatedAt: '12:00:10' });
      }) as typeof fetch,
      onLiveUpdate: (u) => { const next = u(liveUpdates.at(-1) ?? null); if (next) liveUpdates.push(next); },
      onDetailsUpdate: () => {},
      onToast: (m) => toasts.push(m),
    });

    ctrl.start();
    const liveInt = [...intervals.values()].find((v) => v.ms === 2000)!;
    liveInt.fn();
    assert.equal(resolvers.length, 1); // backpressure skips duplicate overlapping poll
    resolvers[0]({ ok: true, updatedAt: '12:00:03' });
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(liveUpdates[0].updatedAt, '12:00:03');

    // Attempt #2 hangs -> 5000ms watchdog aborts & emits timeout toast -> attempt #3 succeeds -> attempt #4 aborted silently on stop()
    liveInt.fn();
    [...timeouts.values()].find((v) => v.ms === 5000)?.fn();
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(aborted.length, 1);
    assert.match(toasts[0], /超时/);
    assert.equal(ctrl.getState().seqTracker.live.inFlightSeq, null);

    liveInt.fn();
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(liveUpdates.at(-1)?.updatedAt, '12:00:10');

    liveInt.fn();
    const tBeforeStop = toasts.length;
    ctrl.stop();
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(aborted.length, 2);
    assert.equal(toasts.length, tBeforeStop);
    assert.equal(intervals.size, 0);
    assert.equal(listeners.size, 0);
    assert.equal(timeouts.size, 0);
  });

  it('prevents stale GET overwrite and reconciles timed-out POST into unconfirmed banner', async () => {
    const stateBox: { live: LiveSnapshotPayload | null } = {
      live: { ok: true, ups: { available: true, state: 'ADAPTER', health: 'HEALTH', policyEnabled: false, shutdownAfterSec: 300 } },
    };
    const timeouts = new Map<number, { fn: () => void; ms: number }>();
    let nextId = 1;
    let postCount = 0;
    let postAborted = false;
    const liveQueue: Array<{ resolve: (p: LiveSnapshotPayload) => void; reject: (e: Error) => void; sig?: AbortSignal }> = [];
    const syncStates: string[] = [];

    const ctrl = createDeviceManagerRuntimeController({
      basePath: '/plugin/10001/devicemanager',
      sessionToken: 's-4',
      csrfToken: 'c-4',
      clientId: 'client-r4',
      liveTimeoutMs: 5000,
      policyTimeoutMs: 4000,
      setIntervalImpl: () => 1,
      clearIntervalImpl: () => {},
      setTimeoutImpl: (fn, ms) => { const id = nextId++; timeouts.set(id, { fn, ms }); return id; },
      clearTimeoutImpl: (id) => { timeouts.delete(id as number); },
      fetchImpl: (async (url: string, init?: RequestInit) => {
        if (url.endsWith('/api/ups/policy') && init?.method === 'POST') {
          postCount += 1;
          if (postCount === 1) {
            return fakeRes({
              ok: true,
              ups: { available: true, state: 'UPS', health: 'HEALTH', policyEnabled: true, shutdownAfterSec: 300, timer: { active: false, elapsedSec: 0, remainingSec: null, startedAt: null } },
            });
          }
          return new Promise<Response>(() => init?.signal?.addEventListener('abort', () => { postAborted = true; }));
        }
        if (url.endsWith('/api/live')) {
          return new Promise<Response>((res, rej) => liveQueue.push({
            resolve: (p) => res(fakeRes(p)),
            reject: rej,
            sig: init?.signal ?? undefined,
          }));
        }
        return fakeRes({ ok: true });
      }) as typeof fetch,
      onLiveUpdate: (u) => { stateBox.live = u(stateBox.live); },
      onDetailsUpdate: () => {},
      onToast: () => {},
      onPolicySyncStateChange: (s) => syncStates.push(s),
    });

    // 1. Stale GET #1 finishing after POST #1 must not overwrite policyEnabled=true
    const g1 = ctrl.fetchLive();
    const p1 = ctrl.toggleUpsPolicy(true);
    await p1;
    assert.equal(stateBox.live?.ups?.policyEnabled, true);
    liveQueue[0].resolve({ ok: true, ups: { available: true, state: 'UPS', health: 'HEALTH', policyEnabled: false, shutdownAfterSec: 300 } });
    await g1;
    assert.equal(stateBox.live?.ups?.policyEnabled, true);
    liveQueue[1].resolve({ ok: true, ups: { available: true, state: 'UPS', health: 'HEALTH', policyEnabled: true, shutdownAfterSec: 300, timer: { active: true, elapsedSec: 15, remainingSec: 285, startedAt: 1700000000 } } });
    await new Promise((r) => setTimeout(r, 0));

    // 2. Hung POST #2 times out -> forced GET keeps mutating=true/'reconciling', resolves -> idle
    const p2 = ctrl.toggleUpsPolicy(false);
    await ctrl.toggleUpsPolicy(true); // ignored while in flight
    assert.equal(postCount, 2);
    [...timeouts.entries()].find(([, v]) => v.ms === 4000)?.[1].fn();
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(postAborted, true);
    assert.equal(ctrl.getState().mutating, true);
    assert.equal(ctrl.getState().policySyncState, 'reconciling');
    liveQueue[2].resolve({ ok: true, ups: { available: true, state: 'ADAPTER', health: 'HEALTH', policyEnabled: false, shutdownAfterSec: 300 } });
    await p2;
    assert.equal(ctrl.getState().mutating, false);
    assert.equal(ctrl.getState().policySyncState, 'idle');

    // 3. Hung POST #3 + failed reconcile GET -> 'unconfirmed' banner, cleared by newer live GET even if older reconcile rejects
    const p3 = ctrl.toggleUpsPolicy(true);
    [...timeouts.entries()].find(([, v]) => v.ms === 4000)?.[1].fn();
    await new Promise((r) => setTimeout(r, 0));
    liveQueue[3].reject(new Error('down'));
    await p3;
    assert.equal(ctrl.getState().policySyncState, 'unconfirmed');
    const htmlUnc = renderToStaticMarkup(React.createElement(DeviceManagerApp, { context: { initialLive: stateBox.live, initialPolicySyncState: 'unconfirmed' } }));
    assert.match(htmlUnc, /id="upsSyncUnconfirmedBanner"/);
    assert.match(htmlUnc, /id="upsResyncBtn"/);

    void ctrl.fetchLive({ force: true });
    void ctrl.fetchLive({ force: true });
    const lLen = liveQueue.length;
    ctrl.stop();
    assert.equal(liveQueue[lLen - 2].sig?.aborted, true);
    assert.equal(liveQueue[lLen - 1].sig?.aborted, true);
  });

  it('rotates per-mount clientId across reused sessions and suppresses false success toast on 409', async () => {
    const stateBox: { live: LiveSnapshotPayload | null } = {
      live: { ok: true, ups: { available: true, state: 'ADAPTER', health: 'HEALTH', policyEnabled: false, shutdownAfterSec: 300 } },
    };
    const seqs = new Map<string, number>();
    let srvPolicy = false;
    const toasts: string[] = [];
    const sharedFetch = (async (url: string, init?: RequestInit) => {
      if (url.endsWith('/api/ups/policy') && init?.method === 'POST') {
        const b = JSON.parse(String(init.body)) as { enabled: boolean; clientId: string; clientSeq: number };
        if (b.clientSeq <= (seqs.get(b.clientId) ?? 0)) {
          return fakeRes({ ok: false, applied: false, error: '忽略过期的乱序 UPS 策略请求', ups: { available: true, state: 'ADAPTER', health: 'HEALTH', policyEnabled: srvPolicy, shutdownAfterSec: 300 } }, false, 409);
        }
        seqs.set(b.clientId, b.clientSeq);
        srvPolicy = Boolean(b.enabled);
        return fakeRes({ ok: true, applied: true, ups: { available: true, state: 'ADAPTER', health: 'HEALTH', policyEnabled: srvPolicy, shutdownAfterSec: 300 } });
      }
      return fakeRes({ ok: true, ups: { available: true, state: 'ADAPTER', health: 'HEALTH', policyEnabled: srvPolicy, shutdownAfterSec: 300 } });
    }) as typeof fetch;

    for (const en of [true, false]) {
      const c = createDeviceManagerRuntimeController({
        basePath: '/plugin/10001/devicemanager', sessionToken: 'reused', csrfToken: 'c', fetchImpl: sharedFetch,
        setIntervalImpl: () => 1, clearIntervalImpl: () => {}, onLiveUpdate: () => {}, onDetailsUpdate: () => {}, onToast: (m) => toasts.push(m),
      });
      await c.toggleUpsPolicy(en);
      c.stop();
    }
    assert.equal(seqs.size, 2);

    seqs.set('stale-cid', 5);
    const t0 = toasts.length;
    const c409 = createDeviceManagerRuntimeController({
      basePath: '/plugin/10001/devicemanager', sessionToken: 'reused', csrfToken: 'c', clientId: 'stale-cid', fetchImpl: sharedFetch,
      setIntervalImpl: () => 1, clearIntervalImpl: () => {}, onLiveUpdate: (u) => { stateBox.live = u(stateBox.live); }, onDetailsUpdate: () => {},
      onToast: (m) => toasts.push(m), onChannelError: () => {},
    });
    await c409.toggleUpsPolicy(true);
    const recent = toasts.slice(t0);
    assert.equal(recent.some((m) => m.includes('已开启')), false);
    assert.equal(recent.some((m) => m.includes('忽略过期的乱序 UPS 策略请求')), true);
    c409.stop();
  });

  it('keeps cached samples across 503 and invalid HTTP 200 responses until polling recovers', async () => {
    const errors = { live: null, details: null } as Record<'live' | 'details', string | null>;
    const sample = { available: true, state: 'ADAPTER', health: 'HEALTH', policyEnabled: true, shutdownAfterSec: 300 };
    let live: LiveSnapshotPayload | null = { ok: true, ups: sample };
    let detailsUpdates = 0;
    let mode: 'unavailable' | 'gateway' | 'healthy' = 'unavailable';
    const ec = createDeviceManagerRuntimeController({
      basePath: '/plugin/10001/devicemanager', sessionToken: 's', csrfToken: 'c', setIntervalImpl: () => 1, clearIntervalImpl: () => {},
      fetchImpl: (async (url: string) => {
        if (mode === 'gateway') return fakeRes({ code: 1, message: 'unavailable' });
        if (mode === 'unavailable' && url.endsWith('/api/live')) return fakeRes({ ok: false, error: '后端采样暂不可用' }, false, 503);
        return fakeRes({ ok: true, ups: sample });
      }) as typeof fetch,
      onLiveUpdate: (updater) => { live = updater(live); }, onDetailsUpdate: () => { detailsUpdates++; },
      onToast: () => {}, onChannelError: (m, channel) => { errors[channel] = m; },
    });
    assert.equal(await ec.fetchLive({ force: true }), false);
    await ec.fetchDetails();
    assert.equal(errors.live, '后端采样暂不可用');
    const disconnected = deriveUpsPanelModel(sample, Boolean(errors.live), '18:14:59');
    assert.equal(disconnected.supplyText, '市电适配器供电');
    assert.equal(disconnected.connectionText, '已连接');
    assert.equal(disconnected.healthText, '正常');
    assert.equal(disconnected.policyText, '上次已开启');
    assert.equal(disconnected.toggleDisabled, true);
    assert.match(disconnected.headline, /最后一次采样.*18:14:59/);
    assert.equal(disconnected.badgeLabel, '数据非实时');
    const lastBattery = deriveUpsPanelModel({
      ...sample, state: 'UPS', devicePower: 'sleep',
      timer: { active: true, elapsedSec: 79, remainingSec: 221, startedAt: 1000 },
    }, true);
    assert.equal(lastBattery.supplyText, 'UPS 电池供电');
    assert.equal(lastBattery.devicePowerText, '存储休眠保护模式');
    assert.match(lastBattery.description, /上次采样.*剩余 221 秒/);
    assert.equal(lastBattery.countdownBar, null);
    const noSample = deriveUpsPanelModel(null, true);
    assert.equal(noSample.supplyText, '未知');
    assert.equal(noSample.policyText, '未知');
    assert.equal(noSample.toggleChecked, null);
    mode = 'gateway';
    assert.equal(await ec.fetchLive(), false);
    assert.equal(await ec.fetchDetails(), false);
    assert.match(errors.live ?? '', /HTTP 200，未收到有效的设备管家采样/);
    assert.match(errors.details ?? '', /HTTP 200，未收到有效的设备管家采样/);
    assert.equal(live?.ups, sample);
    assert.equal(detailsUpdates, 1);
    mode = 'healthy';
    assert.equal(await ec.fetchLive({ force: true }), true);
    assert.equal(await ec.fetchDetails(), true);
    assert.equal(errors.details, null);
    assert.equal(detailsUpdates, 2);
    assert.equal(errors.live, null);
    assert.equal(deriveUpsPanelModel(sample, Boolean(errors.live)).policyText, '已开启');
    ec.stop();
  });

  it('uses each UPS sample deadline, without reviving one on another boot or channel', () => {
    const sample = (bootId: string, tick: number, requestRevision = 0, sampleAgeMs = 0) => ({
      available: true, state: 'UPS', health: 'HEALTH', policyEnabled: true, shutdownAfterSec: 300,
      sampleAgeMs, sampleBootMs: tick, requestRevision,
      timer: { bootId, active: true, elapsedSec: 30, remainingSec: 270, startedAt: 100 },
    });
    const old = sample('old', 10000), ac = { ...sample('new', 5), state: 'ADAPTER' };
    let readings = receiveUps({}, 'watch', old, 5000, 0);
    readings = receiveUps(readings, 'live', ac, 100, 400);
    assert.equal(selectUpsReading(readings, false, 1000).ups, ac, 'fresh live from another boot wins');
    assert.equal(selectUpsReading(readings, false, 3899).stale, false);
    for (const now of [3900, 7400, 10900]) {
      assert.equal(selectUpsReading(readings, false, now).stale, true);
      assert.equal(selectUpsReading(readings, false, now).ups, ac, 'do not resurrect the earlier countdown');
    }
    const revised = sample('new', 5, 1);
    readings = receiveUps(readings, 'monitor', revised, 12000, 11000);
    assert.equal(selectUpsReading(readings, true, 11000).stale, true, 'a duplicate via monitor does not renew TTL');
    const fresh = sample('new', 6, 0, 1000);
    readings = receiveUps(readings, 'monitor', fresh, 50, 12000);
    assert.equal(selectUpsReading(readings, true, 12001).ups, fresh, 'boot time survives wall clock rollback');
    assert.equal(selectUpsReading(readings, true, 14499).stale, false);
    assert.equal(selectUpsReading(readings, true, 14500).stale, true);
  });

  it('keeps either established observer boot over a delayed reply while the live poll is down', () => {
    const a = { available: true, state: 'ADAPTER', health: 'HEALTH', policyEnabled: true, shutdownAfterSec: 300,
      sampleBootMs: 5, timer: { bootId:'A', active:false, elapsedSec:0, remainingSec:null, startedAt:null } };
    const b = { ...a, state:'UPS', sampleBootMs: 200000, timer:{ ...a.timer, bootId:'B' } };
    for (const [first, second] of [['watch', 'monitor'], ['monitor', 'watch']] as const) {
      let r = receiveUps({}, first, a, 100, 0);
      assert.equal(selectUpsReading(receiveUps(r, second, b, 12000, 0), true, 1).ups, a, 'same clock tick');
      r = receiveUps(r, second, b, 12000, 1000);
      assert.equal(selectUpsReading(r, true, 1001).ups, a);
      assert.equal(selectUpsReading(r, true, 3500).ups, b, 'other observer can take over only when current expires');
      assert.equal(selectUpsReading(r, true, 4500).stale, true);
    }
    let r = receiveUps({}, 'live', a, 123, 0);
    const updated = { ...a, requestRevision:1 };
    r = receiveUps(r, 'watch', updated, 124, 200);
    assert.equal(selectUpsReading(r, false, 200).ups, updated);
    r = receiveUps(r, 'watch', a, 125, 300);
    assert.equal(selectUpsReading(r, false, 300).ups, updated);
    assert.equal(selectUpsReading(r, false, 3500).stale, true);
  });

  it('observes UPS changes on the authenticated page while the regular live request fails', async () => {
    assert.equal(monitorSampleUrl('https://nas.example:18443'), 'https://nas.example:18443/api/ups-monitor/sample');
    for (const origin of ['http://nas.example', 'https://owner:pw@nas.example', 'https://nas.example/login?x=1']) {
      assert.throws(() => monitorSampleUrl(origin));
    }
    const polls: Array<{ url: string; finish: (r: Response) => void; signal: AbortSignal }> = [];
    const readings: Array<[string | null, number | null | undefined]> = [];
    const listeners = new Map<string, () => void>();
    const page = {
      hidden: false,
      addEventListener: (type: string, fn: () => void) => listeners.set(type, fn),
      removeEventListener: (type: string) => listeners.delete(type),
    };
    const ctrl = createDeviceManagerRuntimeController({
      basePath: '/plugin/10001/devicemanager', sessionToken: 'test-session', csrfToken: '',
      documentLike: page,
      fetchImpl: (async (url: string, init: RequestInit) => {
        if (!url.includes('/api/ups/watch')) return fakeRes({ code: 1011 });
        assert.equal(new Headers(init.headers).get('X-DeviceManager-Session'), 'test-session');
        assert.equal(init.credentials, 'same-origin');
        return new Promise<Response>((finish) => polls.push({ url, finish, signal: init.signal! }));
      }) as typeof fetch,
      onLiveUpdate: () => assert.fail('The vendor reply is not a device snapshot'),
      onDetailsUpdate: () => {}, onToast: () => {},
      onUpsObservation: (s) => { if (s) readings.push([s.ups.state, s.ups.timer?.remainingSec]); },
    });
    try {
      ctrl.start();
      const samples = [
        { mode: '', state: 'ADAPTER', remaining: null },
        { mode: '?mode=ADAPTER', state: 'UPS', remaining: 300 },
        { mode: '?mode=UPS', state: 'UPS', remaining: 299 },
        { mode: '?mode=UPS', state: 'ADAPTER', remaining: null },
      ];
      for (const [index, sample] of samples.entries()) {
        assert.equal(polls[index].url, `/plugin/10001/devicemanager/api/ups/watch${sample.mode}`);
        polls[index].finish(fakeRes({
          ok: true, sampledAtMs: 1000 * (index + 1),
          ups: { state: sample.state, policyEnabled: true, timer: { active: sample.remaining !== null, remainingSec: sample.remaining } },
        }));
        await new Promise<void>((done) => setImmediate(() => setTimeout(done, 0)));
      }
      assert.deepEqual(readings, [['ADAPTER', null], ['UPS', 300], ['UPS', 299], ['ADAPTER', null]]);
      page.hidden = true;
      listeners.get('visibilitychange')!();
      assert.equal(polls.at(-1)!.signal.aborted, true);
    } finally {
      ctrl.stop();
    }
  });

  it('isolates ShadowRoot metas and renders loading/empty/partial-UCI/sensor-fallback markup safely', () => {
    const prevDoc = (globalThis as { document?: unknown }).document;
    const prevWin = (globalThis as { window?: unknown }).window;
    const hostMetas: Record<string, string> = { 'plugin-base-path': '/plugin/10001/pluginhub', 'session-token': 'hub-s', 'csrf-token': 'hub-c' };
    const shadowMetas: Record<string, string> = { 'plugin-base-path': '/plugin/10001/pluginhub/apps/devicemanager', 'session-token': 'dm-s', 'csrf-token': 'dm-c' };
    (globalThis as { document?: unknown }).document = {
      querySelector(sel: string) { const m = sel.match(/meta\[name="([^"]+)"\]/); return m && m[1] in hostMetas ? { content: hostMetas[m[1]] } : null; },
    };
    (globalThis as { window?: unknown }).window = { location: { pathname: '/plugin/10001/pluginhub/index.html' } };
    try {
      const emptyShadow = { querySelector: () => null } as unknown as ShadowRoot;
      assert.equal(resolveDeviceManagerBasePath('', emptyShadow), '');
      assert.equal(resolveMetaToken('session-token', '', emptyShadow), '');
      const popShadow = { querySelector: (s: string) => { const m = s.match(/meta\[name="([^"]+)"\]/); return m && m[1] in shadowMetas ? { content: shadowMetas[m[1]] } : null; } } as unknown as ShadowRoot;
      assert.equal(resolveDeviceManagerBasePath('', popShadow), '/plugin/10001/pluginhub/apps/devicemanager');
      assert.equal(resolveMetaToken('csrf-token', '', popShadow), 'dm-c');
      assert.equal(resolveDeviceManagerBasePath(''), '/plugin/10001/pluginhub');
    } finally {
      (globalThis as { document?: unknown }).document = prevDoc;
      (globalThis as { window?: unknown }).window = prevWin;
    }

    const htmlLoading = renderToStaticMarkup(React.createElement(DeviceManagerApp, {
      context: {
        initialLive: {
          ok: true,
          cpu: { percent: Number.NaN, cores: 4 },
          memory: { available: true, percent: Number.POSITIVE_INFINITY, usedBytes: 1024, totalBytes: 2048 },
          storage: { percent: Number.NaN, usedBytes: 1024, freeBytes: 3072, totalBytes: 4096 },
          ups: { available: true, state: null, health: 'HEALTH', connected: null, devicePower: 'wake', policyEnabled: false, shutdownAfterSec: 300 },
          sensors: { temperatures: [{ id: 't0', label: 'Core 0', celsius: 42 }, { id: 't1', label: 'acpi', celsius: 52 }], fans: [{ id: 'f1', label: 'Fan', rpm: 1200 }], summary: { maxCelsius: null, avgCelsius: null } },
        },
        initialDetails: null,
      },
    }));
    assert.match(htmlLoading, /正在读取物理磁盘 SMART 状态…/);
    assert.match(htmlLoading, /UPS 状态未完整确认/);
    assert.match(htmlLoading, /NAS 供电来源<\/span><strong[^>]*>未知/);
    assert.match(htmlLoading, /外接 UPS 连接<\/span><strong[^>]*>未知/);
    assert.match(htmlLoading, /外接 UPS 健康<\/span><strong[^>]*>未知/);
    assert.match(htmlLoading, /NAS 工作模式 · 唤醒模式/);
    const noLive = renderToStaticMarkup(React.createElement(DeviceManagerApp, { context: {} }));
    assert.match(noLive, /设备管家关机策略 · 未知/);
    assert.doesNotMatch(noLive, /id="upsPolicyToggle"|市电适配器供电/);
    assert.match(htmlLoading, /52\.0°C/);
    assert.match(htmlLoading, /47\.0°C/);
    assert.doesNotMatch(htmlLoading, /NaN|Infinity/);

    const htmlEmpty = renderToStaticMarkup(React.createElement(DeviceManagerApp, {
      context: {
        initialLive: { ok: true },
        initialDetails: {
          ok: true,
          drives: { available: true, cachedAtMs: 1000, ttlSec: 60, items: [] },
          docker: { available: true, cachedAtMs: 1000, statsTtlSec: 10, serviceActive: true, version: '27.0.0', error: null, containers: [] },
        },
      },
    }));
    assert.match(htmlEmpty, /暂无匹配的物理磁盘/);
    assert.match(htmlEmpty, /当前没有创建的 Docker 容器/);
  });

  it('merges incremental history points, trims to maxPoints, and preserves array references when unchanged', () => {
    const mkPoint = (at: number, cpu: number): HistoryPoint => ({
      at,
      cpuPercent: cpu,
      memoryPercent: 40,
      storagePercent: 50,
      storageUsedBytes: 1024 * 1024 * 1024,
      maxTempCelsius: 45,
      maxFanRpm: 1200,
      networkBps: 1000,
      diskIoBps: 2000,
    });

    const p1 = mkPoint(60_000, 10);
    const p2 = mkPoint(120_000, 20);
    const p3 = mkPoint(180_000, 30);
    const p4 = mkPoint(240_000, 40);

    // Initial full snapshot
    const initial = mergeHistoryPoints([], [p1, p2], { incremental: false, maxPoints: 3 });
    assert.deepEqual(initial, [p1, p2]);

    // Zero-delta incremental poll preserves exact array reference
    const sameRefEmpty = mergeHistoryPoints(initial, [], { incremental: true, maxPoints: 3 });
    assert.strictEqual(sameRefEmpty, initial);

    // Full-snapshot fallback with identical points (e.g. demo mock) preserves exact array reference
    const sameRefFull = mergeHistoryPoints(
      initial,
      [mkPoint(60_000, 10), mkPoint(120_000, 20)],
      { maxPoints: 3 },
    );
    assert.strictEqual(sameRefFull, initial);

    // Same-millisecond metric overwrite on full fallback replaces buffer with updated metric
    const p2Updated = mkPoint(120_000, 99);
    const sameMsOverwrite = mergeHistoryPoints(initial, [p1, p2Updated], {
      incremental: false,
      maxPoints: 3,
    });
    assert.notStrictEqual(sameMsOverwrite, initial);
    assert.deepEqual(sameMsOverwrite, [p1, p2Updated]);

    // Incremental append + maxPoints trimming
    const afterP3 = mergeHistoryPoints(initial, [p3], { incremental: true, maxPoints: 3 });
    assert.notStrictEqual(afterP3, initial);
    assert.deepEqual(afterP3, [p1, p2, p3]);

    const afterP4 = mergeHistoryPoints(afterP3, [p4], { incremental: true, maxPoints: 3 });
    assert.deepEqual(afterP4, [p2, p3, p4]);

    // Clock rollback: full fallback followed by incremental append preserves exact server order
    const pBack = mkPoint(50_000, 15);
    const pAfterBack = mkPoint(110_000, 25);
    const rolledBack = mergeHistoryPoints(afterP4, [p2, p3, pBack], {
      incremental: false,
      maxPoints: 3,
    });
    assert.deepEqual(rolledBack, [p2, p3, pBack]);
    const appendedAfterRollback = mergeHistoryPoints(rolledBack, [pAfterBack], {
      incremental: true,
      maxPoints: 3,
    });
    assert.deepEqual(appendedAfterRollback, [p3, pBack, pAfterBack]);
  });

  it('tracks server historyCursor across periodic polls, clock rollback, and refreshAll', async () => {
    const mkPoint = (at: number, cpu: number): HistoryPoint => ({
      at,
      cpuPercent: cpu,
      memoryPercent: 40,
      storagePercent: 50,
      storageUsedBytes: 1024,
      maxTempCelsius: 42,
      maxFanRpm: 1100,
      networkBps: 500,
      diskIoBps: 600,
    });
    const p1 = mkPoint(1_700_000_060_000, 11);
    const p2 = mkPoint(1_700_000_120_000, 22);
    const p3 = mkPoint(1_700_000_180_000, 33);
    const pRollback = mkPoint(1_700_000_010_000, 44);
    const pPostRollback = mkPoint(1_700_000_070_000, 55);

    const detailsUrls: string[] = [];
    const responses: Array<DetailsSnapshotPayload> = [
      { ok: true, sampledAtMs: p1.at, history: { intervalSec: 60, maxPoints: 2, cursor: 'a1b2c3d4e5f6:1', points: [p1] } },
      { ok: true, sampledAtMs: p1.at + 15_000, history: { intervalSec: 60, maxPoints: 2, cursor: 'a1b2c3d4e5f6:1', incremental: true, points: [] } },
      { ok: true, sampledAtMs: p2.at, history: { intervalSec: 60, maxPoints: 2, cursor: 'a1b2c3d4e5f6:2', incremental: true, points: [p2] } },
      { ok: true, sampledAtMs: p3.at, history: { intervalSec: 60, maxPoints: 2, cursor: 'a1b2c3d4e5f6:3', incremental: true, points: [p3] } },
      // Clock rollback replaces tail -> server falls back once with updated cursor
      { ok: true, sampledAtMs: pRollback.at, history: { intervalSec: 60, maxPoints: 2, cursor: 'a1b2c3d4e5f6:4', incremental: false, points: [p2, pRollback] } },
      // Next poll uses updated server cursor (not max timestamp) -> incremental empty + incremental append
      { ok: true, sampledAtMs: pRollback.at + 15_000, history: { intervalSec: 60, maxPoints: 2, cursor: 'a1b2c3d4e5f6:4', incremental: true, points: [] } },
      { ok: true, sampledAtMs: pPostRollback.at, history: { intervalSec: 60, maxPoints: 2, cursor: 'a1b2c3d4e5f6:5', incremental: true, points: [pPostRollback] } },
      // Manual refreshAll() omits historyCursor and preserves array reference when full payload matches
      { ok: true, sampledAtMs: pPostRollback.at + 5_000, history: { intervalSec: 60, maxPoints: 2, cursor: 'a1b2c3d4e5f6:5', points: [pRollback, pPostRollback] } },
    ];
    let respIdx = 0;
    const emitted: DetailsSnapshotPayload[] = [];

    const ctrl = createDeviceManagerRuntimeController({
      basePath: '/apps/devicemanager',
      sessionToken: 'sess',
      csrfToken: 'csrf',
      setIntervalImpl: () => 1,
      clearIntervalImpl: () => {},
      fetchImpl: (async (url: string) => {
        if (url.includes('api/details')) {
          detailsUrls.push(url);
          return fakeRes(responses[respIdx++]);
        }
        return fakeRes({ ok: true, sampledAtMs: p1.at });
      }) as typeof fetch,
      onLiveUpdate: () => {},
      onDetailsUpdate: (d) => emitted.push(d),
      onToast: () => {},
    });

    try {
      // 1. Initial load omits historyCursor
      assert.equal(await ctrl.fetchDetails(), true);
      assert.equal(detailsUrls[0], '/apps/devicemanager/api/details');
      assert.deepEqual(emitted[0].history?.points, [p1]);

      // 2. Periodic poll passes historyCursor; 0-point delta keeps exact array reference
      assert.equal(await ctrl.fetchDetails(), true);
      assert.equal(detailsUrls[1], '/apps/devicemanager/api/details?historyCursor=a1b2c3d4e5f6%3A1');
      assert.strictEqual(emitted[1].history?.points, emitted[0].history?.points);

      // 3. Periodic poll receives p2; merges into [p1, p2]
      assert.equal(await ctrl.fetchDetails(), true);
      assert.equal(detailsUrls[2], '/apps/devicemanager/api/details?historyCursor=a1b2c3d4e5f6%3A1');
      assert.deepEqual(emitted[2].history?.points, [p1, p2]);

      // 4. Next poll advances cursor to :2, merges p3 and trims to maxPoints=2 -> [p2, p3]
      assert.equal(await ctrl.fetchDetails(), true);
      assert.equal(detailsUrls[3], '/apps/devicemanager/api/details?historyCursor=a1b2c3d4e5f6%3A2');
      assert.deepEqual(emitted[3].history?.points, [p2, p3]);

      // 5. Clock rollback fallback replaces buffer with [p2, pRollback] and advances cursor to :4
      assert.equal(await ctrl.fetchDetails(), true);
      assert.equal(detailsUrls[4], '/apps/devicemanager/api/details?historyCursor=a1b2c3d4e5f6%3A3');
      assert.deepEqual(emitted[4].history?.points, [p2, pRollback]);

      // 6. Idle poll after clock rollback sends cursor :4 and preserves exact array reference
      assert.equal(await ctrl.fetchDetails(), true);
      assert.equal(detailsUrls[5], '/apps/devicemanager/api/details?historyCursor=a1b2c3d4e5f6%3A4');
      assert.strictEqual(emitted[5].history?.points, emitted[4].history?.points);

      // 7. Incremental append after clock rollback preserves server order [pRollback, pPostRollback]
      assert.equal(await ctrl.fetchDetails(), true);
      assert.equal(detailsUrls[6], '/apps/devicemanager/api/details?historyCursor=a1b2c3d4e5f6%3A4');
      assert.deepEqual(emitted[6].history?.points, [pRollback, pPostRollback]);

      // 8. Manual refreshAll() omits historyCursor and preserves array reference when full payload matches
      await ctrl.refreshAll();
      assert.equal(detailsUrls[7], '/apps/devicemanager/api/details');
      assert.strictEqual(emitted[7].history?.points, emitted[6].history?.points);
    } finally {
      ctrl.stop();
    }

    // InteractiveChart must be memoized with React.memo
    assert.equal(
      (InteractiveChart as unknown as { $$typeof?: symbol }).$$typeof,
      Symbol.for('react.memo'),
    );
  });

  it('merges concurrent incremental responses sharing an old cursor against request-time snapshot without duplicating points', async () => {
    const mkPoint = (at: number, cpu: number): HistoryPoint => ({
      at,
      cpuPercent: cpu,
      memoryPercent: 40,
      storagePercent: 50,
      storageUsedBytes: 1024,
      maxTempCelsius: 42,
      maxFanRpm: 1100,
      networkBps: 500,
      diskIoBps: 600,
    });
    const p60 = mkPoint(60_000, 10);
    const p120 = mkPoint(120_000, 20);
    const p180 = mkPoint(180_000, 30);

    type DeferredResponse = {
      resolve: (value: Response) => void;
      reject: (reason?: unknown) => void;
    };
    const pendingDetails: Array<{ url: string; deferred: DeferredResponse }> = [];
    const emitted: DetailsSnapshotPayload[] = [];
    let detailsCall = 0;

    const ctrl = createDeviceManagerRuntimeController({
      basePath: '/apps/devicemanager',
      sessionToken: 'sess',
      csrfToken: 'csrf',
      setIntervalImpl: () => 1,
      clearIntervalImpl: () => {},
      fetchImpl: ((url: string) => {
        if (!url.includes('api/details')) {
          return Promise.resolve(fakeRes({ ok: true, sampledAtMs: p60.at }));
        }
        detailsCall += 1;
        if (detailsCall === 1) {
          // Initial full snapshot: [60000]
          return Promise.resolve(
            fakeRes({
              ok: true,
              sampledAtMs: p60.at,
              history: { intervalSec: 60, maxPoints: 10, cursor: 'a1b2c3d4e5f6:1', points: [p60] },
            }),
          );
        }
        if (detailsCall === 3) {
          // Manual refreshAll() (B) fails quickly
          return Promise.resolve(
            fakeRes({ ok: false, error: 'temporary full refresh error' }, false, 503),
          );
        }
        return new Promise<Response>((resolve, reject) => {
          pendingDetails.push({ url, deferred: { resolve, reject } });
        });
      }) as typeof fetch,
      onLiveUpdate: () => {},
      onDetailsUpdate: (d) => emitted.push(d),
      onToast: () => {},
    });

    try {
      // Initial load: [60000], cursor = :1
      assert.equal(await ctrl.fetchDetails(), true);
      assert.deepEqual(emitted[0].history?.points, [p60]);

      // A starts with cursor :1 and stays in-flight
      const reqA = ctrl.fetchDetails();
      assert.equal(pendingDetails.length, 1);
      assert.equal(pendingDetails[0].url, '/apps/devicemanager/api/details?historyCursor=a1b2c3d4e5f6%3A1');

      // B (manual refreshAll) fires without cursor and fails quickly, freeing inFlightSeq
      await ctrl.refreshAll();

      // C starts while A is still in-flight, using the same stale cursor :1
      const reqC = ctrl.fetchDetails();
      assert.equal(pendingDetails.length, 2);
      assert.equal(pendingDetails[1].url, '/apps/devicemanager/api/details?historyCursor=a1b2c3d4e5f6%3A1');

      // A resolves first with incremental [120000] (cursor :2)
      pendingDetails[0].deferred.resolve(
        fakeRes({
          ok: true,
          sampledAtMs: p120.at,
          history: {
            intervalSec: 60,
            maxPoints: 10,
            cursor: 'a1b2c3d4e5f6:2',
            incremental: true,
            points: [p120],
          },
        }),
      );
      assert.equal(await reqA, true);
      assert.deepEqual(emitted[1].history?.points, [p60, p120]);

      // C resolves second with incremental [120000] relative to stale cursor :1 (cursor :2)
      pendingDetails[1].deferred.resolve(
        fakeRes({
          ok: true,
          sampledAtMs: p120.at + 1_000,
          history: {
            intervalSec: 60,
            maxPoints: 10,
            cursor: 'a1b2c3d4e5f6:2',
            incremental: true,
            points: [p120],
          },
        }),
      );
      assert.equal(await reqC, true);
      // Must remain [60000, 120000] — exact point-by-point parity with full snapshot, no duplicate 120000
      assert.deepEqual(emitted[2].history?.points, [p60, p120]);

      // Next poll D uses cursor :2 and receives [180000] (cursor :3)
      const reqD = ctrl.fetchDetails();
      assert.equal(pendingDetails.length, 3);
      assert.equal(pendingDetails[2].url, '/apps/devicemanager/api/details?historyCursor=a1b2c3d4e5f6%3A2');
      pendingDetails[2].deferred.resolve(
        fakeRes({
          ok: true,
          sampledAtMs: p180.at,
          history: {
            intervalSec: 60,
            maxPoints: 10,
            cursor: 'a1b2c3d4e5f6:3',
            incremental: true,
            points: [p180],
          },
        }),
      );
      assert.equal(await reqD, true);
      // Must match the 3-point full snapshot [60000, 120000, 180000]
      assert.deepEqual(emitted[3].history?.points, [p60, p120, p180]);
    } finally {
      ctrl.stop();
    }
  });
});
