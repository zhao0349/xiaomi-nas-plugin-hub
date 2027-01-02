import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { parseHashRoute } from '../src/routes.ts';
import { DemoBackendRouter } from '../src/mocks/router.ts';
import {
  classifyDemoAnchorInterception,
  classifyDemoWindowOpen,
  createDemoReservedPopup,
  resolveDemoImageDataUrl,
  syncDemoWorkbenchContexts,
  type DemoAssetIconMap,
} from '../src/runtime/installDemoRuntime.ts';
import {
  closeReservedXiaomiAuthPopup,
  navigateReservedXiaomiAuthPopup,
  reserveXiaomiAuthPopup,
} from '../../frontend/src/components/XiaomiAccountLoginModal.tsx';
import { resolveWorkbenchRuntimeContext } from '../../frontend/src/lib/workbenchClient.ts';
import { STANDALONE_WORKBENCH_PLUGIN_IDS } from '../../frontend/src/lib/pluginWorkbenches.ts';

const DEMO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

test('Hash routing, image data URL rewriting, inline contexts, and built dist invariants', () => {
  assert.equal(parseHashRoute('#/dockerctl'), 'dockerctl');
  assert.equal(parseHashRoute('#/unknown-plugin'), 'market');
  assert.equal(parseHashRoute(''), 'market');

  const testIcons: DemoAssetIconMap = {
    hubIconDataUrl: 'data:image/png;base64,HUB',
    pluginIconDataUrls: {
      nvr: 'data:image/svg+xml;base64,NVR',
      motrix: 'data:image/png;base64,MOTRIX',
      devicemanager: 'data:image/svg+xml;base64,DM',
    },
    resolveWebAppIcon: (key) => (key === 'xmhubweb12099' ? 'data:image/png;base64,CUSTOMWA' : null),
  };
  assert.equal(resolveDemoImageDataUrl('./icon.png', testIcons), 'data:image/png;base64,HUB');
  assert.equal(resolveDemoImageDataUrl('./catalog/icons/nvr.png', testIcons), 'data:image/svg+xml;base64,NVR');
  assert.equal(resolveDemoImageDataUrl('./catalog/webapp-icons/xmhubweb12001.png?v=1', testIcons), 'data:image/png;base64,HUB');
  assert.equal(resolveDemoImageDataUrl('./catalog/webapp-icons/xmhubweb12099.png?v=2', testIcons), 'data:image/png;base64,CUSTOMWA');
  assert.equal(resolveDemoImageDataUrl('/demo/motrix/icon.png', testIcons), 'data:image/png;base64,MOTRIX');
  assert.equal(resolveDemoImageDataUrl('/demo/devicemanager/icon.svg', testIcons), 'data:image/svg+xml;base64,DM');

  syncDemoWorkbenchContexts();
  for (const pid of STANDALONE_WORKBENCH_PLUGIN_IDS) {
    assert.equal(resolveWorkbenchRuntimeContext(pid)?.basePath, `/demo/${pid}`);
  }

  const viteConfigText = fs.readFileSync(path.join(DEMO_ROOT, '..', 'vite.config.mts'), 'utf8');
  const demoMainText = fs.readFileSync(path.join(DEMO_ROOT, 'src', 'main.tsx'), 'utf8');
  const cssListMatch = viteConfigText.match(/Add market-only styles[\s\S]*?\[([^\]]+)\]/);
  assert.ok(cssListMatch, 'vite.config.mts should list Hub-only CSS files');
  for (const cssMatch of cssListMatch[1].matchAll(/"([^"]+\.css)"/g)) {
    assert.ok(
      demoMainText.includes(`frontend/src/components/${cssMatch[1]}`),
      `demo/src/main.tsx missing Hub-only stylesheet import: ${cssMatch[1]}`,
    );
  }
  assert.ok(demoMainText.includes('frontend/src/components/WebAppCards.css'));

  const offlineHtmlPath = path.join(DEMO_ROOT, 'dist', 'offline', 'index.html');
  const zipPath = path.join(DEMO_ROOT, 'dist', 'site', 'xiaomi-nas-plugin-hub-demo-offline.zip');
  if (fs.existsSync(offlineHtmlPath)) {
    const offlineHtml = fs.readFileSync(offlineHtmlPath, 'utf8');
    assert.ok(offlineHtml.includes('data-demo-mode="offline"'));
    assert.ok(offlineHtml.includes('.hg-webapp-candidate-btn'));
    assert.ok(!/type=["']module["']/i.test(offlineHtml));
    assert.ok(offlineHtml.includes('<style>') && offlineHtml.includes('<script>'));
    assert.ok(offlineHtml.includes('hg-toast-banner'));
    assert.equal(offlineHtml.includes('demo-toast'), false);
  }
  if (fs.existsSync(zipPath)) {
    const zipBuf = fs.readFileSync(zipPath);
    assert.equal(zipBuf.readUInt32LE(0), 0x04034b50);
    assert.ok(zipBuf.toString('utf8').includes('xiaomi-nas-plugin-hub-demo/index.html'));
  }
});

test('Demo link and window.open interceptors handle unopenable links gracefully while allowing public links', async () => {
  const router = new DemoBackendRouter();

  // Default Portainer & Jellyfin proxy + LAN direct window.open interception
  const apps = router.hubStore.getWebApps();
  const { buildLanDirectUrl } = await import('../src/shims/demoWebApps');
  const jellyfin = apps.find(a => a.key === 'xmhubweb12002')!;
  const offlineUrl = buildLanDirectUrl(jellyfin, '');
  assert.ok(offlineUrl);
  assert.equal(classifyDemoWindowOpen(offlineUrl, {
    currentHref: 'file:///D:/demo/index.html', webApps: apps,
  })?.key, jellyfin.key);
  const proxyMatch = classifyDemoWindowOpen('web-apps/xmhubweb12001/app/', {
    currentHref: 'https://zhao0349.github.io/xiaomi-nas-plugin-hub/',
    webApps: apps,
  });
  assert.ok(proxyMatch);
  assert.equal(proxyMatch.channel, 'proxy');
  assert.equal(proxyMatch.key, 'xmhubweb12001');
  assert.equal(proxyMatch.title, 'Portainer');

  const fileProxyMatch = classifyDemoWindowOpen('./web-apps/xmhubweb12001/app/', {
    currentHref: 'file:///D:/xiaomi-nas-plugin-hub-demo/index.html#/market',
    webApps: apps,
  });
  assert.equal(fileProxyMatch?.channel, 'proxy');
  assert.equal(fileProxyMatch?.key, 'xmhubweb12001');

  const lanPortainerMatch = classifyDemoWindowOpen('https://zhao0349.github.io:9443/', {
    currentHref: 'https://zhao0349.github.io/xiaomi-nas-plugin-hub/',
    webApps: apps,
  });
  assert.ok(lanPortainerMatch);
  assert.equal(lanPortainerMatch.channel, 'lan_direct');
  assert.equal(lanPortainerMatch.key, 'xmhubweb12001');
  assert.equal(lanPortainerMatch.simulatedRealUrl, 'https://192.168.31.10:9443/');

  const lanJellyfinMatch = classifyDemoWindowOpen('http://zhao0349.github.io:8096/web/', {
    currentHref: 'https://zhao0349.github.io/xiaomi-nas-plugin-hub/',
    webApps: apps,
  });
  assert.ok(lanJellyfinMatch);
  assert.equal(lanJellyfinMatch.channel, 'lan_direct');
  assert.equal(lanJellyfinMatch.key, 'xmhubweb12002');
  assert.equal(lanJellyfinMatch.title, 'Jellyfin');

  // Newly created card should be matched dynamically
  await router.handleFetch('./api/web-apps/create', {
    method: 'POST',
    bodyText: JSON.stringify({
      name: 'Homebridge',
      target: { scheme: 'http', port: 8581, entryPath: '/', tlsInsecure: false },
      openMode: 'proxy_rewrite_base',
      pinned: true,
    }),
  });
  const updatedApps = router.hubStore.getWebApps();
  const createdProxyMatch = classifyDemoWindowOpen('web-apps/xmhubweb12003/app/', {
    currentHref: 'https://zhao0349.github.io/xiaomi-nas-plugin-hub/',
    webApps: updatedApps,
  });
  assert.equal(createdProxyMatch?.key, 'xmhubweb12003');
  assert.equal(createdProxyMatch?.title, 'Homebridge');

  const createdLanMatch = classifyDemoWindowOpen('http://zhao0349.github.io:8581/', {
    currentHref: 'https://zhao0349.github.io/xiaomi-nas-plugin-hub/',
    webApps: updatedApps,
  });
  assert.equal(createdLanMatch?.channel, 'lan_direct');
  assert.equal(createdLanMatch?.key, 'xmhubweb12003');

  // Real public GitHub URL must NOT be intercepted as WebApp preview
  assert.equal(
    classifyDemoWindowOpen('https://github.com/zhao0349/xiaomi-nas-plugin-hub', {
      currentHref: 'https://zhao0349.github.io/xiaomi-nas-plugin-hub/',
      webApps: updatedApps,
    }),
    null,
  );

  // Anchor interception cases
  const blockedHrefs = [
    '/demo/nvr/media/export.mp4',
    './api/diagnostics/download?includeLogs=1',
    '/demo/nvr/assets/mibee-source-and-licenses.zip',
    'xmhub-pcbackup://open',
    'https://account.xiaomi.com/pass/serviceLogin?demo=acct-1',
    'https://demo.local/oauth/device',
    'https://192.168.31.10:5006/dav',
  ];
  for (const href of blockedHrefs) {
    const res = classifyDemoAnchorInterception(href);
    assert.equal(res.intercepted, true, `Expected anchor interception for ${href}`);
    assert.ok(res.message && res.message.length > 0, `Expected notice message for ${href}`);
  }

  const allowedHrefs = [
    'https://github.com/zhao0349',
    'https://github.com/zhao0349/xiaomi-nas-plugin-hub',
    'https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/download/v1.1.0/xiaomi-pcbackup-companion-0.2.0-win-x64.zip',
    'https://github.com/Mi-Bee-Studio/MiBeeNvr/archive/5a6ed9679648d7f9655ddfea55693def9175ebaf.tar.gz',
    'data:application/x-x509-ca-cert;base64,AAA=',
    'blob:https://zhao0349.github.io/123',
    './xiaomi-nas-plugin-hub-demo-offline.zip',
    '#/nvr',
    '',
  ];
  for (const href of allowedHrefs) {
    const res = classifyDemoAnchorInterception(href);
    assert.equal(res.intercepted, false, `Expected real/local href to remain openable: ${href}`);
  }

  // Reserved about:blank popups must stay intercepted when navigated to demo OAuth URLs,
  // ignore post-close navigations, and still forward allowed public URLs.
  const notices: string[] = [];
  const forwarded: string[] = [];
  const mockDispatch = (targetUrl: string) => {
    const res = classifyDemoAnchorInterception(targetUrl);
    if (res.intercepted && res.message) {
      notices.push(res.message);
      return;
    }
    forwarded.push(targetUrl);
  };
  const fakeWindow = {
    open(url: string) {
      assert.equal(url, 'about:blank');
      return createDemoReservedPopup(mockDispatch);
    },
  };
  const reserved = reserveXiaomiAuthPopup(fakeWindow);
  assert.ok(reserved);
  reserved.opener = fakeWindow;
  assert.equal(
    navigateReservedXiaomiAuthPopup(reserved, 'https://account.xiaomi.com/pass/serviceLogin?demo=demo_qr_1'),
    true,
  );
  assert.equal(reserved.opener, null);
  assert.equal(notices.length, 1);
  assert.equal(forwarded.length, 0);

  closeReservedXiaomiAuthPopup(reserved);
  assert.equal(reserved.closed, true);
  reserved.location?.replace('https://github.com/zhao0349/xiaomi-nas-plugin-hub');
  assert.equal(forwarded.length, 0);

  const openPopup = createDemoReservedPopup(mockDispatch);
  openPopup.location.replace('https://github.com/zhao0349/xiaomi-nas-plugin-hub');
  assert.deepEqual(forwarded, ['https://github.com/zhao0349/xiaomi-nas-plugin-hub']);
});
