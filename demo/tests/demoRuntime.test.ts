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
import { MiCloudBackupMock } from '../src/mocks/micloudBackupMock.ts';
import { buildConflictRequest } from '../../frontend/src/workbenches/micloudbackup/FailedItemsModal.tsx';
import type { MiCloudFailedItem, MiCloudStateResponse, MiCloudTaskSummary } from '../../frontend/src/workbenches/micloudbackup/types.ts';
import { extractAutoUpdateStatusPayload } from '../../frontend/src/lib/autoUpdateState.ts';
import { summarizeDiagnosticsReport } from '../../frontend/src/lib/diagnosticsClient.ts';
import { applyCandidateToDraft, buildWebAppMutationPayload, createEmptyWebAppDraft, draftFromWebAppCard, type DockerWebCandidate } from '../../frontend/src/lib/webApps.ts';
import { derivePluginCardModel, type CatalogPackage } from '../../frontend/src/lib/pluginCardState.ts';

const miBase = '/demo/micloudbackup/api/';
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
  for (const report of [preview.diagnostics, directJson]) {
    assert.equal(report.scope.pluginId, 'devicemanager');
    assert.equal(report.logs.entries[0].unit, report.plugins.packages[0].service);
  }
  assert.equal((await router.handleFetch('./api/diagnostics?pluginId=')).status, 400);
  assert.equal((await router.handleFetch('./api/diagnostics?pluginId=no-such-plugin')).status, 404);

  // v2/v3 scoped ZIP preview, prepared download, and direct ZIP download
  const scopedPreview = await (
    await router.handleFetch('./api/diagnostics?scope=plugins&pluginIds=devicemanager%2Cdockerctl&windowMinutes=0&source=dockerctl&level=warning')
  ).json();
  assert.equal(scopedPreview.diagnostics.schemaVersion, 3);
  assert.deepEqual(scopedPreview.diagnostics.scope, { kind: 'plugins', pluginIds: ['devicemanager', 'dockerctl'] });

  assert.ok(scopedPreview.diagnostics.logs.entries.length > 0);
  assert.ok(scopedPreview.diagnostics.logs.entries.every(
    (e: { source: string; level: string }) => e.source === 'dockerctl' && e.level === 'warning',
  ));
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
  const exported = JSON.parse(files['diagnostics.json']);
  assert.deepEqual(exported.scope, scopedPreview.diagnostics.scope);
  for (const report of [scopedPreview.diagnostics, exported]) {
    assert.deepEqual(report.plugins.packages.map((pkg: CatalogPackage) => pkg.id), ['devicemanager', 'dockerctl']);
  }
  assert.ok(exported.logs.entries.some(
    (e: { source: string; level: string }) => e.source === 'devicemanager' && e.level === 'info',
  ));
  assert.match(files['diagnostics.txt'], /event=service_started/);
  const all = './api/diagnostics?scope=all';
  const { pagination } = (await (await router.handleFetch(all)).json()).diagnostics;
  assert.ok(pagination.hasMore && pagination.nextCursor);
  const next = (await (await router.handleFetch(`${all}&cursor=${pagination.nextCursor}`)).json()).diagnostics;
  assert.equal(next.pagination.page, 2);
  assert.ok(next.logs.entries.length > 0);

  const overview = await (await router.handleFetch('./api/diagnostics?scope=overview&windowMinutes=60')).json();
  assert.equal(overview.diagnostics.logs.entries.length, 0);
  assert.ok(overview.diagnostics.host && overview.diagnostics.preflight);
  assert.ok(summarizeDiagnosticsReport(overview.diagnostics).memorySummaryText);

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

test('Hub Store mock preserves 5 lifecycle states, officialApps, WebApp CRUD, auth, dev mode, notifications, and reset', async () => {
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
  assert.equal(infoRes.plugin.serviceStatus, 'active');
  const cleared = await (await postJson(router, './api/plugin/clear-cache', { id: 'devicemanager' })).json();
  assert.equal(cleared.freedBytes, infoRes.plugin.storage.cacheBytes);
  assert.equal(cleared.plugin.storage.cacheBytes, 0);
  assert.equal(cleared.plugin.canClearCache, false);
  assert.equal((await postJson(router, './api/plugin/stop', { id: 'devicemanager' })).status, 200);
  const id = 'aliyundrivesync';
  const footer = async () => {
    const data: typeof catData = await (await router.handleFetch('./api/catalog')).json();
    const card = derivePluginCardModel(data.catalog.packages.find((pkg) => pkg.id === id)!);
    assert.equal(card.footer.layout, 'not-installed');
    return card.footer;
  };
  assert.equal((await postJson(router, './api/uninstall', { id })).status, 200);
  assert.equal((await footer()).canCleanData, true);
  await postJson(router, './api/plugin/clean-data', { id, cleanMode: 'config', confirmClean: true });
  assert.equal((await footer()).canCleanData, false);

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

test('all 11 plugin workbenches serve core contracts, key UI error triggers, and reset cleanly', async () => {
  const router = new DemoBackendRouter();

  // 1. DeviceManager
  const dmLive = await (await router.handleFetch('/demo/devicemanager/api/live')).json();
  assert.equal(dmLive.ok, true);
  assert.equal((await router.handleFetch('/demo/devicemanager/api/details')).status, 200);

  const controller = new AbortController();
  const watch = router.handleFetch('/demo/devicemanager/api/ups/watch?mode=ADAPTER', { signal: controller.signal });
  controller.abort();
  await assert.rejects(watch, { name: 'AbortError' });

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
  const { devices } = await (await postJson(router, '/demo/nvr/api/cameras/discover')).json();
  const onvifFail = await postJson(router, '/demo/nvr/api/cameras/onvif-resolve', {
    xaddr: devices[0].xaddr,
    username: 'admin',
    password: 'wrong',
  });
  assert.equal(onvifFail.status, 401);
  assert.equal((await onvifFail.json()).errorCode, 'ONVIF_AUTH_FAILED');
  assert.equal((await postJson(router, '/demo/nvr/api/storage/dirs', { parent: '/nas/pool0/u10001/data/NVR', name: '../bad' })).status, 400);

  // 4. SongLoft (including OTHER_MODE_PLAYING 409 guard & cover SVG)
  const { accountId } = await (await postJson(router, '/demo/songloft/api/auth/qrcode')).json();
  await postJson(router, '/demo/songloft/api/auth/cancel', { accountId });
  assert.equal((await (await postJson(router, '/demo/songloft/api/auth/poll', { accountId })).json()).state, 'error');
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
    const completed = dlStatus.tasks.find((t: { serverConfirmedCompleted: boolean }) => t.serverConfirmedCompleted);
    const stale = await postJson(router, `/demo/${app}/api/tasks/action`, {
      taskId: completed.id, action: 'delete', deleteWithFiles: true, expectedCompleted: false,
    });
    assert.equal((await stale.json()).errorCode, 'DELETE_SCOPE_CHANGED');
    const added = await (await postJson(router, `/demo/${app}/api/tasks`, { sourceUri: 'https://example.com/file.iso' })).json();
    assert.equal(added.ok, true);
    assert.equal(
      (await postJson(router, `/demo/${app}/api/tasks/action`, { taskId: added.task.id, action: 'delete', deleteWithFiles: 'yes' })).status,
      400,
    );
    const removed = await (
      await postJson(router, `/demo/${app}/api/tasks/action`, { taskId: added.task.id, action: 'delete', deleteWithFiles: false })
    ).json();
    assert.equal(removed.deletedTaskId, added.task.id);
  }

  // 9 & 10. AliyunDriveSync & 115Sync
  for (const app of ['aliyundrivesync', '115sync']) {
    const csStatus = await (await router.handleFetch(`/demo/${app}/api/status`)).json();
    assert.equal(csStatus.ok, true);
    assert.equal((await postJson(router, `/demo/${app}/api/auth/qr/start`)).status, 200);
  }

  // 11. MiCloudBackup
  const initial = await miState(router);
  const draft = { name: '新相册任务', accountId: 'mi_demo_main', taskType: 'gallery', selectedAlbumIds: ['1'] };
  const save = (fields: object) => postJson(router, miBase + 'tasks/save', { ...draft, ...fields });
  const conflict = await save({ targetDir: initial.tasks[0].targetDir });
  assert.equal(conflict.status, 409);
  assert.equal((await conflict.json()).errorCode, 'TASK_DIR_CONFLICT');
  const targetDir = '/nas/pool0/u10001/data/新相册目录';
  assert.equal((await (await save({ targetDir, selectedAlbumIds: [] })).json()).errorCode, 'TASK_NO_ALBUMS');
  const { task } = await (await save({ targetDir, mediaFilter: 'image', realtimeEnabled: true })).json();
  const status = async () => (await miState(router)).accounts.find(a => a.accountId === task.accountId)?.realtimeStatus;
  assert.equal(await status(), 'connected');
  const edited = await (await save({ id: task.id, targetDir, mediaFilter: 'all', enabled: false })).json();
  assert.equal(edited.cursorReset, true);
  assert.equal(await status(), 'disabled');
  router.reset();
  assert.deepEqual((await miState(router)).tasks.map(t => t.id), initial.tasks.map(t => t.id));
});

test('Docker Compose update restarts a stopped stack and log follow reads only new lines', async () => {
  const router = new DemoBackendRouter();
  const api = '/demo/dockerctl/api/';
  const stackName = 'media-stack';
  const status = async () => {
    const { stack } = await (await router.handleFetch(api + 'compose/stack?name=' + stackName)).json();
    return stack.status;
  };
  await postJson(router, api + 'compose/action', { stackName, action: 'stop' });
  assert.equal(await status(), 'stopped');
  await postJson(router, api + 'compose/pull', { stackName });
  assert.equal(await status(), 'running');
  const logs = async (query: string) => (await router.handleFetch(api + 'containers/logs?id=c-jellyfin&timestamps=1&' + query)).json();
  const initial = await logs('tail=100');
  assert.equal(initial.logs.split('\n').length, 100);
  const follow = await logs('tail=100&since=' + encodeURIComponent(initial.fetchedAt));
  assert.match(follow.logs, /^\d{4}-\d{2}-\d{2}T\S+Z .+$/);
  assert.ok(!initial.logs.includes(follow.logs));
});

test('MiCloudBackup verification keeps the report actionable until selected repairs are applied', async () => {
  const router = new DemoBackendRouter();
  const taskId = (await miState(router)).tasks.find(t => t.taskType === 'gallery')!.id;
  const read = async () => (await (await router.handleFetch(miBase + 'tasks/verify-report?taskId=' + taskId)).json()).report;
  const repair = async (actions: object[]) => (await postJson(router, miBase + 'tasks/repair', { taskId, actions })).json();
  await postJson(router, miBase + 'tasks/verify', { taskId, mode: 'deep' });
  const before = await read();
  assert.equal((await miState(router)).recentRuns[0].status, 'partial');
  assert.equal(before.suspectedCorruptedCount, 1);
  const [missing, damaged, edited] = before.items;
  assert.equal((await repair([{ itemId: missing.itemId, action: missing.defaultAction }])).queued, true);
  const partial = await read();
  assert.equal(partial.missingCount, 0);
  assert.deepEqual(partial.items, [damaged, edited]);
  await repair([{ itemId: damaged.itemId, action: 'overwrite' }, { itemId: edited.itemId, action: 'forget' }]);
  const after = await read();
  assert.deepEqual(after.items, []);
  assert.equal(after.totalChecked, before.totalChecked - 1);
  assert.equal((await miState(router)).recentRuns[0].status, 'succeeded');
  assert.equal((await router.handleFetch(miBase + 'tasks/rebuild-report')).status, 404);
});

test('Web app edits round-trip through the dialog payload and refresh the preview and icon', async () => {
  const router = new DemoBackendRouter();
  const { candidates, presets } = await (await router.handleFetch('./api/web-apps/docker-candidates')).json();
  const available = candidates.find((c: DockerWebCandidate) => !c.alreadyLinkedKey);
  const add = applyCandidateToDraft(createEmptyWebAppDraft(), available, presets);
  const created = await (await postJson(router, './api/web-apps/create', buildWebAppMutationPayload(add))).json();
  assert.equal(created.app.target.port, available.suggestedPort);
  const [card] = (await (await router.handleFetch('./api/web-apps')).json()).apps;
  const draft = {
    ...draftFromWebAppCard(card), port: '9444', entryPath: '/console/', openMode: 'proxy_rewrite_base' as const,
    sendForwardedPrefix: true, autoRedirectOnLan: false, resetIcon: true,
  };
  const updated = await (await postJson(router, './api/web-apps/update', buildWebAppMutationPayload(draft, card.key))).json();
  const [saved] = (await (await router.handleFetch('./api/web-apps')).json()).apps;
  assert.deepEqual(saved, updated.app);
  assert.deepEqual(draftFromWebAppCard(saved), { ...draft, resetIcon: false });
  assert.equal(saved.lanProxyPreviewUrl, `web-apps/${card.key}/app/console/`);
  assert.notEqual(saved.iconUrl, card.iconUrl);
});

test('Update Center honors ignore changes, cancellation and completion in the catalog and notifications', async () => {
  const router = new DemoBackendRouter();
  const target = 'plugin:dockerctl';
  const get = async (path: string) => (await router.handleFetch(`./api/${path}`)).json();
  const post = async (action: string, body = {}) => (await postJson(router, `./api/updates/${action}`, body)).json();
  const docker = async () => (await get('catalog')).catalog.packages.find((pkg: CatalogPackage) => pkg.id === 'dockerctl');
  const saved = await (await postJson(router, './api/hub-update/auto', { autoUpdatePlugins: true })).json();
  const auto = extractAutoUpdateStatusPayload(saved);
  assert.equal(auto?.config.autoUpdatePlugins, true);
  assert.deepEqual(extractAutoUpdateStatusPayload((await get('updates')).auto)?.config, auto.config);
  const initial = await docker();
  await post('ignore', { target, mode: 'version', version: initial.version });
  assert.equal((await docker()).status, 'installed');
  assert.equal((await post('check', { target })).checkOutcome.kind, 'ignored_version');
  await post('ignore', { target, mode: 'none' });
  assert.equal((await docker()).status, 'update_available');
  await post('ignore', { target, mode: 'all' });
  assert.equal((await post('check', { target, clearPermanentIgnore: true })).checkOutcome.kind, 'update_available');

  const { batch } = await post('batch/start', { targets: [target, 'hub'] });
  assert.equal(batch.status, 'waiting_hub_restart');
  const [notice] = (await get('notifications')).notifications;
  assert.equal(notice.actionKind, 'hub_cancel_batch_update');
  assert.equal(notice.actionTarget, batch.batchId);
  assert.equal((await post('batch/cancel')).batch.status, 'cancelled');
  assert.equal((await get('updates')).badgeCount, 2);
  assert.equal((await get('notifications')).notifications[0].actionKind, null);

  await post('batch/start', { targets: [target] });
  assert.equal((await get('updates')).batch.status, 'running');
  assert.equal((await get('updates')).batch.status, 'completed');
  assert.equal((await docker()).installedVersion, initial.version);
  assert.equal((await get('updates')).badgeCount, 1);
  router.reset();
  assert.equal((await get('updates')).batch, null);
});

test('CloudSync task edits preserve completion only while direction and paths are unchanged', async () => {
  const router = new DemoBackendRouter();
  for (const app of ['115sync', 'aliyundrivesync']) {
    const base = `/demo/${app}/api/tasks`;
    const read = async () => (await (await router.handleFetch(base)).json()).tasks[0];
    const task = await read();
    const draft = { taskId: task.id, direction: task.direction, nasPath: task.nasPath, cloudPath: task.cloudPath, uploadLimitKbps: 512 };
    await postJson(router, base + '/update', draft);
    const edited = await read();
    assert.deepEqual([edited.uploadLimitKbps, edited.percent, edited.serverConfirmedCompleted], [512, 100, true]);
    const change = app === '115sync' ? { direction: 'upload' } : { cloudPath: task.cloudPath + '/Archive' };
    await postJson(router, base + '/update', { ...draft, ...change });
    const updated = await read();
    assert.deepEqual([updated.id, updated.percent, updated.serverConfirmedCompleted, updated.status], [task.id, 0, false, 'transferring']);
  }
});

test('NVR recording filters, timeline and playback select the requested segment', async () => {
  const router = new DemoBackendRouter();
  const base = '/demo/nvr/api/recordings/';
  const cameraId = 'cam-living';
  const get = async (path: string) => (await router.handleFetch(base + path)).json();
  const { deviceToday } = await get('bounds?cameraId=' + cameraId);
  const list = `list?cameraId=${cameraId}&date=${deviceToday}`;
  const { segments } = await get(list);
  const page = await get(list + '&page=2&pageSize=1');
  assert.deepEqual([page.page, page.totalPages, page.segments], [2, segments.length, [segments[1]]]);
  const { id, startTime: from, endTime: to } = segments[1];
  const byHour = list + '&hour=' + from.slice(11, 13);
  assert.deepEqual((await get(byHour)).segments, [segments[1]]);
  assert.equal((await get(byHour + '&minute=59')).total, 0);
  const range = { cameraId, from, to };
  const timeline = await get('coverage?' + new URLSearchParams(range));
  assert.deepEqual(timeline.coverage, [{ startTime: from, endTime: to }]);
  assert.equal(timeline.motionEvents.length, 1);
  const located = await get('locate?' + new URLSearchParams({ cameraId, from }));
  assert.equal(located.segment.id, id);
  const clip = await (await postJson(router, base + 'prepare-playback', { ...range, continuous: true })).json();
  assert.equal(clip.entries[0].recordingId, id);
});

test('MiCloudBackup QR and imported credentials complete a relogin in place', async () => {
  const router = new DemoBackendRouter();
  const base = '/demo/micloudbackup/api/accounts';
  const reloginAccountId = 'mi_demo_family';
  const qr = await (await postJson(router, `${base}/login-qr/start`, { reloginAccountId })).json();
  assert.match(qr.qrDataUrl, /^data:image\//);
  assert.equal(classifyDemoAnchorInterception(qr.loginUrl).intercepted, true);
  const poll = async () => (await router.handleFetch(`${base}/login-qr/status?flowId=${qr.flowId}`)).json();
  assert.equal((await poll()).status, 'waiting');
  assert.equal((await poll()).status, 'scanned');
  const done = await poll();
  assert.equal(done.status, 'completed');
  assert.equal(done.account.accountId, reloginAccountId);
  assert.equal(done.account.loginMethod, 'qr');
  const imported = await (await postJson(router, `${base}/import-credentials`, { reloginAccountId, curlText: 'demo' })).json();
  assert.equal(imported.account.accountId, reloginAccountId);
  assert.equal(imported.account.loginMethod, 'import');
  assert.equal((await (await router.handleFetch(base)).json()).accounts.length, 2);
});

// Read the displayed text from the synthetic SVG returned by DemoBackendRouter.
function demoImageCode(dataUrl: string) {
  assert.match(dataUrl, /^data:image\/svg\+xml;base64,/);
  const text = atob(dataUrl.split(',')[1]).match(/<text[^>]*>([^<]+)<\/text>/)?.[1];
  assert.ok(text);
  return text;
}

test('MiCloudBackup password login rotates the demo image and accepts only its current code', async () => {
  const router = new DemoBackendRouter();
  const base = '/demo/micloudbackup/api/accounts/login-password';
  const creds = { account: 'demo', password: 'demo-only' };
  const first = await (await postJson(router, `${base}/start`, creds)).json();
  assert.equal(first.status, 'captcha_required');
  const oldCode = demoImageCode(first.captchaDataUrl);
  const { flowId } = first;
  const fresh = await (await postJson(router, `${base}/captcha-refresh`, { flowId })).json();
  assert.equal(fresh.flowId, flowId);
  assert.notEqual(demoImageCode(fresh.captchaDataUrl), oldCode);
  const submit = async (captchaCode: string) => (await postJson(router, `${base}/start`, { ...creds, flowId, captchaCode })).json();
  const retry = await submit(oldCode);
  assert.equal(retry.status, 'captcha_required');
  assert.equal(retry.account, undefined);
  assert.notEqual(retry.captchaDataUrl, fresh.captchaDataUrl);
  const done = await submit(demoImageCode(retry.captchaDataUrl));
  assert.equal(done.status, 'completed');
  assert.equal(done.account.loginMethod, 'password');
  assert.equal((await postJson(router, `${base}/captcha-refresh`, { flowId })).status, 404);
});

test('MiCloudBackup 2FA waits for a send, switches channels, retries a code, and cancels push', async () => {
  const router = new DemoBackendRouter();
  const base = '/demo/micloudbackup/api/accounts/login-password';
  const post = async (action: string, body: unknown) => (await postJson(router, `${base}/${action}`, body)).json();
  const begin = async (account = 'demo-2fa') => {
    const creds = { account, password: 'demo-only', reloginAccountId: 'mi_demo_family' };
    const { flowId, captchaDataUrl } = await post('start', creds);
    const challenge = await post('start', { ...creds, flowId, captchaCode: demoImageCode(captchaDataUrl) });
    assert.equal(challenge.status, 'twofa_required');
    assert.equal(challenge.challengeSent, false);
    assert.deepEqual(challenge.availableChannels.map((c: { channel: string }) => c.channel), ['device_push', 'phone', 'email']);
    return flowId;
  };
  const poll = async (id: string) => (await router.handleFetch(`${base}/twofa-status?flowId=${id}`)).json();
  const flowId = await begin();
  assert.equal((await poll(flowId)).status, 'idle');
  assert.equal((await post('verify', { flowId, code: '123456' })).errorCode, 'LOGIN_INVALID_INPUT');
  for (const channel of ['device_push', 'phone', 'email']) {
    const sent = await post('twofa-select', { flowId, channel });
    assert.equal(sent.status, 'twofa_required');
    assert.equal(sent.channel, channel);
    assert.equal(sent.challengeSent, true);
    assert.equal(sent.availableChannels.length, 3);
    if (channel !== 'device_push') assert.ok(sent.resendCooldownSec > 0);
  }
  assert.equal((await poll(flowId)).status, 'idle');
  const refused = await post('twofa-select', { flowId, channel: 'phone' });
  assert.equal(refused.channel, 'email');
  assert.ok(refused.sendError);
  assert.equal((await post('verify', { flowId, code: '000000' })).errorCode, 'LOGIN_2FA_WRONG');
  const done = await post('verify', { flowId, code: '123456' });
  assert.equal(done.status, 'completed');
  assert.equal(done.account.accountId, 'mi_demo_family');

  const push = await begin();
  await post('twofa-select', { flowId: push, channel: 'device_push' });
  assert.equal((await poll(push)).status, 'waiting');
  const confirmed = await poll(push);
  assert.equal(confirmed.status, 'completed');
  assert.equal(confirmed.account.accountId, 'mi_demo_family');
  const cancelled = await begin();
  await post('twofa-select', { flowId: cancelled, channel: 'device_push' });
  await post('cancel', { flowId: cancelled });
  assert.equal((await poll(cancelled)).errorCode, 'LOGIN_FLOW_NOT_FOUND');
  const pending = await begin();
  router.reset();
  assert.equal((await poll(pending)).errorCode, 'LOGIN_FLOW_NOT_FOUND');
});

const rebuildDraft = {
  name: '继续归档', taskType: 'drive', accountId: 'mi_demo_main', driveScope: 'all', driveSyncMode: 'smart',
  targetDir: '/nas/pool0/u10001/data/原位重建演示目录', schedule: '1h', enabled: true,
};

async function miState(router: DemoBackendRouter): Promise<MiCloudStateResponse> {
  return (await router.handleFetch(miBase + 'state')).json();
}

async function waitForIdle(router: DemoBackendRouter) {
  for (let i = 0; i < 5; i++) {
    const state = await miState(router);
    if (!state.queue.activeTaskId && !state.queue.queuedTaskIds.length) return state;
  }
  assert.fail('Demo queue never became idle');
}

test('MiCloudBackup saves a rebuild draft, reserves the stopped task and resumes it with Run', async () => {
  const router = new DemoBackendRouter();
  const post = (path: string, body: unknown) => postJson(router, miBase + 'tasks/' + path, body);
  const get = async (path: string) => (await router.handleFetch(miBase + path)).json();
  const before = await miState(router);
  assert.ok((await get('storage/dirs')).directories.includes(rebuildDraft.targetDir));
  const save = await post('save', rebuildDraft);
  assert.equal(save.status, 409);
  assert.equal((await save.json()).errorCode, 'TASK_DIR_NOT_EMPTY');
  const { taskId, task, queued } = await (await post('rebuild/start', rebuildDraft)).json();
  assert.equal(queued, true);
  assert.equal(task.runtimeState, 'queued');
  assert.equal(task.schedule, rebuildDraft.schedule);
  assert.ok(!before.tasks.some(t => t.id === taskId));
  const running = await miState(router);
  assert.equal(running.queue.activeTaskId, taskId);
  assert.equal(running.tasks.find(t => t.id === taskId)?.progress?.phase, 'rebuilding');
  await post('stop', { taskId });
  const stopped = (await get('tasks')).tasks.find((t: MiCloudTaskSummary) => t.id === taskId);
  assert.deepEqual([stopped.runtimeState, stopped.rebuildPending, stopped.progress], ['idle', true, null]);
  assert.equal((await post('rebuild/start', rebuildDraft)).status, 409);
  const change = await post('save', { ...rebuildDraft, id: taskId, driveSyncMode: 'strict' });
  assert.equal((await change.json()).errorCode, 'REBUILD_PENDING');
  const resumed = await (await post('run', { taskId })).json();
  assert.deepEqual([resumed.taskId, resumed.mode], [taskId, 'rebuild_sync']);
  const finished = await waitForIdle(router);
  assert.equal(finished.tasks.length, before.tasks.length + 1);
  assert.equal(finished.tasks.find(t => t.id === taskId)?.rebuildPending, false);
  const run = finished.recentRuns[0];
  assert.equal(run.taskId, taskId);
  assert.ok(run.localOnlyReportPath?.startsWith(rebuildDraft.targetDir));
  const report = (id: string) => router.handleFetch(miBase + `tasks/rebuild-report?taskId=${id}&runId=${run.runId}`);
  assert.equal((await report(before.tasks[0].id)).status, 404);
  const download = await report(taskId);
  assert.match(download.headers.get('content-type') ?? '', /^text\/plain/);
  assert.match(await download.text(), /本地独有/);
  const failures = async () => get('tasks/failed?taskId=' + taskId);
  const { items, conflictCount } = await failures();
  assert.ok(conflictCount > 1 && items.every((item: MiCloudFailedItem) => item.isRebuildConflict));
  await post('retry-failed', { taskId });
  assert.equal((await (await post('clear-failed', { taskId })).json()).cleared, 0);
  assert.equal((await post('resolve-conflicts', { taskId, defaultAction: 'keep_cloud' })).status, 400);
  assert.equal((await failures()).conflictCount, conflictCount);
  const single = buildConflictRequest(taskId, items, conflictCount, '', new Map([[items[0].itemId, 'keep_local']]));
  assert.ok(single);
  assert.equal((await (await post('resolve-conflicts', single)).json()).queued, true);
  await waitForIdle(router);
  assert.equal((await failures()).conflictCount, conflictCount - 1);
  await post('delete', { taskId });
  assert.equal((await report(taskId)).status, 404);
  assert.ok(!(await miState(router)).recentRuns.some(r => r.taskId === taskId));
});

test('MiCloudBackup applies a bulk choice across pages with a last-page exception', async () => {
  const router = new DemoBackendRouter();
  router.plugins.micloudbackup = new MiCloudBackupMock(undefined, Array.from({ length: 201 }, (_, i) => ({
    relPath: `演示/文档-${i}.txt`, status: 'different', allowedDecisions: ['keep_local', 'keep_both'],
  })));
  const { taskId } = await (await postJson(router, miBase + 'tasks/rebuild/start', rebuildDraft)).json();
  const state = await waitForIdle(router);
  assert.equal(state.recentRuns[0].localOnlyReportPath, null);
  const page = async (offset: number) => (await router.handleFetch(miBase + `tasks/failed?taskId=${taskId}&offset=${offset}`)).json();
  const first = await page(0);
  const last = await page(first.nextOffset);
  assert.deepEqual([first.conflictCount, first.ordinaryCount, first.items.length, first.nextOffset], [201, 0, 200, 200]);
  assert.deepEqual([last.conflictCount, last.offset, last.items.length, last.nextOffset], [201, 200, 1, null]);
  const items: MiCloudFailedItem[] = [...first.items, ...last.items];
  assert.equal(new Set(items.map(item => item.itemId)).size, 201);
  const request = buildConflictRequest(taskId, items, first.conflictCount, 'keep_local', new Map([[last.items[0].itemId, 'keep_both']]));
  assert.ok(request);
  const response = await postJson(router, miBase + 'tasks/resolve-conflicts', request);
  assert.equal((await response.json()).queued, true);
  const latest = (await waitForIdle(router)).recentRuns[0];
  assert.deepEqual([latest.triggerType, latest.downloadedCount, latest.skippedCount], ['resolve_conflicts', 1, 200]);
  assert.equal((await page(0)).conflictCount, 0);
});

test('MiCloudBackup clears ordinary failures without rewriting history and prunes runs permanently', async () => {
  const router = new DemoBackendRouter();
  const before = await miState(router);
  const taskId = before.tasks[0].id;
  const { items } = await (await router.handleFetch(miBase + 'tasks/failed?taskId=' + taskId)).json();
  assert.ok(items[0].errorCode && items[0].errorMessage && items[0].attempts > 0);
  await postJson(router, miBase + 'tasks/clear-failed', { taskId });
  const after = await miState(router);
  assert.equal(after.tasks[0].failedCount, 0);
  assert.deepEqual(after.recentRuns, before.recentRuns);
  const setLimit = async (limit: number) => (await postJson(router, miBase + 'runs/settings', { limit })).json();
  await setLimit(50);
  for (let i = 0; i < 31; i++) await postJson(router, miBase + 'tasks/run', { taskId });
  assert.equal((await setLimit(30)).deletedCount, before.recentRuns.length + 1);
  assert.equal((await setLimit(50)).recentRuns.length, 30);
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
  assert.ok(offlineHtml.includes('data-demo-mode="offline"'));
  assert.doesNotMatch(offlineHtml, /type=["']module["']/i);
  assert.ok(offlineHtml.includes('<style>') && offlineHtml.includes('<script>'));
  const zip = fs.readFileSync(path.join(DEMO_ROOT, 'dist', 'site', 'xiaomi-nas-plugin-hub-demo-offline.zip'));
  assert.equal(zip.readUInt32LE(0), 0x04034b50);
  assert.ok(zip.includes('xiaomi-nas-plugin-hub-demo/index.html'));
  assert.ok(!offlineHtml.includes('src="./assets/'));
});
