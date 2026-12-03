import test from 'node:test';
import assert from 'node:assert/strict';
import {
  resolveHubBasePrefix,
  buildHubResourceUrl,
  buildLanLoginPayload,
  resolveLanLogoutOutcome,
  detectFrontendHostChannel,
  detectHostEnvironment,
  detectRuntimeCapabilities,
  computeDesktopScrollViewportHeight,
  formatHostChannelLabel,
} from './navigation';

test('resolveHubBasePrefix prefers valid injected /plugin/ prefix and strips trailing slash', () => {
  assert.equal(
    resolveHubBasePrefix('/C:/plugin/10001/pluginhub/index.html', '/plugin/10001/pluginhub/'),
    '/plugin/10001/pluginhub',
  );
  assert.equal(
    resolveHubBasePrefix('/index.html', '__COMMUNITY_BASE_PATH__'),
    '',
  );
});

test('resolveHubBasePrefix strips Windows Electron drive prefix from pathname and injectedPrefix', () => {
  const paths = [
    '/plugin/10001/pluginhub/index.html',
    '/C:/plugin/10001/pluginhub/index.html',
    '/D:/plugin/u10001/pluginhub',
  ];
  assert.deepEqual(
    paths.map((p) => buildHubResourceUrl(resolveHubBasePrefix(p, '__COMMUNITY_BASE_PATH__'), 'api/catalog')),
    [
      '/plugin/10001/pluginhub/api/catalog',
      '/plugin/10001/pluginhub/api/catalog',
      '/plugin/u10001/pluginhub/api/catalog',
    ],
  );
  assert.equal(
    resolveHubBasePrefix('/C:/plugin/10001/pluginhub/index.html', '/C:/plugin/10001/pluginhub/'),
    '/plugin/10001/pluginhub',
  );
  assert.equal(resolveHubBasePrefix('/C:/index.html', '__COMMUNITY_BASE_PATH__'), '');
});

test('buildHubResourceUrl resolves relative paths when prefix is empty (direct LAN root) and blocks drive/traversal escapes', () => {
  assert.equal(buildHubResourceUrl('', 'api/catalog'), './api/catalog');
  assert.equal(buildHubResourceUrl('', '/catalog/icons/devicemanager.png'), './catalog/icons/devicemanager.png');
  assert.equal(
    buildHubResourceUrl('/C:/plugin/10001/pluginhub/', 'api/catalog'),
    '/plugin/10001/pluginhub/api/catalog',
  );
  for (const unsafeRel of [
    '../etc/passwd',
    'catalog/%2e%2e/secret',
    'catalog\\icon.png',
    '//evil.example/api/catalog',
    'https://evil.example/api/catalog',
    '/C:/plugin/10001/pluginhub/api/catalog',
  ]) {
    assert.throws(() => buildHubResourceUrl('/plugin/10001/pluginhub', unsafeRel), /Invalid Hub resource path/);
  }
  assert.throws(() => buildHubResourceUrl('/plugin/10001/../pluginhub', 'api/catalog'), /Invalid Hub base prefix/);
});

test('detectRuntimeCapabilities does not disable backdropBlur merely because host is app-embedded', () => {
  const caps = detectRuntimeCapabilities(
    {
      isSecureContext: true,
      location: { pathname: '/C:/plugin/10001/pluginhub/index.html' },
      __MICRO_APP_ENVIRONMENT__: true,
      navigator: { clipboard: { writeText: () => Promise.resolve() } },
      matchMedia: () => ({ matches: false }),
    },
    (prop) => prop === 'backdrop-filter',
  );
  assert.equal(caps.entryMode, 'app-embedded');
  assert.equal(caps.backdropBlur, 'supported');
  assert.equal(caps.clipboardWrite, 'supported');
  assert.equal(caps.directoryPicker, 'unsupported');
});

test('detectRuntimeCapabilities marks clipboard and directoryPicker as insecure_context on HTTP LAN', () => {
  const caps = detectRuntimeCapabilities(
    {
      isSecureContext: false,
      location: { pathname: '/' },
      navigator: { clipboard: { writeText: () => Promise.resolve() } },
      showDirectoryPicker: () => Promise.resolve(),
    },
    () => true,
  );
  assert.equal(detectHostEnvironment({ location: { pathname: '/' } }), 'lan-direct');
  assert.equal(caps.entryMode, 'lan-direct');
  assert.equal(caps.clipboardWrite, 'insecure_context');
  assert.equal(caps.directoryPicker, 'insecure_context');
});

test('buildLanLoginPayload preserves password whitespace while trimming userId', () => {
  assert.deepEqual(
    buildLanLoginPayload(' u10001 ', '  Passphrase#2026!  '),
    {
      userId: 'u10001',
      password: '  Passphrase#2026!  ',
    },
  );
  assert.deepEqual(
    buildLanLoginPayload('u10001', ' leading-only-secret'),
    {
      userId: 'u10001',
      password: ' leading-only-secret',
    },
  );
  assert.equal(buildLanLoginPayload('u10001', '    '), null);
  assert.equal(buildLanLoginPayload('   ', 'valid-password'), null);
});

test('resolveLanLogoutOutcome only confirms logout on server 2xx ok=true or 401 expired session', () => {
  const okRes = resolveLanLogoutOutcome({ httpStatus: 200, payloadOk: true });
  assert.equal(okRes.confirmed, true);
  assert.equal(okRes.clearLocalSession, true);
  assert.equal(okRes.message, '已退出局域网管理会话');

  const expiredRes = resolveLanLogoutOutcome({ httpStatus: 401, payloadOk: false });
  assert.equal(expiredRes.confirmed, true);
  assert.equal(expiredRes.clearLocalSession, true);
  assert.match(expiredRes.message, /已失效/);

  const netErr = resolveLanLogoutOutcome({ networkError: true });
  assert.equal(netErr.confirmed, false);
  assert.equal(netErr.clearLocalSession, false);
  assert.match(netErr.message, /重试/);

  const server503 = resolveLanLogoutOutcome({
    httpStatus: 503,
    payloadOk: false,
    serverError: '撤销记录写入失败',
  });
  assert.equal(server503.confirmed, false);
  assert.equal(server503.clearLocalSession, false);
  assert.match(server503.message, /撤销记录写入失败/);
  assert.match(server503.message, /重试/);

  const malformed200 = resolveLanLogoutOutcome({ httpStatus: 200, payloadOk: null });
  assert.equal(malformed200.confirmed, false);
  assert.equal(malformed200.clearLocalSession, false);
});

test('detectFrontendHostChannel distinguishes desktop_micro_app, mobile_app_webview, and lan_browser', () => {
  assert.equal(
    detectFrontendHostChannel({
      location: { pathname: '/plugin/10001/pluginhub/index.html', protocol: 'file:' },
      __MICRO_APP_ENVIRONMENT__: true,
    }),
    'desktop_micro_app',
  );
  assert.equal(
    detectFrontendHostChannel({
      location: { pathname: '/C:/plugin/10001/pluginhub/index.html' },
    }),
    'desktop_micro_app',
  );
  assert.equal(
    detectFrontendHostChannel({
      location: { pathname: '/plugin/10001/pluginhub/index.html', protocol: 'https:' },
    }),
    'mobile_app_webview',
  );
  // A pinned NVR, the market it returns to, and the NVR reopened from that market.
  for (const path of [
    '/plugin/u10001/xmhubnvr/index.html',
    '/plugin/u10001/pluginhub/',
    '/plugin/u10001/pluginhub/apps/nvr/index.html',
    '/plugin/10001/xmhub115sync/',
  ]) {
    assert.equal(detectFrontendHostChannel({ location: { pathname: path } }), 'mobile_app_webview');
  }
  // Some embedded pages expose the shell URL. Use the prefix supplied with the plugin HTML.
  const embeddedPage = (prefix: string) => ({
    location: { pathname: '/index.html', protocol: 'https:' },
    document: { querySelector: (selector: string) => selector === 'meta[name="plugin-base-path"]'
      ? { getAttribute: (name: string) => name === 'content' ? prefix : null } : null },
  });
  assert.equal(detectFrontendHostChannel(embeddedPage('/plugin/u10001/xmhubnvr')), 'mobile_app_webview');
  assert.equal(detectFrontendHostChannel({
    ...embeddedPage('/plugin/u10001/xmhubnvr'), __MICRO_APP_ENVIRONMENT__: true,
  }), 'desktop_micro_app');
  assert.equal(detectFrontendHostChannel(embeddedPage('/apps/nvr')), 'lan_browser');
  assert.equal(
    detectFrontendHostChannel({
      location: { pathname: '/', protocol: 'https:' },
    }),
    'lan_browser',
  );
});

test('computeDesktopScrollViewportHeight bounds desktop micro-app scrollport cleanly', () => {
  assert.equal(computeDesktopScrollViewportHeight(900, 0), 900);
  assert.equal(computeDesktopScrollViewportHeight(900, 52.4), 847);
  assert.equal(computeDesktopScrollViewportHeight(900, -18), 900);
  assert.equal(computeDesktopScrollViewportHeight(360, 120), 240);
  assert.equal(computeDesktopScrollViewportHeight(342, 32, 1.25), 248);
  assert.equal(computeDesktopScrollViewportHeight(0, 0), 0);
  assert.equal(formatHostChannelLabel('desktop_micro_app'), '小米桌面客户端');
  assert.equal(formatHostChannelLabel('mobile_app_webview'), '小米手机端');
  assert.equal(formatHostChannelLabel('lan_browser'), '局域网直连');
});
