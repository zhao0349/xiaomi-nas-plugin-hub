import test from 'node:test';
import assert from 'node:assert/strict';
import {
  dispatchNvrPreparedDownload,
  extractWebdavAliasRoot,
  joinAliasRootAndFileServicePath,
  type NvrFlutterInAppWebViewLike,
  type NvrWindowBridgeEnv,
} from './nvrDownloadBridge';
import { NvrMediaSessionManager } from './nvrPlayer';

test('nvrDownloadBridge dispatches Android, Windows micro-app, and LAN browser downloads cleanly', async () => {
  const prepared = {
    fileServicePath: '/pool0/data/CameraRecordings/cam-1/clip.mp4',
    filename: 'clip.mp4',
    size: 4096,
    mtime: 1732900000,
    mimeType: 'video/mp4',
    browserDownloadUrl: 'media/recordings/rec-1/file?download=1&mode=compat_aac',
  };

  // Android WebView bridge
  const androidCalls: Array<{ name: string; data: Record<string, unknown> }> = [];
  const androidEnv = {
    hs_callHandler(name: string, data: Record<string, unknown>, cb?: (res: unknown) => void) {
      androidCalls.push({ name, data });
      cb?.({ code: 0 });
    },
  };
  const androidRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/plugin/10001/pluginhub/apps/nvr' },
    win: androidEnv,
  });
  assert.equal(androidRes.ok, true);
  assert.equal(androidRes.state, 'acknowledged');
  assert.equal(androidRes.dispatchedVia, 'android_normal_download');
  assert.equal(androidRes.fallbackBrowserUrl, null);
  assert.deepEqual(androidCalls, [{ name: 'normal_download', data: { pathList: [prepared.fileServicePath] } }]);

  // Windows micro-app bridge
  assert.equal(extractWebdavAliasRoot({ data: { webDAV: { alias_root: '/dav/sata0' } } }), '/dav/sata0');
  assert.equal(
    joinAliasRootAndFileServicePath('/dav/sata0/', '/pool0/data/CameraRecordings/cam-1/clip.mp4'),
    '/dav/sata0/pool0/data/CameraRecordings/cam-1/clip.mp4',
  );
  const dispatched: Array<Record<string, unknown>> = [];
  const winEnv = {
    __MICRO_APP_ENVIRONMENT__: true,
    __MICRO_APP_NAME__: 'pluginhub',
    microApp: {
      dispatch(payload: Record<string, unknown>) {
        dispatched.push(payload);
      },
    },
  };
  const winRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/plugin/10001/pluginhub/apps/nvr', assetBase: 'http://192.168.31.10/plugin/10001/pluginhub/' },
    win: winEnv,
    fetchImpl: async (url, init) => {
      assert.equal(url, 'http://192.168.31.10/cgi-bin/luci/filemgr/get_pool_info');
      assert.equal(init?.method, 'POST');
      assert.equal(init?.credentials, 'include');
      assert.equal(new Headers(init?.headers).get('Content-Type'), 'application/json');
      assert.equal(init?.body, '{}');
      return new Response(JSON.stringify({ data: { webDAV: { alias_root: '/dav/sata0' } } }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    },
  });
  assert.equal(winRes.ok, true);
  assert.equal(winRes.state, 'called');
  assert.equal(winRes.dispatchedVia, 'windows_micro_app');
  assert.equal(winRes.fallbackBrowserUrl, null);
  assert.deepEqual(dispatched, [{ params: { cmd: 'download', spath: [{
    name: prepared.filename, size: prepared.size, mtime: prepared.mtime,
    sPath: '/dav/sata0/pool0/data/CameraRecordings/cam-1/clip.mp4',
  }] } }]);

  // LAN browser streaming <a download>
  let clickedHref = '';
  let clickedDownload = '';
  const fakeAnchor = {
    href: '',
    download: '',
    rel: '',
    style: { display: '' },
    click() {
      clickedHref = this.href;
      clickedDownload = this.download;
    },
    remove() {},
  };
  const fakeDoc = {
    createElement: () => fakeAnchor,
    body: { appendChild: () => {} },
  } as unknown as Document;
  const lanRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/apps/nvr' },
    win: {
      document: fakeDoc,
      parent: new Proxy({}, { get() { throw new DOMException('Cross-origin frame', 'SecurityError'); } }),
    },
  });
  assert.equal(lanRes.ok, true);
  assert.equal(lanRes.dispatchedVia, 'browser_http');
  assert.equal(clickedHref, '/apps/nvr/media/recordings/rec-1/file?download=1&mode=compat_aac');
  assert.equal(clickedDownload, 'clip.mp4');
});

test('NvrMediaSessionManager caches, deduplicates, and renews 60s before expiry', async () => {
  let currentNowMs = 1_000_000;
  let calls = 0;
  const mgr = new NvrMediaSessionManager({
    refreshLeadMs: 60_000,
    nowMs: () => currentNowMs,
    requestSession: async () => {
      calls += 1;
      const expSec = 601; // NAS clock is unrelated to the client monotonic clock.
      return {
        ok: true,
        data: { expiresAt: expSec, ttlSec: 600, mediaBasePath: '/apps/nvr/media/' },
        error: null,
      };
    },
  });

  const ctx = {
    pluginId: 'nvr' as const,
    basePath: '/apps/nvr',
    marketPath: '/',
    sessionToken: 's',
    csrfToken: 'c',
    sessionHeaderName: 'X-Nvr-Session',
  };

  // Deduplicates concurrent calls
  const [a, b] = await Promise.all([mgr.ensureSession(ctx), mgr.ensureSession(ctx)]);
  assert.equal(a.ok && b.ok, true);
  assert.equal(calls, 1);

  // Within valid window (>60s left) -> cached
  currentNowMs += 500_000;
  await mgr.ensureSession(ctx);
  assert.equal(calls, 1);

  // Within 60s of expiry -> renews
  currentNowMs += 50_000;
  await mgr.ensureSession(ctx);
  assert.equal(calls, 2);
});



test('Android callback timeout reports an unconfirmed call without dispatching a second download', async () => {
  let calls = 0;
  const result = await dispatchNvrPreparedDownload({
    prepared: { fileServicePath: '/pool0/data/CameraRecordings/clip.mp4', filename: 'clip.mp4', size: 100,
      mtime: 1, mimeType: 'video/mp4', browserDownloadUrl: 'media/recordings/clip/file?download=1' },
    ctx: { basePath: '/apps/nvr' },
    win: { hs_callHandler() { calls += 1; } },
  });
  assert.equal(calls, 1);
  assert.equal(result.state, 'called');
  assert.equal(result.dispatchedVia, 'android_normal_download');
  assert.equal(result.fallbackBrowserUrl, null);
  assert.match(result.message, /尚未收到确认/);
  assert.doesNotMatch(result.message, /下载成功|已提交至/);
});

test('media sessions cannot carry a stale grant across a changed host or parent session', async () => {
  const resolvers: Array<(value: { ok: boolean; data: { expiresAt: number; ttlSec: number; mediaBasePath: string }; error: null }) => void> = [];
  const mgr = new NvrMediaSessionManager({ nowMs: () => 1000,
    requestSession: async () => new Promise((resolve) => resolvers.push(resolve)),
  });
  const ctx = { pluginId: 'nvr' as const, basePath: '/apps/nvr', marketPath: '/', sessionToken: 'old',
    csrfToken: 'c', sessionHeaderName: 'X-Nvr-Session', assetBase: 'https://first.example/' };
  const old = mgr.ensureSession(ctx);
  const next = mgr.ensureSession({ ...ctx, sessionToken: 'new', assetBase: 'https://second.example/' });
  resolvers[0]({ ok: true, data: { expiresAt: 601, ttlSec: 600, mediaBasePath: '/old/' }, error: null });
  assert.equal((await old).ok, false);
  resolvers[1]({ ok: true, data: { expiresAt: 601, ttlSec: 600, mediaBasePath: '/new/' }, error: null });
  assert.equal((await next).ok, true);
  assert.equal(mgr.currentSession?.mediaBasePath, '/new/');
});


test('Android Flutter/WebView download bridges handle parent iframe chaining, _callHandler, JSON errors, and block unsafe browser fallback', async () => {
  const prepared = {
    fileServicePath: '/pool0/data/CameraRecordings/cam-1/clip.mp4',
    filename: 'clip.mp4',
    size: 4096,
    mtime: 1732900000,
    mimeType: 'video/mp4',
    browserDownloadUrl: 'media/recordings/rec-1/file?download=1&mode=original',
  };

  // 1. flutter_inappwebview.callHandler hosted on parent WebView window (iframe market case)
  const unrelatedCallbacks: Array<{ response: unknown; requestId: unknown }> = [];
  const flutterCalls: Array<unknown[]> = [];
  const parentWin: NvrWindowBridgeEnv = {
    hs_appCallBackToWeb(response, requestId) {
      unrelatedCallbacks.push({ response, requestId });
    },
    flutter_inappwebview: {
      callHandler(name: string, ...args: unknown[]) {
        flutterCalls.push([name, ...args]);
        const reqId = String(args[2] ?? '');
        queueMicrotask(() => {
          if (flutterCalls.length === 1) {
            parentWin.hs_appCallBackToWeb?.('{"code":0}', reqId);
          } else if (flutterCalls.length === 2) {
            parentWin.hs_appCallBackToWeb?.('{"code":-1,"msg":"denied"}', reqId);
          }
        });
        return flutterCalls.length === 3 ? -1 : 0;
      },
    },
  };
  const childWin: NvrWindowBridgeEnv = { parent: parentWin };

  const okRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/plugin/u10001/pluginhub/apps/nvr' },
    win: childWin,
  });
  assert.equal(okRes.ok, true);
  assert.equal(okRes.state, 'acknowledged');
  assert.equal(okRes.dispatchedVia, 'android_normal_download');
  assert.equal(okRes.fallbackBrowserUrl, null);
  assert.deepEqual(flutterCalls[0], [
    'hs_webCallAppHandler',
    'normal_download',
    { pathList: [prepared.fileServicePath] },
    '1',
  ]);

  // Chained callback still forwards unrelated request IDs to the prior handler.
  parentWin.hs_appCallBackToWeb?.({ code: 0 }, 'other-99');
  assert.deepEqual(unrelatedCallbacks, [{ response: { code: 0 }, requestId: 'other-99' }]);

  const jsonErrRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/plugin/u10001/pluginhub/apps/nvr' },
    win: childWin,
  });
  assert.equal(jsonErrRes.ok, false);
  assert.equal(jsonErrRes.state, 'failed');
  assert.equal(jsonErrRes.dispatchedVia, 'none');
  assert.equal(jsonErrRes.fallbackBrowserUrl, null);

  const rejectStartMs = Date.now();
  const rejectRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/plugin/u10001/pluginhub/apps/nvr' },
    win: childWin,
  });
  assert.equal(rejectRes.ok, false);
  assert.equal(rejectRes.state, 'failed');
  assert.equal(rejectRes.fallbackBrowserUrl, null);
  assert.equal(Date.now() - rejectStartMs < 500, true);

  // 2. flutter_inappwebview._callHandler fallback cleans up temporary callback slots
  let rawSlotPresentDuringCall = false;
  let capturedRawCallId = -1;
  let capturedArgsJson = '';
  const rawBridge: NvrFlutterInAppWebViewLike = {
    _callHandler(handlerName: string, callHandlerId: number, argsJson: string) {
      assert.equal(handlerName, 'hs_webCallAppHandler');
      capturedRawCallId = callHandlerId;
      capturedArgsJson = argsJson;
      rawSlotPresentDuringCall = typeof rawBridge[callHandlerId] === 'function';
      queueMicrotask(() => {
        rawBridge[callHandlerId]?.(0);
        rawEnv.hs_appCallBackToWeb?.({ code: 0 }, '1');
      });
    },
  };
  const rawEnv: NvrWindowBridgeEnv = { flutter_inappwebview: rawBridge };
  const rawRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/plugin/u10001/xmhubnvr' },
    win: rawEnv,
  });
  assert.equal(rawSlotPresentDuringCall, true);
  assert.equal(Object.prototype.hasOwnProperty.call(rawBridge, capturedRawCallId), false);
  assert.deepEqual(JSON.parse(capturedArgsJson), ['normal_download', { pathList: [prepared.fileServicePath] }, '1']);
  assert.equal(rawRes.ok, true);
  assert.equal(rawRes.state, 'acknowledged');
  assert.equal(rawRes.fallbackBrowserUrl, null);

  // 3. android_webview legacy transport stringifies the payload argument
  const awCalls: Array<unknown[]> = [];
  const awEnv: NvrWindowBridgeEnv = {
    android_webview: {
      callHandler(name: string, ...args: unknown[]) {
        awCalls.push([name, ...args]);
        queueMicrotask(() => awEnv.hs_appCallBackToWeb?.({ code: 0 }, String(args[2] ?? '')));
        return 0;
      },
    },
  };
  const awRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/plugin/u10001/xmhubnvr' },
    win: awEnv,
  });
  assert.equal(awRes.ok, true);
  assert.equal(awRes.state, 'acknowledged');
  assert.deepEqual(awCalls[0], [
    'hs_webCallAppHandler',
    'normal_download',
    JSON.stringify({ pathList: [prepared.fileServicePath] }),
    '1',
  ]);

  // 4. Mobile App WebView without any native bridge blocks <a download> jump to external browser
  let anchorClicks = 0;
  const noBridgeDoc = {
    createElement: () => ({ href: '', download: '', rel: '', style: { display: '' }, click() { anchorClicks += 1; }, remove() {} }),
    body: { appendChild: () => {} },
  } as unknown as Document;
  for (const mobileEnv of [
    { location: { pathname: '/plugin/u10001/xmhubnvr/' }, document: noBridgeDoc },
    { navigator: { userAgent: 'Mozilla/5.0 (Linux; Android 14; wv) AppleWebKit/537.36 XiaomiSmartStorage' }, document: noBridgeDoc },
  ] satisfies NvrWindowBridgeEnv[]) {
    const blockedRes = await dispatchNvrPreparedDownload({
      prepared,
      ctx: { basePath: '/plugin/u10001/xmhubnvr' },
      win: mobileEnv,
    });
    assert.equal(blockedRes.ok, false);
    assert.equal(blockedRes.state, 'failed');
    assert.equal(blockedRes.platform, 'mobile_app_webview');
    assert.equal(blockedRes.dispatchedVia, 'none');
    assert.equal(blockedRes.fallbackBrowserUrl, null);
  }
  assert.equal(anchorClicks, 0);

  // 5. Desktop micro-app finds microApp.dispatch and __MICRO_APP_PUBLIC_PATH__ on proxyWindow
  const desktopDispatched: Array<Record<string, unknown>> = [];
  const desktopEnv: NvrWindowBridgeEnv = {
    __MICRO_APP_ENVIRONMENT__: true,
    proxyWindow: {
      __MICRO_APP_PUBLIC_PATH__: 'http://192.168.31.10/plugin/10001/pluginhub/',
      microApp: {
        dispatch(payload: Record<string, unknown>) {
          desktopDispatched.push(payload);
        },
      },
    },
  };
  const desktopRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/plugin/10001/pluginhub/apps/nvr' },
    win: desktopEnv,
    fetchImpl: async (url) => {
      assert.equal(url, 'http://192.168.31.10/cgi-bin/luci/filemgr/get_pool_info');
      return new Response(JSON.stringify({ data: { webDAV: { alias_root: '/dav/sata0' } } }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    },
  });
  assert.equal(desktopRes.ok, true);
  assert.equal(desktopRes.dispatchedVia, 'windows_micro_app');
  assert.equal(desktopRes.fallbackBrowserUrl, null);
  assert.equal(desktopDispatched.length, 1);

  // 6. Desktop micro-app hides direct HTTP fallback on pool-info/bridge failures and enforces App-only capabilities
  let blockedDesktopClicks = 0;
  const desktopDoc = {
    createElement: () => ({ href: '', download: '', rel: '', style: { display: '' }, click() { blockedDesktopClicks += 1; }, remove() {} }),
    body: { appendChild: () => {} },
  } as unknown as Document;

  const missingAliasRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/plugin/10001/pluginhub/apps/nvr' },
    capabilities: {
      downloadBridge: { androidNormalDownload: true, windowsMicroApp: true, browserHttp: false },
    },
    win: { ...desktopEnv, document: desktopDoc },
    fetchImpl: async () => new Response(JSON.stringify({ data: {} }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    }),
  });
  assert.equal(missingAliasRes.ok, false);
  assert.equal(missingAliasRes.platform, 'desktop_micro_app');
  assert.equal(missingAliasRes.dispatchedVia, 'none');
  assert.equal(missingAliasRes.fallbackBrowserUrl, null);

  const failedFetchRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/plugin/10001/pluginhub/apps/nvr' },
    capabilities: {
      downloadBridge: { androidNormalDownload: true, windowsMicroApp: true, browserHttp: false },
    },
    win: { ...desktopEnv, document: desktopDoc },
    fetchImpl: async () => {
      throw new Error('network error');
    },
  });
  assert.equal(failedFetchRes.ok, false);
  assert.equal(failedFetchRes.platform, 'desktop_micro_app');
  assert.equal(failedFetchRes.dispatchedVia, 'none');
  assert.equal(failedFetchRes.fallbackBrowserUrl, null);

  const electronNoBridgeEnv: NvrWindowBridgeEnv = {
    navigator: { userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Electron/35.7.2 Chrome/134.0.0.0' },
    location: { protocol: 'file:', pathname: '/C:/plugin/10001/pluginhub/apps/nvr/' },
    document: desktopDoc,
  };
  const electronBlockedRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/plugin/10001/pluginhub/apps/nvr' },
    capabilities: {
      downloadBridge: { androidNormalDownload: true, windowsMicroApp: true, browserHttp: false },
    },
    win: electronNoBridgeEnv,
  });
  assert.equal(electronBlockedRes.ok, false);
  assert.equal(electronBlockedRes.platform, 'desktop_micro_app');
  assert.equal(electronBlockedRes.dispatchedVia, 'none');
  assert.equal(electronBlockedRes.fallbackBrowserUrl, null);

  const appGatewayDeniedRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/apps/nvr' },
    capabilities: {
      downloadBridge: { androidNormalDownload: true, windowsMicroApp: true, browserHttp: false },
    },
    win: { document: desktopDoc },
  });
  assert.equal(appGatewayDeniedRes.ok, false);
  assert.equal(appGatewayDeniedRes.dispatchedVia, 'none');
  assert.equal(appGatewayDeniedRes.fallbackBrowserUrl, null);
  assert.equal(blockedDesktopClicks, 0);

  // 7. Server-confirmed LAN panel session allows browser HTTP download even under /plugin/.../pluginhub prefix
  let lanPanelHref = '';
  const lanPanelDoc = {
    createElement: () => ({ href: '', download: '', rel: '', style: { display: '' }, click() { lanPanelHref = this.href; }, remove() {} }),
    body: { appendChild: () => {} },
  } as unknown as Document;
  const lanPanelRes = await dispatchNvrPreparedDownload({
    prepared,
    ctx: { basePath: '/plugin/u10001/pluginhub/apps/nvr' },
    capabilities: {
      downloadBridge: { androidNormalDownload: false, windowsMicroApp: false, browserHttp: true },
    },
    win: { document: lanPanelDoc },
  });
  assert.equal(lanPanelRes.ok, true);
  assert.equal(lanPanelRes.platform, 'lan_browser');
  assert.equal(lanPanelRes.dispatchedVia, 'browser_http');
  assert.equal(lanPanelRes.fallbackBrowserUrl, '/plugin/u10001/pluginhub/apps/nvr/media/recordings/rec-1/file?download=1&mode=original');
  assert.equal(lanPanelHref, '/plugin/u10001/pluginhub/apps/nvr/media/recordings/rec-1/file?download=1&mode=original');
});

