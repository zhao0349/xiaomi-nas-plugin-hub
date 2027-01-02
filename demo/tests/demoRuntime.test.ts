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
import { resolveWorkbenchRuntimeContext } from '../../frontend/src/lib/workbenchClient.ts';
import { STANDALONE_WORKBENCH_PLUGIN_IDS } from '../../frontend/src/lib/pluginWorkbenches.ts';
import type { CatalogPackage } from '../../frontend/src/lib/pluginCardState.ts';

const DEMO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

async function postJson(router: DemoBackendRouter, url: string, body: unknown = {}) {
  return router.handleFetch(url, { method: 'POST', bodyText: JSON.stringify(body) });
}

test('hash routing, asset rewriting, and workbench runtime contexts stay consistent', () => {
  assert.equal(parseHashRoute('#/market'), 'market');
  assert.equal(parseHashRoute('#/devicemanager'), 'devicemanager');
  assert.equal(parseHashRoute('#/micloudbackup'), 'micloudbackup');
  assert.equal(parseHashRoute('#/unknown-route'), 'market');

  const icons: DemoAssetIconMap = {
    hubIconDataUrl: 'data:image/png;base64,HUB',
    pluginIconDataUrls: {
      devicemanager: 'data:image/png;base64,DEV',
      dockerctl: 'data:image/png;base64,DOC',
    },
  };
  assert.equal(resolveDemoImageDataUrl('catalog/icons/devicemanager.png', icons), 'data:image/png;base64,DEV');
  assert.equal(resolveDemoImageDataUrl('/demo/dockerctl/icon.png', icons), 'data:image/png;base64,DOC');
  assert.equal(resolveDemoImageDataUrl('https://example.com/a.png', icons), 'https://example.com/a.png');

  syncDemoWorkbenchContexts();
  for (const pluginId of STANDALONE_WORKBENCH_PLUGIN_IDS) {
    const ctx = resolveWorkbenchRuntimeContext(pluginId);
    assert.ok(ctx !== null);
    assert.equal(ctx.pluginId, pluginId);
    assert.equal(ctx.basePath, `/demo/${pluginId}`);
  }
});

test('anchor and window.open interceptors handle public links, demo routes, and NAS-only targets', () => {
  const router = new DemoBackendRouter();
  assert.equal(classifyDemoAnchorInterception('https://github.com/zhao0349/xiaomi-nas-plugin-hub').intercepted, false);
  assert.equal(classifyDemoAnchorInterception('#/dockerctl').intercepted, false);
  assert.equal(classifyDemoAnchorInterception('./xiaomi-nas-plugin-hub-demo-offline.zip').intercepted, false);
  assert.equal(classifyDemoAnchorInterception('http://192.168.31.10:8096/web/').intercepted, true);

  const webApps = router.hubStore.getWebApps();
  assert.equal(
    classifyDemoWindowOpen('https://github.com/zhao0349/xiaomi-nas-plugin-hub', {
      currentHref: 'https://example.github.io/demo/',
      webApps,
    }),
    null,
  );
  const preview = classifyDemoWindowOpen('web-apps/xmhubweb12001/app/', {
    currentHref: 'https://example.github.io/demo/',
    webApps,
  });
  assert.ok(preview !== null);
  assert.equal(preview.channel, 'proxy');
  assert.equal(preview.key, 'xmhubweb12001');

  let navigated = '';
  const popup = createDemoReservedPopup((url) => {
    navigated = url;
  });
  assert.equal(popup.closed, false);
  popup.location.replace('https://account.xiaomi.com/demo');
  assert.equal(navigated, 'https://account.xiaomi.com/demo');
  popup.close();
  assert.equal(popup.closed, true);
});

test('diagnostics preview, direct download, and prepared download support JSON and scoped ZIP', async () => {
  const router = new DemoBackendRouter();

  // v1 JSON preview, prepared download, and direct download
  const query = 'includeLogs=1&windowMinutes=15&pluginId=devicemanager';
  const preview = await (await router.handleFetch(`./api/diagnostics?${query}`)).json();
  assert.equal(preview.ok, true);
  assert.deepEqual(preview.diagnostics.plugins.packages.map((p: { id: string }) => p.id), ['devicemanager']);

  const prepared = await (
    await postJson(router, './api/diagnostics/prepare-download', {
      includeLogs: true,
      windowMinutes: 15,
      pluginId: 'devicemanager',
    })
  ).json();
  assert.equal(prepared.browserDownloadUrl, `api/diagnostics/download?${query}`);
  const directJson = await (await router.handleFetch(prepared.browserDownloadUrl)).json();
  assert.equal(directJson.plugins.packages[0].id, 'devicemanager');
  assert.equal((await router.handleFetch('./api/diagnostics?pluginId=no-such-plugin')).status, 404);

  // v2/v3 scoped ZIP preview, prepared download, and direct ZIP download
  const scopedPreview = await (
    await router.handleFetch('./api/diagnostics?scope=plugins&pluginIds=devicemanager%2Cdockerctl&windowMinutes=0')
  ).json();
  assert.equal(scopedPreview.diagnostics.schemaVersion, 3);
  assert.deepEqual(scopedPreview.diagnostics.scope, { kind: 'plugins', pluginIds: ['devicemanager', 'dockerctl'] });

  const preparedZip = await (
    await postJson(router, './api/diagnostics/prepare-download', {
      scope: 'plugins',
      pluginIds: ['devicemanager', 'dockerctl'],
      windowMinutes: 0,
    })
  ).json();
  assert.equal(preparedZip.mimeType, 'application/zip');
  const zipRes = await router.handleFetch(preparedZip.browserDownloadUrl);
  assert.equal(zipRes.headers.get('content-type'), 'application/zip');

  const buf = new Uint8Array(await zipRes.arrayBuffer());
  const view = new DataView(buf.buffer);
  const files: Record<string, string> = {};
  const decoder = new TextDecoder();
  for (let cursor = 0; view.getUint32(cursor, true) === 0x04034b50; ) {
    const size = view.getUint32(cursor + 18, true);
    const nameLen = view.getUint16(cursor + 26, true);
    const start = cursor + 30 + nameLen;
    files[decoder.decode(buf.slice(cursor + 30, start))] = decoder.decode(buf.slice(start, start + size));
    cursor = start + size;
  }
  assert.ok('diagnostics.json' in files && 'diagnostics.txt' in files);
  assert.deepEqual(JSON.parse(files['diagnostics.json']).scope, scopedPreview.diagnostics.scope);

  const overview = await (await router.handleFetch('./api/diagnostics?scope=overview&windowMinutes=60')).json();
  assert.equal(overview.diagnostics.logs.entries.length, 0);

  // Log settings persist until reset
  assert.equal((await postJson(router, './api/log-settings', { level: 'DEBUG', maxFileMiB: 3 })).status, 200);
  assert.deepEqual((await (await router.handleFetch('./api/log-settings')).json()).settings, {
    level: 'DEBUG',
    maxFileMiB: 3,
  });
  assert.equal((await postJson(router, './api/log-settings', { level: 'DEBUG', maxFileMiB: 99 })).status, 400);

  router.reset();
  assert.deepEqual((await (await router.handleFetch('./api/log-settings')).json()).settings, {
    level: 'INFO',
    maxFileMiB: 1,
  });
});

test('Hub Store mock preserves 5 lifecycle states, officialApps, WebApp CRUD, auth, updates, dev mode, notifications, and reset', async () => {
  const router = new DemoBackendRouter();

  // Catalog & 5 lifecycle states + officialApps
  const catData = (await (await router.handleFetch('./api/catalog')).json()) as {
    ok: boolean;
    catalog: {
      packages: CatalogPackage[];
      officialApps: Array<{ id: string; healthy?: boolean; system?: boolean }>;
    };
  };
  assert.equal(catData.ok, true);
  assert.equal(catData.catalog.packages.length, 11);
  const byId = new Map(catData.catalog.packages.map((p) => [p.id, p]));
  assert.equal(byId.get('devicemanager')?.status, 'installed');
  assert.equal(byId.get('dockerctl')?.status, 'update_available');
  assert.equal(byId.get('aliyundrivesync')?.status, 'not_installed');
  assert.equal(byId.get('115sync')?.status, 'entry_missing');
  assert.equal(byId.get('qbittorrent')?.status, 'external');
  assert.ok(catData.catalog.officialApps.length >= 5);

  // Install, plugin info, service control, uninstall
  assert.equal((await postJson(router, './api/install', { id: 'aliyundrivesync' })).status, 200);
  assert.equal((await postJson(router, './api/install', { id: 'qbittorrent' })).status, 409);
  const infoRes = await (await router.handleFetch('./api/plugin/info?id=devicemanager')).json();
  assert.equal(infoRes.info.serviceStatus, 'active');
  assert.equal((await postJson(router, './api/plugin/stop', { id: 'devicemanager' })).status, 200);
  assert.equal((await postJson(router, './api/uninstall', { id: 'aliyundrivesync' })).status, 200);

  // WebApp CRUD & icon data URL
  const createdWebApp = await (
    await postJson(router, './api/web-apps/create', {
      name: 'Memos',
      target: { scheme: 'http', port: 5230, entryPath: '/' },
      iconPngBase64: 'QUJD',
    })
  ).json();
  assert.equal(createdWebApp.ok, true);
  assert.equal(router.hubStore.getWebAppIconDataUrl(createdWebApp.app.key), 'data:image/png;base64,QUJD');
  assert.equal((await postJson(router, './api/web-apps/create', { name: 'Dup', target: { scheme: 'http', port: 5230, entryPath: '/' } })).status, 409);
  assert.equal((await postJson(router, './api/web-apps/pin', { key: createdWebApp.app.key, pinned: false })).status, 200);
  assert.equal((await postJson(router, './api/web-apps/delete', { key: createdWebApp.app.key })).status, 200);

  // Update center
  const updates = await (await router.handleFetch('./api/updates')).json();
  assert.equal(updates.ok, true);
  assert.equal(updates.hub.hasUpdate, true);
  assert.equal((await postJson(router, './api/updates/ignore', { target: 'hub', mode: 'all' })).status, 200);

  // Developer mode toggle
  assert.equal(router.hubStore.getDeveloperModeState(), 'DISABLED');
  assert.equal((await postJson(router, './api/developer-mode/request')).status, 200);
  assert.equal(router.hubStore.getDeveloperModeState(), 'PENDING');
  router.hubStore.approveDeveloperModeForDemo();
  assert.equal(router.hubStore.getDeveloperModeState(), 'ENABLED');
  assert.equal((await postJson(router, './api/developer-mode/pending/cancel')).status, 409);
  assert.equal((await postJson(router, './api/developer-mode/revoke')).status, 200);
  assert.equal(router.hubStore.getDeveloperModeState(), 'DISABLED');

  // Notifications & active-task 409 guard
  await postJson(router, './api/notifications/upsert', {
    id: 'hub:task:active',
    ownerPluginId: 'hub',
    title: 'Active task',
    status: 'running',
    stage: 'Running',
    progressMode: 'indeterminate',
  });
  assert.equal((await postJson(router, './api/notifications/dismiss', { id: 'hub:task:active' })).status, 409);
  assert.equal((await postJson(router, './api/notifications/remove', { id: 'hub:task:active', ownerPluginId: 'hub' })).status, 200);

  // Auth login / logout gate
  assert.equal((await postJson(router, './api/auth/logout')).status, 200);
  assert.equal((await router.handleFetch('./api/catalog')).status, 401);
  assert.equal((await postJson(router, './api/auth/login', { userId: 'u10001', password: 'demo-password' })).status, 200);
  assert.equal((await router.handleFetch('./api/catalog')).status, 200);

  // Reset restores initial catalog
  router.reset();
  const afterReset = (await (await router.handleFetch('./api/catalog')).json()) as {
    catalog: { packages: CatalogPackage[] };
  };
  assert.equal(afterReset.catalog.packages.find((p) => p.id === 'aliyundrivesync')?.status, 'not_installed');
});

test('all 10 plugin mocks serve core contracts, key UI error triggers, and reset cleanly', async () => {
  const router = new DemoBackendRouter();

  // 1. DeviceManager
  const dmLive = await (await router.handleFetch('/demo/devicemanager/api/live')).json();
  assert.equal(dmLive.ok, true);
  assert.equal((await router.handleFetch('/demo/devicemanager/api/details')).status, 200);

  // 2. DockerCtl (including PROTECTED_CONTAINER guard)
  const dockerOverview = await (await router.handleFetch('/demo/dockerctl/api/overview')).json();
  assert.equal(dockerOverview.ok, true);
  const protectedStop = await postJson(router, '/demo/dockerctl/api/containers/action', {
    id: 'c-miot-central',
    action: 'stop',
  });
  assert.equal(protectedStop.status, 403);
  assert.equal((await protectedStop.json()).errorCode, 'PROTECTED_CONTAINER');
  assert.equal((await postJson(router, '/demo/dockerctl/api/networks/create', { name: 'demo-net' })).status, 200);

  // 3. NVR (including ONVIF_AUTH_FAILED trigger & mkdir validation)
  const nvrState = await (await router.handleFetch('/demo/nvr/api/state')).json();
  assert.equal(nvrState.ok, true);
  const onvifFail = await postJson(router, '/demo/nvr/api/cameras/onvif-resolve', {
    host: '192.168.31.66',
    username: 'admin',
    password: 'wrong',
  });
  assert.equal(onvifFail.status, 401);
  assert.equal((await onvifFail.json()).errorCode, 'ONVIF_AUTH_FAILED');
  assert.equal((await postJson(router, '/demo/nvr/api/storage/dirs', { parent: '/nas/pool0/u10001/data/NVR', name: '../bad' })).status, 400);

  // 4. SongLoft (including OTHER_MODE_PLAYING 409 guard & cover SVG)
  const slPlayer = await (await router.handleFetch('/demo/songloft/api/player')).json();
  assert.equal(slPlayer.ok, true);
  assert.equal((await router.handleFetch('/demo/songloft/api/cover?songId=1')).headers.get('content-type'), 'image/svg+xml; charset=utf-8');
  const slSongs = await (await router.handleFetch('/demo/songloft/api/library/songs?playlistId=1')).json();
  const firstSong = slSongs.songs[0];
  await postJson(router, '/demo/songloft/api/player/play', { songId: firstSong.id, deviceId: 'xiaoai-pro-living' });
  const conflictPlay = await postJson(router, '/demo/songloft/api/local/player/play', { songId: firstSong.id, deviceId: 'dlna-kef-lsx' });
  assert.equal(conflictPlay.status, 409);
  assert.equal((await conflictPlay.json()).errorCode, 'OTHER_MODE_PLAYING');

  // 5. PCBackup
  const pcStatus = await (await router.handleFetch('/demo/pcbackup/api/status')).json();
  assert.equal(pcStatus.ok, true);
  assert.equal((await postJson(router, '/demo/pcbackup/api/companion/pairings')).status, 200);

  // 6. WebDAV
  const wdStatus = await (await router.handleFetch('/demo/webdav/api/status')).json();
  assert.equal(wdStatus.ok, true);
  assert.equal((await postJson(router, '/demo/webdav/api/directories/mkdir', { parentPath: '/nas/pool0/u10001/data', name: 'WebDAVTest' })).status, 200);

  // 7 & 8. Motrix & qBittorrent (including deleteWithFiles boolean guard)
  for (const app of ['motrix', 'qbittorrent']) {
    const dlStatus = await (await router.handleFetch(`/demo/${app}/api/status`)).json();
    assert.equal(dlStatus.ok, true);
    const added = await (await postJson(router, `/demo/${app}/api/tasks`, { url: 'https://example.com/file.iso' })).json();
    assert.equal(added.ok, true);
    assert.equal(
      (await postJson(router, `/demo/${app}/api/tasks/action`, { id: added.task.id, action: 'delete', deleteWithFiles: 'yes' })).status,
      400,
    );
    const removed = await (
      await postJson(router, `/demo/${app}/api/tasks/action`, { id: added.task.id, action: 'delete', deleteWithFiles: false })
    ).json();
    assert.equal(removed.deletedTaskId, added.task.id);
  }

  // 9 & 10. AliyunDriveSync & 115Sync
  for (const app of ['aliyundrivesync', '115sync']) {
    const csStatus = await (await router.handleFetch(`/demo/${app}/api/status`)).json();
    assert.equal(csStatus.ok, true);
    assert.equal((await postJson(router, `/demo/${app}/api/auth/qr/start`)).status, 200);
  }

  // 11. MiCloudBackup (happy-path login, task CRUD, conflict error, sync run, verify/repair, rebuild)
  const mcState = await (await router.handleFetch('/demo/micloudbackup/api/state')).json();
  assert.equal(mcState.ok, true);
  assert.equal(mcState.tasks.length, 3);
  assert.equal((await postJson(router, '/demo/micloudbackup/api/accounts/login-qr/start')).status, 200);
  const conflictSave = await postJson(router, '/demo/micloudbackup/api/tasks/save', {
    name: '冲突目录任务',
    accountId: 'mi_demo_main',
    taskType: 'gallery',
    targetDir: mcState.tasks[0].targetDir,
  });
  assert.equal(conflictSave.status, 409);
  assert.equal((await conflictSave.json()).errorCode, 'TASK_DIR_CONFLICT');
  const savedTask = await (
    await postJson(router, '/demo/micloudbackup/api/tasks/save', {
      name: '新相册任务',
      accountId: 'mi_demo_main',
      taskType: 'gallery',
      targetDir: '/nas/pool0/u10001/data/新相册目录',
    })
  ).json();
  assert.equal(savedTask.ok, true);
  assert.equal((await postJson(router, '/demo/micloudbackup/api/tasks/run', { taskId: savedTask.task.id })).status, 200);
  assert.equal((await postJson(router, '/demo/micloudbackup/api/tasks/verify', { taskId: savedTask.task.id, mode: 'quick' })).status, 200);
  assert.equal((await (await router.handleFetch('/demo/micloudbackup/api/tasks/rebuild-report')).text()).includes('本地独有'), true);

  // Reset restores plugin state
  router.reset();
  const mcAfterReset = await (await router.handleFetch('/demo/micloudbackup/api/state')).json();
  assert.equal(mcAfterReset.tasks.length, 3);
});

test('built online and offline demo bundles stay self-contained when present', () => {
  const siteHtmlPath = path.join(DEMO_ROOT, 'dist', 'site', 'index.html');
  const offlineHtmlPath = path.join(DEMO_ROOT, 'dist', 'offline', 'index.html');
  if (!fs.existsSync(siteHtmlPath) || !fs.existsSync(offlineHtmlPath)) {
    return;
  }
  const siteHtml = fs.readFileSync(siteHtmlPath, 'utf8');
  const offlineHtml = fs.readFileSync(offlineHtmlPath, 'utf8');
  assert.ok(siteHtml.includes('id="demoRoot"'));
  assert.ok(offlineHtml.includes('id="demoRoot"'));
  assert.ok(offlineHtml.includes('<script'));
  assert.ok(!offlineHtml.includes('src="./assets/'));
});
