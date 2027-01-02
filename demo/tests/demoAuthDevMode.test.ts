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


test('Demo Hub auth loop supports logout, login, password reset validation, and reset recovery', async () => {
  const router = new DemoBackendRouter();

  const initSession = (await (await router.handleFetch('./api/auth/session')).json()) as {
    ok: boolean;
    authenticated: boolean;
    userId: string | null;
  };
  assert.equal(initSession.ok, true);
  assert.equal(initSession.authenticated, true);
  assert.equal(initSession.userId, 'u10001');

  const logoutRes = await router.handleFetch('./api/auth/logout', { method: 'POST', bodyText: '{}' });
  assert.equal(logoutRes.status, 200);
  const logoutBody = (await logoutRes.json()) as { ok: boolean; loggedOut: boolean };
  assert.equal(logoutBody.ok, true);
  assert.equal(logoutBody.loggedOut, true);

  const afterLogoutSession = (await (await router.handleFetch('./api/auth/session')).json()) as {
    ok: boolean;
    authenticated: boolean;
    userId: string | null;
  };
  assert.equal(afterLogoutSession.authenticated, false);
  assert.equal(afterLogoutSession.userId, null);

  assert.equal((await router.handleFetch('./api/catalog')).status, 401);
  assert.equal((await router.handleFetch('./api/auth/security')).status, 401);
  assert.equal(
    (
      await router.handleFetch('./api/auth/password', {
        method: 'POST',
        bodyText: JSON.stringify({ newPassword: 'LongEnoughPassword123', confirmPassword: 'LongEnoughPassword123' }),
      })
    ).status,
    401,
  );

  assert.equal(
    (
      await router.handleFetch('./api/auth/login', {
        method: 'POST',
        bodyText: JSON.stringify({ userId: 'u10001', password: '   ' }),
      })
    ).status,
    400,
  );
  assert.equal(
    (
      await router.handleFetch('./api/auth/login', {
        method: 'POST',
        bodyText: JSON.stringify({ userId: '   ', password: 'demo-password' }),
      })
    ).status,
    400,
  );

  const loginRes = await router.handleFetch('./api/auth/login', {
    method: 'POST',
    bodyText: JSON.stringify({ userId: 'u10001', password: 'demo-any-password' }),
  });
  assert.equal(loginRes.status, 200);
  const loginBody = (await loginRes.json()) as {
    ok: boolean;
    userId: string;
    sessionToken: string;
    csrfToken: string;
  };
  assert.equal(loginBody.ok, true);
  assert.equal(loginBody.userId, 'u10001');
  assert.ok(loginBody.sessionToken.startsWith('demo-hub-session-'));
  assert.ok(loginBody.csrfToken.startsWith('demo-hub-csrf-'));
  assert.equal((await router.handleFetch('./api/catalog')).status, 200);
  const healthySecRes = await router.handleFetch('./api/auth/security');
  assert.equal(healthySecRes.status, 200);
  assert.deepEqual(await healthySecRes.json(), { ok: true, customPasswordConfigured: true });
  router.hubStore.setAuthConfigCorrupted(true);
  const corruptedSecRes = await router.handleFetch('./api/auth/security');
  assert.equal(corruptedSecRes.status, 200);
  assert.deepEqual(await corruptedSecRes.json(), {
    ok: true,
    customPasswordConfigured: false,
    corrupted: true,
    error: '管理密码记录损坏，请重新设置密码',
  });

  assert.equal(
    (
      await router.handleFetch('./api/auth/password', {
        method: 'POST',
        bodyText: JSON.stringify({ newPassword: 'short', confirmPassword: 'short' }),
      })
    ).status,
    400,
  );
  assert.equal(
    (
      await router.handleFetch('./api/auth/password', {
        method: 'POST',
        bodyText: JSON.stringify({
          newPassword: 'ValidPassphrase#2026',
          confirmPassword: 'DifferentPassphrase#2026',
        }),
      })
    ).status,
    400,
  );

  const pwdRes = await router.handleFetch('./api/auth/password', {
    method: 'POST',
    bodyText: JSON.stringify({
      newPassword: 'ValidPassphrase#2026',
      confirmPassword: 'ValidPassphrase#2026',
    }),
  });
  assert.equal(pwdRes.status, 200);
  const pwdBody = (await pwdRes.json()) as { ok: boolean; sessionToken: string; csrfToken: string };
  assert.equal(pwdBody.ok, true);
  assert.notEqual(pwdBody.sessionToken, loginBody.sessionToken);
  assert.notEqual(pwdBody.csrfToken, loginBody.csrfToken);
  const recoveredSecRes = await router.handleFetch('./api/auth/security');
  assert.equal(recoveredSecRes.status, 200);
  assert.deepEqual(await recoveredSecRes.json(), { ok: true, customPasswordConfigured: true });

  await router.handleFetch('./api/auth/logout', { method: 'POST', bodyText: '{}' });
  assert.equal((await router.handleFetch('./api/catalog')).status, 401);
  router.reset();
  assert.equal((await router.handleFetch('./api/catalog')).status, 200);
  const resetSession = (await (await router.handleFetch('./api/auth/session')).json()) as { authenticated: boolean };
  assert.equal(resetSession.authenticated, true);
});


test('UpdateCenter mock coordinates ignores, single checks, batch start/cancel, and reset', async () => {
  const router = new DemoBackendRouter();
  const initial = (await (await router.handleFetch('./api/updates')).json()) as {
    ok: boolean;
    badgeCount: number;
    hub: { hasUpdate: boolean; currentVersion: string; latestVersion: string };
    plugins: Array<{ id: string; hasUpdate: boolean; ignored: boolean }>;
    batch: { status: string; cancelRequested: boolean } | null;
  };
  assert.equal(initial.ok, true);
  assert.equal(initial.hub.hasUpdate, true);
  assert.equal(initial.badgeCount, 2); // Hub + dockerctl

  // Version ignore hides update from /api/catalog and reduces badgeCount
  const ignVer = (await (
    await router.handleFetch('./api/updates/ignore', {
      method: 'POST',
      bodyText: JSON.stringify({ target: 'plugin:dockerctl', mode: 'version', version: '1.0.4' }),
    })
  ).json()) as typeof initial;
  assert.equal(ignVer.badgeCount, 1);

  const catIgnored = (await (await router.handleFetch('./api/catalog')).json()) as {
    catalog: { packages: Array<{ id: string; status: string; updateIgnored?: boolean }> };
  };
  const dkIgnored = catIgnored.catalog.packages.find((p) => p.id === 'dockerctl');
  assert.equal(dkIgnored?.status, 'installed');
  assert.equal(dkIgnored?.updateIgnored, true);

  const chkIgnoredVer = (await (
    await router.handleFetch('./api/updates/check', {
      method: 'POST',
      bodyText: JSON.stringify({ target: 'plugin:dockerctl' }),
    })
  ).json()) as { checkOutcome: { kind: string; message: string } };
  assert.equal(chkIgnoredVer.checkOutcome.kind, 'ignored_version');
  assert.equal(chkIgnoredVer.checkOutcome.message, '最新版本为 1.0.4，已配置为忽略该版本');

  // Permanent ignore blocks check until clearPermanentIgnore=true
  await router.handleFetch('./api/updates/ignore', {
    method: 'POST',
    bodyText: JSON.stringify({ target: 'plugin:dockerctl', mode: 'all' }),
  });
  const blockedRes = await router.handleFetch('./api/updates/check', {
    method: 'POST',
    bodyText: JSON.stringify({ target: 'plugin:dockerctl' }),
  });
  assert.equal(blockedRes.status, 409);
  const cleared = (await (
    await router.handleFetch('./api/updates/check', {
      method: 'POST',
      bodyText: JSON.stringify({ target: 'plugin:dockerctl', clearPermanentIgnore: true }),
    })
  ).json()) as { badgeCount: number; checkOutcome: { kind: string } };
  assert.equal(cleared.checkOutcome.kind, 'update_available');
  assert.equal(cleared.badgeCount, 2);

  // Batch start (Hub + dockerctl) creates aggregate notification, cancel stops it cleanly
  const startRes = await router.handleFetch('./api/updates/batch/start', {
    method: 'POST',
    bodyText: JSON.stringify({ targets: ['plugin:dockerctl', 'hub'] }),
  });
  assert.equal(startRes.status, 202);
  const startBody = (await startRes.json()) as {
    batch: { batchId: string; status: string; items: Array<{ targetKey: string }> };
  };
  assert.equal(startBody.batch.status, 'waiting_hub_restart');
  assert.deepEqual(
    startBody.batch.items.map((it) => it.targetKey),
    ['hub', 'plugin:dockerctl'],
  );

  const notifs = (await (await router.handleFetch('./api/notifications')).json()) as {
    notifications: Array<{ id: string; actionKind: string | null }>;
  };
  const agg = notifs.notifications.find((n) => n.id === `hub:batch-update:${startBody.batch.batchId}`);
  assert.ok(agg);
  assert.equal(agg.actionKind, 'hub_cancel_batch_update');

  const cancelBody = (await (
    await router.handleFetch('./api/updates/batch/cancel', { method: 'POST', bodyText: '{}' })
  ).json()) as { batch: { status: string; cancelRequested: boolean } };
  assert.equal(cancelBody.batch.status, 'cancelled');
  assert.equal(cancelBody.batch.cancelRequested, true);

  // Reset restores clean initial snapshot
  router.reset();
  const afterReset = (await (await router.handleFetch('./api/updates')).json()) as typeof initial;
  assert.equal(afterReset.badgeCount, 2);
  assert.equal(afterReset.batch, null);
});

test('Hub developer mode mock enforces PENDING countdown, expiry, demo SSH approval, and revoke', async () => {
  const router = new DemoBackendRouter();
  const states: string[] = [];
  const unsubscribe = router.hubStore.subscribeDeveloperMode((s) => states.push(s));

  const initRes = (await (await router.handleFetch('/api/developer-mode')).json()) as {
    ok: boolean;
    developerMode: {
      state: string;
      enabled: boolean;
      pendingCode: string;
      pendingRemainingSec: number;
      sshRequestCommand: string;
      sshRevokeCommand: string;
    };
  };
  assert.equal(initRes.ok, true);
  assert.equal(initRes.developerMode.state, 'DISABLED');
  assert.equal(initRes.developerMode.enabled, false);
  assert.equal(initRes.developerMode.pendingRemainingSec, 0);
  assert.ok(initRes.developerMode.sshRequestCommand.includes('hub.developer_mode request'));
  assert.ok(initRes.developerMode.sshRevokeCommand.includes('hub.developer_mode revoke'));

  const realNow = Date.now;
  let fakeNow = realNow();
  Date.now = () => fakeNow;
  try {
    // DISABLED guards match hub/root_approval.py
    const revInitDisabled = await router.handleFetch('/api/developer-mode/revoke/init', {
      method: 'POST',
      bodyText: '{}',
    });
    assert.equal(revInitDisabled.status, 409);
    assert.equal(((await revInitDisabled.json()) as { errorCode: string }).errorCode, 'DEVELOPER_MODE_NOT_ENABLED');
    const revDisabled = await router.handleFetch('/api/developer-mode/revoke', {
      method: 'POST',
      bodyText: '{}',
    });
    assert.equal(revDisabled.status, 409);
    assert.equal(((await revDisabled.json()) as { errorCode: string }).errorCode, 'DEVELOPER_MODE_NOT_ENABLED');
    const cancelDisabled = await router.handleFetch('/api/developer-mode/pending/cancel', {
      method: 'POST',
      bodyText: '{}',
    });
    assert.equal(cancelDisabled.status, 200);
    assert.equal(
      ((await cancelDisabled.json()) as { developerMode: { state: string } }).developerMode.state,
      'DISABLED',
    );

    const reqRes = (await (
      await router.handleFetch('/api/developer-mode/request', { method: 'POST', bodyText: '{}' })
    ).json()) as {
      ok: boolean;
      developerMode: {
        state: string;
        pendingCode: string;
        pendingRemainingSec: number;
        sshApproveCommand: string;
      };
    };
    assert.equal(reqRes.ok, true);
    assert.equal(reqRes.developerMode.state, 'PENDING');
    assert.ok(reqRes.developerMode.pendingCode.length > 0);
    assert.equal(reqRes.developerMode.pendingRemainingSec, 600);
    assert.ok(reqRes.developerMode.sshApproveCommand.includes(reqRes.developerMode.pendingCode));

    // PENDING conflict guards
    const reqInitPending = await router.handleFetch('/api/developer-mode/request/init', {
      method: 'POST',
      bodyText: '{}',
    });
    assert.equal(reqInitPending.status, 409);
    assert.equal(
      ((await reqInitPending.json()) as { errorCode: string }).errorCode,
      'DEVELOPER_MODE_ALREADY_PENDING',
    );
    const reqPending = await router.handleFetch('/api/developer-mode/request', {
      method: 'POST',
      bodyText: '{}',
    });
    assert.equal(reqPending.status, 409);
    assert.equal(
      ((await reqPending.json()) as { errorCode: string }).errorCode,
      'DEVELOPER_MODE_ALREADY_PENDING',
    );
    const revInitPending = await router.handleFetch('/api/developer-mode/revoke/init', {
      method: 'POST',
      bodyText: '{}',
    });
    assert.equal(revInitPending.status, 409);
    assert.equal(
      ((await revInitPending.json()) as { errorCode: string }).errorCode,
      'DEVELOPER_MODE_NOT_ENABLED',
    );

    fakeNow += 125_000;
    const midRes = (await (await router.handleFetch('/api/developer-mode')).json()) as {
      developerMode: { state: string; pendingRemainingSec: number };
    };
    assert.equal(midRes.developerMode.state, 'PENDING');
    assert.equal(midRes.developerMode.pendingRemainingSec, 475);

    fakeNow += 480_000;
    const expRes = (await (await router.handleFetch('/api/developer-mode')).json()) as {
      developerMode: { state: string; pendingCode: string; pendingRemainingSec: number };
    };
    assert.equal(expRes.developerMode.state, 'DISABLED');
    assert.equal(expRes.developerMode.pendingCode, '');
    assert.equal(expRes.developerMode.pendingRemainingSec, 0);

    // pending/cancel transitions PENDING -> DISABLED cleanly
    await router.handleFetch('/api/developer-mode/request', { method: 'POST', bodyText: '{}' });
    const cancelPending = await router.handleFetch('/api/developer-mode/pending/cancel', {
      method: 'POST',
      bodyText: '{}',
    });
    assert.equal(cancelPending.status, 200);
    assert.equal(
      ((await cancelPending.json()) as { developerMode: { state: string } }).developerMode.state,
      'DISABLED',
    );

    await router.handleFetch('/api/developer-mode/request', { method: 'POST', bodyText: '{}' });
    assert.equal(router.hubStore.getDeveloperModeState(), 'PENDING');
    const approved = router.hubStore.approveDeveloperModeForDemo();
    assert.equal(approved.state, 'ENABLED');
    assert.equal(approved.enabled, true);
    assert.equal(approved.enabledVia, 'ssh_approve');
    assert.equal(approved.expiresAtMs, null);

    // ENABLED conflict guards
    const reqInitEnabled = await router.handleFetch('/api/developer-mode/request/init', {
      method: 'POST',
      bodyText: '{}',
    });
    assert.equal(reqInitEnabled.status, 409);
    assert.equal(
      ((await reqInitEnabled.json()) as { errorCode: string }).errorCode,
      'DEVELOPER_MODE_ALREADY_ENABLED',
    );
    const reqEnabled = await router.handleFetch('/api/developer-mode/request', {
      method: 'POST',
      bodyText: '{}',
    });
    assert.equal(reqEnabled.status, 409);
    assert.equal(
      ((await reqEnabled.json()) as { errorCode: string }).errorCode,
      'DEVELOPER_MODE_ALREADY_ENABLED',
    );
    const cancelEnabled = await router.handleFetch('/api/developer-mode/pending/cancel', {
      method: 'POST',
      bodyText: '{}',
    });
    assert.equal(cancelEnabled.status, 409);
    assert.equal(
      ((await cancelEnabled.json()) as { errorCode: string }).errorCode,
      'DEVELOPER_MODE_ENABLED_REQUIRES_REVOKE',
    );

    const revRes = (await (
      await router.handleFetch('/api/developer-mode/revoke', { method: 'POST', bodyText: '{}' })
    ).json()) as {
      developerMode: { state: string; enabled: boolean };
    };
    assert.equal(revRes.developerMode.state, 'DISABLED');
    assert.equal(revRes.developerMode.enabled, false);
    assert.deepEqual(states, [
      'PENDING',
      'DISABLED',
      'PENDING',
      'DISABLED',
      'PENDING',
      'ENABLED',
      'DISABLED',
    ]);
  } finally {
    Date.now = realNow;
    unsubscribe();
  }
});

