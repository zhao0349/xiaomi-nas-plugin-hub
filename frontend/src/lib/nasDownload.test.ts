import assert from 'node:assert/strict';
import { resolveObjectURL } from 'node:buffer';
import test from 'node:test';
import {
  dispatchNasDownload,
  type NasWindowBridgeEnv,
} from './nasDownload.ts';

function createFakeDom(clickedOut: Array<{ href: string; download: string }>): Document {
  const appended: unknown[] = [];
  return {
    body: {
      appendChild(el: unknown) {
        appended.push(el);
        return el;
      },
      removeChild(el: unknown) {
        return el;
      },
    } as unknown as HTMLElement,
    createElement(tag: string) {
      assert.equal(tag, 'a');
      const el = {
        href: '',
        download: '',
        rel: '',
        style: { display: '' },
        click() {
          clickedOut.push({ href: el.href, download: el.download });
        },
        remove() {},
      };
      return el as unknown as HTMLAnchorElement;
    },
  } as unknown as Document;
}

test('dispatchNasDownload routes lan_browser through direct HTTP or Blob without calling prepareNativeFile', async () => {
  const clicked: Array<{ href: string; download: string }> = [];
  const doc = createFakeDom(clicked);
  const win = {
    location: { pathname: '/', protocol: 'https:', origin: 'https://192.168.31.10:18443' },
    document: doc,
  } as unknown as NasWindowBridgeEnv;

  let prepareCalls = 0;
  const httpRes = await dispatchNasDownload({
    filename: 'diag.json',
    browserDownloadUrl: 'api/diagnostics/download?includeLogs=1',
    capabilities: { androidNormalDownload: false, windowsMicroApp: false, browserHttp: true },
    ctx: { basePath: '' },
    win,
    prepareNativeFile: async () => {
      prepareCalls += 1;
      throw new Error('should not be called on lan_browser');
    },
  });
  assert.equal(httpRes.ok, true);
  assert.equal(httpRes.dispatchedVia, 'browser_http');
  assert.equal(prepareCalls, 0);
  assert.deepEqual(clicked, [
    { href: 'api/diagnostics/download?includeLogs=1', download: 'diag.json' },
  ]);

  const origCreate = URL.createObjectURL;
  const origRevoke = URL.revokeObjectURL;
  const revoked: string[] = [];
  URL.createObjectURL = () => 'blob:https://192.168.31.10:18443/mock-png';
  URL.revokeObjectURL = (u: string) => {
    revoked.push(u);
  };
  try {
    clicked.length = 0;
    const blobRes = await dispatchNasDownload({
      filename: 'snap.png',
      blob: new Blob([new Uint8Array([1, 2, 3])], { type: 'image/png' }),
      capabilities: { androidNormalDownload: false, windowsMicroApp: false, browserHttp: true },
      ctx: { basePath: '/apps/nvr' },
      win,
      prepareNativeFile: async () => {
        prepareCalls += 1;
        throw new Error('should not be called on lan_browser');
      },
    });
    assert.equal(blobRes.ok, true);
    assert.equal(blobRes.dispatchedVia, 'browser_blob');
    assert.equal(prepareCalls, 0);
    assert.deepEqual(clicked, [
      { href: 'blob:https://192.168.31.10:18443/mock-png', download: 'snap.png' },
    ]);
  } finally {
    URL.createObjectURL = origCreate;
    URL.revokeObjectURL = origRevoke;
    void revoked;
  }
});

test('browser preparation saves the returned file or reports its error without starting a download', async (t) => {
  const clicked: Array<{ href: string; download: string }> = [];
  const options = {
    win: { location: { pathname: '/', protocol: 'https:' }, document: createFakeDom(clicked) },
    filename: 'preview.zip',
    prepareNativeFile: t.mock.fn(async () => { throw new Error('unexpected native preparation'); }),
  };
  const saved = await dispatchNasDownload({
    ...options, prepareBrowserFile: async () => ({ blob: new Blob(['exported bytes']), filename: 'export.zip' }),
  });
  assert.equal(saved.ok, true);
  assert.equal(saved.dispatchedVia, 'browser_blob');
  assert.equal(clicked.length, 1);
  assert.equal(clicked[0].download, 'export.zip');
  assert.equal(await resolveObjectURL(clicked[0].href)?.text(), 'exported bytes');

  const failed = await dispatchNasDownload({
    ...options, prepareBrowserFile: async () => { throw new Error('export unavailable'); },
  });
  assert.deepEqual(failed, {
    ok: false, state: 'failed', platform: 'lan_browser', dispatchedVia: 'none',
    message: 'export unavailable', error: 'export unavailable', fallbackBrowserUrl: null,
  });
  assert.equal(clicked.length, 1);
  assert.equal(options.prepareNativeFile.mock.callCount(), 0);
});

test('dispatchNasDownload checks mobile bridge before lazy prepareNativeFile and blocks fallback', async (t) => {
  const prepareBrowserFile = t.mock.fn(async () => ({ blob: new Blob(), filename: 'unused.zip' }));
  let prepareCalls = 0;
  const missingBridgeWin = {
    location: { pathname: '/plugin/10001/pluginhub/', protocol: 'https:' },
    navigator: { userAgent: 'XiaomiSmartStorage Android WebView' },
  } as unknown as NasWindowBridgeEnv;

  const missingRes = await dispatchNasDownload({
    filename: 'diag.json',
    browserDownloadUrl: 'api/diagnostics/download?includeLogs=1',
    capabilities: { androidNormalDownload: true, windowsMicroApp: true, browserHttp: false },
    ctx: { basePath: '/plugin/10001/pluginhub' },
    win: missingBridgeWin,
    clientUnavailableHint: '请改用「复制内容」。',
    prepareNativeFile: async () => {
      prepareCalls += 1;
      return {
        fileServicePath: '/pool0/data/PluginHub-Exports/diagnostics/diag.json',
        filename: 'diag.json',
        size: 100,
        mtime: 1,
      };
    },
  });
  assert.equal(missingRes.ok, false);
  assert.equal(missingRes.dispatchedVia, 'none');
  assert.equal(missingRes.fallbackBrowserUrl, null);
  assert.equal(prepareCalls, 0);
  assert.ok(missingRes.message.includes('请改用「复制内容」'));

  const sentCalls: Array<{ name: string; data: unknown }> = [];
  const androidWin = {
    location: { pathname: '/plugin/10001/pluginhub/', protocol: 'https:' },
    hs_callHandler(name: string, data: Record<string, unknown>, cb?: (res: unknown) => void) {
      sentCalls.push({ name, data });
      cb?.({ code: 0 });
    },
  } as unknown as NasWindowBridgeEnv;

  const okRes = await dispatchNasDownload({
    filename: 'diag.json',
    browserDownloadUrl: 'api/diagnostics/download?includeLogs=1',
    capabilities: { androidNormalDownload: true, windowsMicroApp: true, browserHttp: false },
    ctx: { basePath: '/plugin/10001/pluginhub' },
    win: androidWin,
    prepareBrowserFile,
    prepareNativeFile: async () => {
      prepareCalls += 1;
      return {
        fileServicePath: '/pool0/data/PluginHub-Exports/diagnostics/diag.json',
        filename: 'diag.json',
        size: 256,
        mtime: 1234,
      };
    },
  });
  assert.equal(prepareBrowserFile.mock.callCount(), 0);
  assert.equal(okRes.ok, true);
  assert.equal(okRes.state, 'acknowledged');
  assert.equal(okRes.dispatchedVia, 'android_normal_download');
  assert.equal(prepareCalls, 1);
  assert.deepEqual(sentCalls, [
    {
      name: 'normal_download',
      data: { pathList: ['/pool0/data/PluginHub-Exports/diagnostics/diag.json'] },
    },
  ]);
});

test('dispatchNasDownload verifies desktop get_pool_info before prepareNativeFile and blocks browserHttp=false fallback', async (t) => {
  const prepareBrowserFile = t.mock.fn(async () => ({ blob: new Blob(), filename: 'unused.zip' }));
  let prepareCalls = 0;
  const dispatched: unknown[] = [];
  const desktopWin = {
    __MICRO_APP_ENVIRONMENT__: true,
    __MICRO_APP_PUBLIC_PATH__: 'https://192.168.31.10/plugin/10001/pluginhub/',
    microApp: {
      dispatch(payload: Record<string, unknown>) {
        dispatched.push(payload);
      },
    },
  } as unknown as NasWindowBridgeEnv;

  const failPoolRes = await dispatchNasDownload({
    filename: 'snap.png',
    blob: new Blob([new Uint8Array([1])], { type: 'image/png' }),
    capabilities: { androidNormalDownload: true, windowsMicroApp: true, browserHttp: false },
    ctx: { basePath: '/plugin/10001/xmhubnvr', assetBase: 'https://192.168.31.10/plugin/10001/xmhubnvr/' },
    win: desktopWin,
    fetchImpl: async () => new Response('{}', { status: 200 }),
    prepareNativeFile: async () => {
      prepareCalls += 1;
      return {
        fileServicePath: '/pool0/data/PluginHub-Exports/nvr-snapshots/snap.png',
        filename: 'snap.png',
        size: 128,
        mtime: 500,
      };
    },
  });
  assert.equal(failPoolRes.ok, false);
  assert.equal(prepareCalls, 0);
  assert.equal(dispatched.length, 0);

  const okDesktopRes = await dispatchNasDownload({
    filename: 'snap.png',
    blob: new Blob([new Uint8Array([1])], { type: 'image/png' }),
    capabilities: { androidNormalDownload: true, windowsMicroApp: true, browserHttp: false },
    ctx: { basePath: '/plugin/10001/xmhubnvr', assetBase: 'https://192.168.31.10/plugin/10001/xmhubnvr/' },
    win: desktopWin,
    prepareBrowserFile,
    fetchImpl: async (url) => {
      assert.equal(url, 'https://192.168.31.10/cgi-bin/luci/filemgr/get_pool_info');
      return new Response(JSON.stringify({ data: { webDAV: { alias_root: '/dav/sata0' } } }), { status: 200 });
    },
    prepareNativeFile: async () => {
      prepareCalls += 1;
      return {
        fileServicePath: '/pool0/data/PluginHub-Exports/nvr-snapshots/snap.png',
        filename: 'snap.png',
        size: 128,
        mtime: 500,
      };
    },
  });
  assert.equal(okDesktopRes.ok, true);
  assert.equal(okDesktopRes.dispatchedVia, 'windows_micro_app');
  assert.equal(prepareCalls, 1);
  assert.deepEqual(dispatched, [
    {
      params: {
        cmd: 'download',
        spath: [
          {
            name: 'snap.png',
            mtime: 500,
            size: 128,
            sPath: '/dav/sata0/pool0/data/PluginHub-Exports/nvr-snapshots/snap.png',
          },
        ],
      },
    },
  ]);

  const blockedRes = await dispatchNasDownload({
    filename: 'diag.json',
    browserDownloadUrl: 'api/diagnostics/download?includeLogs=0',
    capabilities: { androidNormalDownload: true, windowsMicroApp: true, browserHttp: false },
    ctx: { basePath: '' },
    win: { location: { pathname: '/', protocol: 'https:' } } as unknown as NasWindowBridgeEnv,
    prepareBrowserFile,
  });
  assert.equal(prepareBrowserFile.mock.callCount(), 0);
  assert.equal(blockedRes.ok, false);
  assert.equal(blockedRes.dispatchedVia, 'none');
  assert.equal(blockedRes.fallbackBrowserUrl, null);
});

test('unanswered Flutter bridge releases its native callback when download acknowledgement times out', async () => {
  let slot = -1;
  const bridge = { _callHandler(_name: string, id: number) { slot = id; } };
  const result = await dispatchNasDownload({
    filename: 'diag.json', nativeFile: { fileServicePath: '/pool0/data/diag.json', filename: 'diag.json', size: 1, mtime: 1 },
    capabilities: { androidNormalDownload: true, browserHttp: false },
    win: { location: { pathname: '/plugin/10001/pluginhub/', protocol: 'https:' }, flutter_inappwebview: bridge },
  });
  assert.equal(result.state, 'called');
  assert.ok(slot >= 0);
  assert.equal(Object.prototype.hasOwnProperty.call(bridge, slot), false);
});
