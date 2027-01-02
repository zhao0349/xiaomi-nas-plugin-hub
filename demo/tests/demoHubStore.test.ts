import assert from 'node:assert/strict';
import test from 'node:test';
import { DemoBackendRouter } from '../src/mocks/router.ts';
import { summarizeDiagnosticsReport, type DiagnosticsReport } from '../../frontend/src/lib/diagnosticsClient.ts';
import {
  derivePluginCardModel,
  type CatalogPackage,
  type PluginInfoDetail,
} from '../../frontend/src/lib/pluginCardState.ts';

test('plugin diagnostics stay scoped in preview, direct and prepared downloads', async () => {
  const router = new DemoBackendRouter();
  const query = 'includeLogs=1&windowMinutes=15&pluginId=devicemanager';
  const preview = await (await router.handleFetch(`./api/diagnostics?${query}`)).json();
  const prepared = await (await router.handleFetch('./api/diagnostics/prepare-download', {
    method: 'POST', bodyText: JSON.stringify({ includeLogs: true, windowMinutes: 15, pluginId: 'devicemanager' }),
  })).json();
  assert.equal(prepared.browserDownloadUrl, `api/diagnostics/download?${query}`);
  const download = await (await router.handleFetch(prepared.browserDownloadUrl)).json();
  for (const report of [preview.diagnostics, download]) {
    assert.equal(report.scope.pluginId, 'devicemanager');
    assert.deepEqual(report.plugins.packages.map((p: { id: string }) => p.id), ['devicemanager']);
    assert.equal(report.logs.entries[0].unit, report.plugins.packages[0].service);
    assert.ok(!('host' in report) && !('preflight' in report) && !('marketSources' in report.hub));
  }
  assert.equal((await router.handleFetch('./api/diagnostics?pluginId=no-such-plugin')).status, 404);
  assert.equal((await router.handleFetch('./api/diagnostics?pluginId=')).status, 400);
});

test('scoped v2 diagnostics preview and ZIP have independent filters and settings persist until reset', async () => {
  const router = new DemoBackendRouter();
  const root = './api/diagnostics';
  const q = 'scope=plugins&pluginIds=devicemanager%2Cdockerctl&windowMinutes=0';
  const preview = await (await router.handleFetch(`${root}?${q}&source=dockerctl&level=warning&page=1`)).json();
  const report = preview.diagnostics;
  assert.deepEqual(report.scope, { kind: 'plugins', pluginIds: ['devicemanager', 'dockerctl'] });
  assert.equal(report.schemaVersion, 3);
  assert.ok(!('host' in report) && report.logs.entries.length);
  assert.ok(report.logs.entries.every((e: { source: string; level: string }) => e.source === 'dockerctl' && e.level === 'warning'));
  const prepared = await (await router.handleFetch(`${root}/prepare-download`, {
    method: 'POST', bodyText: JSON.stringify({ scope: 'plugins', pluginIds: ['devicemanager','dockerctl'], windowMinutes: 0 }),
  })).json();
  const res = await router.handleFetch(prepared.browserDownloadUrl);
  assert.equal(res.headers.get('content-type'), 'application/zip');
  const buf = new Uint8Array(await res.arrayBuffer());
  const view = new DataView(buf.buffer);
  const files: Record<string,string> = {};
  for (let cursor=0; view.getUint32(cursor,true)===0x04034b50;) {
    const size=view.getUint32(cursor+18,true), n=view.getUint16(cursor+26,true), start=cursor+30+n;
    const decoder = new TextDecoder();
    files[decoder.decode(buf.slice(cursor+30,start))]=decoder.decode(buf.slice(start,start+size));
    cursor=start+size;
  }
  const exported=JSON.parse(files['diagnostics.json']);
  assert.deepEqual(exported.scope, report.scope);
  assert.ok(exported.logs.entries.some((e: { source: string; level: string })=>e.source==='devicemanager' && e.level==='info'));
  assert.ok(files['diagnostics.txt'].includes(exported.generatedAt));
  assert.ok(files['diagnostics.txt'].includes('event=service_started'));
  assert.equal((await router.handleFetch(`${root}?scope=plugins&pluginIds=`)).status,400);
  const all = await (await router.handleFetch(`${root}?scope=all&windowMinutes=60&page=2&cursor=200`)).json();
  assert.equal(all.diagnostics.pagination.page, 2);
  const overview=await (await router.handleFetch(`${root}?scope=overview&windowMinutes=60`)).json();
  assert.equal(overview.diagnostics.logs.entries.length,0);
  const endpoint='./api/log-settings';
  assert.equal((await (await router.handleFetch(endpoint)).json()).settings.level,'INFO');
  const saved=await router.handleFetch(endpoint,{method:'POST',bodyText:JSON.stringify({level:'DEBUG',maxFileMiB:3})});
  assert.equal(saved.status,200);
  assert.deepEqual((await (await router.handleFetch(endpoint)).json()).settings,{level:'DEBUG',maxFileMiB:3});
  assert.equal((await router.handleFetch(endpoint,{method:'POST',bodyText:JSON.stringify({level:'DEBUG',maxFileMiB:100})})).status,400);
});

test('Hub Store mock exposes 5 lifecycle states, officialApps, CRUD, diagnostics, and reset', async () => {
  const router = new DemoBackendRouter();

  const catRes = await router.handleFetch('./api/catalog');
  assert.equal(catRes.status, 200);
  const catData = (await catRes.json()) as {
    ok: boolean;
    catalog: {
      categories: Array<{ id: string; label: string }>;
      packages: CatalogPackage[];
      officialApps: Array<{ id: string; status: string; healthy?: boolean; system?: boolean }>;
    };
  };
  assert.equal(catData.ok, true);
  assert.equal(catData.catalog.packages.length, 11);

  const byId = new Map(catData.catalog.packages.map((p) => [p.id, p]));
  assert.equal(byId.get('devicemanager')?.status, 'installed');
  assert.equal(byId.get('devicemanager')?.nativeProjectionKey, 'xmhubdevicemanager');
  assert.equal(byId.get('dockerctl')?.status, 'update_available');
  assert.equal(byId.get('aliyundrivesync')?.status, 'not_installed');
  assert.equal(byId.get('aliyundrivesync')?.managed, false);
  assert.equal(byId.get('115sync')?.status, 'entry_missing');
  assert.equal(byId.get('qbittorrent')?.status, 'external');
  assert.equal(byId.get('qbittorrent')?.managed, false);
  assert.ok(catData.catalog.officialApps.some((a) => a.healthy === false));
  assert.ok(catData.catalog.officialApps.some((a) => a.healthy === true && a.system === true));
  assert.ok(catData.catalog.officialApps.some((a) => a.healthy === true && a.system === false));

  // Install, uninstall preserving residualData (must still allow direct reinstall), and clean-data
  const installRes = await router.handleFetch('./api/install', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'aliyundrivesync' }),
  });
  assert.equal(installRes.status, 200);
  const afterInstall = (await (await router.handleFetch('./api/catalog')).json()) as typeof catData;
  assert.equal(afterInstall.catalog.packages.find((p) => p.id === 'aliyundrivesync')?.status, 'installed');

  const uninstKeep = await router.handleFetch('./api/uninstall', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'aliyundrivesync', cleanMode: 'none' }),
  });
  assert.equal(uninstKeep.status, 200);
  const afterUninst = (await (await router.handleFetch('./api/catalog')).json()) as typeof catData;
  const aliyunRetained = afterUninst.catalog.packages.find((p) => p.id === 'aliyundrivesync');
  assert.ok(aliyunRetained);
  assert.equal(aliyunRetained.status, 'not_installed');
  assert.equal(aliyunRetained.managed, false);
  assert.equal(aliyunRetained.marketPackageAvailable, true);
  assert.equal(aliyunRetained.retainedOnly, false);
  assert.equal(aliyunRetained.residualData?.present, true);
  assert.equal(aliyunRetained.residualData?.hasAllOnly, false);

  const aliyunCardVm = derivePluginCardModel(aliyunRetained);
  assert.equal(aliyunCardVm.footer.layout, 'not-installed');
  if (aliyunCardVm.footer.layout === 'not-installed') {
    assert.equal(aliyunCardVm.footer.canInstall, true);
    assert.equal(aliyunCardVm.footer.canCleanData, true);
  }

  const aliyunInfoKeep = (await (await router.handleFetch('./api/plugin/info?id=aliyundrivesync')).json()) as {
    ok: boolean;
    plugin: PluginInfoDetail;
  };
  assert.equal(aliyunInfoKeep.ok, true);
  assert.equal(aliyunInfoKeep.plugin.retainedOnly, false);
  assert.equal(aliyunInfoKeep.plugin.managed, false);
  assert.equal(aliyunInfoKeep.plugin.nativeProjectionAvailable, false);
  assert.equal(aliyunInfoKeep.plugin.nativeProjectionKey, null);
  assert.equal(aliyunInfoKeep.plugin.installDir, null);
  assert.equal(aliyunInfoKeep.plugin.service, null);
  assert.equal(aliyunInfoKeep.plugin.residualData?.present, true);
  assert.equal(aliyunInfoKeep.plugin.storage?.appBytes, 0);
  assert.ok((aliyunInfoKeep.plugin.storage?.dataBytes ?? 0) > 0);

  // Direct reinstall without cleaning data must succeed
  const directReinstallRes = await router.handleFetch('./api/install', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'aliyundrivesync' }),
  });
  assert.equal(directReinstallRes.status, 200);
  const afterDirectReinstall = (await (await router.handleFetch('./api/catalog')).json()) as typeof catData;
  const aliyunReinstalled = afterDirectReinstall.catalog.packages.find((p) => p.id === 'aliyundrivesync');
  assert.equal(aliyunReinstalled?.status, 'installed');
  assert.equal(aliyunReinstalled?.residualData, null);

  // Clean-data rejects installed plugins (409), and works after keep-data uninstall
  const cleanInstalledRes = await router.handleFetch('./api/plugin/clean-data', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'devicemanager', cleanMode: 'config', confirmClean: true }),
  });
  assert.equal(cleanInstalledRes.status, 409);

  const uninstKeepAgain = await router.handleFetch('./api/uninstall', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'aliyundrivesync', cleanMode: 'none' }),
  });
  assert.equal(uninstKeepAgain.status, 200);

  const cleanRes = await router.handleFetch('./api/plugin/clean-data', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'aliyundrivesync', cleanMode: 'config', confirmClean: true }),
  });
  assert.equal(cleanRes.status, 200);
  const afterClean = (await (await router.handleFetch('./api/catalog')).json()) as typeof catData;
  const aliyunAfterClean = afterClean.catalog.packages.find((p) => p.id === 'aliyundrivesync');
  assert.ok(aliyunAfterClean);
  assert.equal(aliyunAfterClean.residualData, null);
  assert.equal(aliyunAfterClean.retainedOnly, false);
  const aliyunAfterCleanVm = derivePluginCardModel(aliyunAfterClean);
  assert.equal(aliyunAfterCleanVm.footer.layout, 'not-installed');
  if (aliyunAfterCleanVm.footer.layout === 'not-installed') {
    assert.equal(aliyunAfterCleanVm.footer.canInstall, true);
    assert.equal(aliyunAfterCleanVm.footer.canCleanData, false);
  }
  const aliyunInfoCleaned = (await (await router.handleFetch('./api/plugin/info?id=aliyundrivesync')).json()) as {
    ok: boolean;
    plugin: PluginInfoDetail;
  };
  assert.equal(aliyunInfoCleaned.plugin.storage, null);

  // External plugin (qbittorrent) lifecycle guards & read-only info
  const extCleanRes = await router.handleFetch('./api/plugin/clean-data', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'qbittorrent', cleanMode: 'config', confirmClean: true }),
  });
  assert.equal(extCleanRes.status, 409);
  const extCleanBody = (await extCleanRes.json()) as { ok: boolean; error?: string };
  assert.ok(extCleanBody.error?.includes('由外部渠道安装'));
  const extInstallRes = await router.handleFetch('./api/install', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'qbittorrent' }),
  });
  assert.equal(extInstallRes.status, 409);
  const extClearCacheRes = await router.handleFetch('./api/plugin/clear-cache', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'qbittorrent' }),
  });
  assert.equal(extClearCacheRes.status, 400);
  const extStopRes = await router.handleFetch('./api/plugin/stop', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'qbittorrent' }),
  });
  assert.equal(extStopRes.status, 400);
  const extInfoBody = (await (await router.handleFetch('./api/plugin/info?id=qbittorrent')).json()) as {
    ok: boolean;
    plugin: PluginInfoDetail;
  };
  assert.equal(extInfoBody.ok, true);
  assert.equal(extInfoBody.plugin.signatureStatus, null);
  assert.equal(extInfoBody.plugin.signatureVerified, false);
  assert.equal(extInfoBody.plugin.signerFingerprint, null);
  assert.equal(extInfoBody.plugin.service, null);
  assert.equal(extInfoBody.plugin.serviceStatus, 'external');
  assert.equal(extInfoBody.plugin.installDir, null);
  assert.equal(extInfoBody.plugin.storage, null);
  assert.deepEqual(extInfoBody.plugin.dataDirs, []);

  // Plugin service stop -> start -> restart transitions in demo mock
  const stopDkRes = await router.handleFetch('./api/plugin/stop', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'dockerctl' }),
  });
  assert.equal(stopDkRes.status, 200);
  const stopDkBody = (await stopDkRes.json()) as { ok: boolean; serviceStatus: string };
  assert.equal(stopDkBody.serviceStatus, 'inactive');
  const catStopped = (await (await router.handleFetch('./api/catalog')).json()) as typeof catData;
  assert.equal(catStopped.catalog.packages.find((p) => p.id === 'dockerctl')?.serviceStatus, 'inactive');

  const startDkRes = await router.handleFetch('./api/plugin/start', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'dockerctl' }),
  });
  assert.equal(startDkRes.status, 200);
  assert.equal(((await startDkRes.json()) as { serviceStatus: string }).serviceStatus, 'active');

  const restartDkRes = await router.handleFetch('./api/plugin/restart', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'dockerctl' }),
  });
  assert.equal(restartDkRes.status, 200);
  assert.equal(((await restartDkRes.json()) as { serviceStatus: string }).serviceStatus, 'active');

  // entry_missing plugin (115sync) keeps deployment reason in status/statusLabel while syncing serviceStatus in catalog & info
  const stop115Res = await router.handleFetch('./api/plugin/stop', {
    method: 'POST',
    bodyText: JSON.stringify({ id: '115sync' }),
  });
  assert.equal(stop115Res.status, 200);
  assert.equal(((await stop115Res.json()) as { serviceStatus: string }).serviceStatus, 'inactive');
  const cat115Stopped = (await (await router.handleFetch('./api/catalog')).json()) as typeof catData;
  const pkg115Stopped = cat115Stopped.catalog.packages.find((p) => p.id === '115sync');
  assert.equal(pkg115Stopped?.status, 'entry_missing');
  assert.equal(pkg115Stopped?.statusLabel, '部署文件缺失');
  assert.equal(pkg115Stopped?.serviceStatus, 'inactive');
  const info115Stopped = (await (await router.handleFetch('./api/plugin/info?id=115sync')).json()) as {
    ok: boolean;
    plugin: PluginInfoDetail;
  };
  assert.equal(info115Stopped.ok, true);
  assert.equal(info115Stopped.plugin.status, 'entry_missing');
  assert.equal(info115Stopped.plugin.statusLabel, '部署文件缺失');
  assert.equal(info115Stopped.plugin.serviceStatus, 'inactive');
  const start115Res = await router.handleFetch('./api/plugin/start', {
    method: 'POST',
    bodyText: JSON.stringify({ id: '115sync' }),
  });
  assert.equal(start115Res.status, 200);
  const info115Started = (await (await router.handleFetch('./api/plugin/info?id=115sync')).json()) as {
    ok: boolean;
    plugin: PluginInfoDetail;
  };
  assert.equal(info115Started.plugin.serviceStatus, 'active');

  // Plugin info & clear cache
  const infoRes = await router.handleFetch('./api/plugin/info?id=dockerctl');
  assert.equal(infoRes.status, 200);
  const infoBody = (await infoRes.json()) as { ok: boolean; plugin: PluginInfoDetail };
  assert.equal(infoBody.plugin.canClearCache, true);
  assert.deepEqual(infoBody.plugin.dataDirs, [
    '/data/backup/plugins/dockerctl/state',
    '/data/backup/plugins/dockerctl/compose',
    '/data/plugin/dockerctl/bin',
  ]);
  assert.deepEqual(infoBody.plugin.storage?.dataPaths, infoBody.plugin.dataDirs);
  assert.equal(infoBody.plugin.dataDirs.includes('/nas/pool0/u10001/data'), false);
  const unconfirmedUninst = await router.handleFetch('./api/uninstall', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'dockerctl', cleanMode: 'config' }),
  });
  assert.equal(unconfirmedUninst.status, 409);
  await router.handleFetch('./api/plugin/clear-cache', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'dockerctl' }),
  });
  const infoCleared = (await (await router.handleFetch('./api/plugin/info?id=dockerctl')).json()) as typeof infoBody;
  assert.equal(infoCleared.plugin.canClearCache, false);

  // dockerctl two-tier cleanup: keep-data uninstall -> config clean leaves tier-2 -> all clean -> direct reinstall
  const dkUninstKeep = await router.handleFetch('./api/uninstall', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'dockerctl', cleanMode: 'none' }),
  });
  assert.equal(dkUninstKeep.status, 200);
  const dkAfterKeep = (await (await router.handleFetch('./api/catalog')).json()) as typeof catData;
  const dkKeepPkg = dkAfterKeep.catalog.packages.find((p) => p.id === 'dockerctl');
  assert.ok(dkKeepPkg);
  assert.equal(dkKeepPkg.managed, false);
  assert.equal(dkKeepPkg.retainedOnly, false);
  assert.equal(dkKeepPkg.residualData?.hasConfig, true);
  assert.equal(dkKeepPkg.residualData?.hasAllOnly, true);
  const dkKeepVm = derivePluginCardModel(dkKeepPkg);
  assert.equal(dkKeepVm.footer.layout, 'not-installed');
  if (dkKeepVm.footer.layout === 'not-installed') {
    assert.equal(dkKeepVm.footer.canInstall, true);
    assert.equal(dkKeepVm.footer.canCleanData, true);
  }
  assert.equal(
    (await router.handleFetch('./api/uninstall', {
      method: 'POST',
      bodyText: JSON.stringify({ id: 'dockerctl', cleanMode: 'none' }),
    })).status,
    409,
  );
  assert.equal(
    (await router.handleFetch('./api/plugin/clear-cache', {
      method: 'POST',
      bodyText: JSON.stringify({ id: 'dockerctl' }),
    })).status,
    400,
  );
  assert.equal(
    (await router.handleFetch('./api/plugin/clean-data', {
      method: 'POST',
      bodyText: JSON.stringify({ id: 'dockerctl', cleanMode: 'config' }),
    })).status,
    409,
  );

  const dkCleanTier1 = await router.handleFetch('./api/plugin/clean-data', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'dockerctl', cleanMode: 'config', confirmClean: true }),
  });
  assert.equal(dkCleanTier1.status, 200);
  const dkAfterTier1 = (await (await router.handleFetch('./api/catalog')).json()) as typeof catData;
  const dkTier1Pkg = dkAfterTier1.catalog.packages.find((p) => p.id === 'dockerctl');
  assert.ok(dkTier1Pkg);
  assert.equal(dkTier1Pkg.retainedOnly, false);
  assert.equal(dkTier1Pkg.storedDataVersion, null);
  assert.equal(dkTier1Pkg.residualData?.present, true);
  assert.equal(dkTier1Pkg.residualData?.hasConfig, false);
  assert.equal(dkTier1Pkg.residualData?.hasAllOnly, true);
  const dkTier1Vm = derivePluginCardModel(dkTier1Pkg);
  assert.equal(dkTier1Vm.footer.layout, 'not-installed');
  if (dkTier1Vm.footer.layout === 'not-installed') {
    assert.equal(dkTier1Vm.footer.canInstall, true);
    assert.equal(dkTier1Vm.footer.canCleanData, true);
  }

  const dkCleanTier2 = await router.handleFetch('./api/plugin/clean-data', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'dockerctl', cleanMode: 'all', confirmClean: true }),
  });
  assert.equal(dkCleanTier2.status, 200);
  const dkAfterTier2 = (await (await router.handleFetch('./api/catalog')).json()) as typeof catData;
  assert.equal(dkAfterTier2.catalog.packages.find((p) => p.id === 'dockerctl')?.residualData, null);
  const dkInfoAfterTier2 = (await (await router.handleFetch('./api/plugin/info?id=dockerctl')).json()) as {
    ok: boolean;
    plugin: PluginInfoDetail;
  };
  assert.equal(dkInfoAfterTier2.plugin.storage, null);

  const dkReinstall = await router.handleFetch('./api/install', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'dockerctl' }),
  });
  assert.equal(dkReinstall.status, 200);
  const dkAfterReinstall = (await (await router.handleFetch('./api/catalog')).json()) as typeof catData;
  assert.equal(dkAfterReinstall.catalog.packages.find((p) => p.id === 'dockerctl')?.status, 'installed');
  const dkInfoReinstalled = (await (await router.handleFetch('./api/plugin/info?id=dockerctl')).json()) as {
    ok: boolean;
    plugin: PluginInfoDetail;
  };
  assert.equal(dkInfoReinstalled.plugin.managed, true);
  assert.equal(dkInfoReinstalled.plugin.canClearCache, true);
  assert.ok((dkInfoReinstalled.plugin.storage?.cacheBytes ?? 0) > 0);

  // Isolated router checks: webdav unixSocket clearing after uninstall & pruning retained-only entries when emptied
  const isoRouter = new DemoBackendRouter();
  assert.equal(
    ((await (await isoRouter.handleFetch('./api/plugin/info?id=webdav')).json()) as { plugin: PluginInfoDetail }).plugin.unixSocket,
    '/run/xmhub/webdav.sock',
  );
  assert.equal(
    (await isoRouter.handleFetch('./api/uninstall', {
      method: 'POST',
      bodyText: JSON.stringify({ id: 'webdav', cleanMode: 'none' }),
    })).status,
    200,
  );
  const webdavCatAfterUninst = (await (await isoRouter.handleFetch('./api/catalog')).json()) as typeof catData;
  assert.equal(webdavCatAfterUninst.catalog.packages.find((p) => p.id === 'webdav')?.managed, false);
  const webdavInfoAfterUninst = (await (await isoRouter.handleFetch('./api/plugin/info?id=webdav')).json()) as {
    plugin: PluginInfoDetail;
  };
  assert.equal(webdavInfoAfterUninst.plugin.unixSocket, null);
  assert.equal(webdavInfoAfterUninst.plugin.nativeProjectionAvailable, false);
  assert.equal(webdavInfoAfterUninst.plugin.nativeProjectionKey, null);

  await isoRouter.handleFetch('./api/install', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'aliyundrivesync' }),
  });
  const aliyunPkgMut = isoRouter.hubStore.getCatalogPackages().find((p) => p.id === 'aliyundrivesync') as CatalogPackage;
  aliyunPkgMut.marketPackageAvailable = false;
  await isoRouter.handleFetch('./api/uninstall', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'aliyundrivesync', cleanMode: 'none' }),
  });
  const retainedCat = (await (await isoRouter.handleFetch('./api/catalog')).json()) as typeof catData;
  assert.equal(retainedCat.catalog.packages.find((p) => p.id === 'aliyundrivesync')?.retainedOnly, true);
  assert.equal(
    (await isoRouter.handleFetch('./api/plugin/clean-data', {
      method: 'POST',
      bodyText: JSON.stringify({ id: 'aliyundrivesync', cleanMode: 'config', confirmClean: true }),
    })).status,
    200,
  );
  const prunedAfterCleanData = (await (await isoRouter.handleFetch('./api/catalog')).json()) as typeof catData;
  assert.equal(prunedAfterCleanData.catalog.packages.some((p) => p.id === 'aliyundrivesync'), false);

  const webdavPkgMut = isoRouter.hubStore.getCatalogPackages().find((p) => p.id === 'webdav') as CatalogPackage;
  webdavPkgMut.marketPackageAvailable = false;
  await isoRouter.handleFetch('./api/install', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'webdav' }),
  });
  assert.equal(
    (await isoRouter.handleFetch('./api/uninstall', {
      method: 'POST',
      bodyText: JSON.stringify({ id: 'webdav', cleanMode: 'all', confirmClean: true }),
    })).status,
    200,
  );
  const prunedAfterUninstAll = (await (await isoRouter.handleFetch('./api/catalog')).json()) as typeof catData;
  assert.equal(prunedAfterUninstAll.catalog.packages.some((p) => p.id === 'webdav'), false);

  // Diagnostics & Hub Update
  const diagRes = await router.handleFetch('./api/diagnostics?includeLogs=0');
  assert.equal(diagRes.status, 200);
  const diagBody = (await diagRes.json()) as {
    ok: boolean;
    downloadBridge: { androidNormalDownload: boolean; windowsMicroApp: boolean; browserHttp: boolean };
    diagnostics: DiagnosticsReport & {
      schemaVersion: number;
      options: { windowMinutes: number; fullLogs?: boolean };
      hub: {
        version: string;
        nativeProjectionKeys: string[];
        filesPresence: { webAppsJson: boolean };
        webApps: { count: number; pinnedCount: number };
      };
    };
  };
  assert.deepEqual(diagBody.downloadBridge, {
    androidNormalDownload: false,
    windowsMicroApp: false,
    browserHttp: true,
  });
  assert.equal(diagBody.diagnostics.schemaVersion, 2);
  assert.equal(diagBody.diagnostics.options.windowMinutes, 60);
  assert.equal(diagBody.diagnostics.options.fullLogs, false);
  assert.equal(diagBody.diagnostics.hub.version, '1.6.1');
  assert.equal(diagBody.diagnostics.hub.filesPresence.webAppsJson, true);
  assert.equal(diagBody.diagnostics.hub.webApps.count, 2);
  assert.ok(diagBody.diagnostics.hub.nativeProjectionKeys.includes('xmhubweb12001'));
  assert.equal(diagBody.diagnostics.hub.unixSocket?.proxyUser, 'www-data');
  const diagPackages = diagBody.diagnostics.plugins?.packages ?? [];
  const songloftDiag = diagPackages.find((p) => p.id === 'songloft');
  assert.deepEqual(songloftDiag?.unixSocket, {
    path: '/run/xmhub-songloft/http.sock',
    present: true,
    mode: '0600',
    group: 'root',
    proxyUser: 'root',
    proxyAccessible: true,
  });
  const diagSummary = summarizeDiagnosticsReport(diagBody.diagnostics);
  assert.equal(diagSummary.overallTone, 'ok');
  assert.equal(diagSummary.issueCount, 0);
  const diagLogsRes = await router.handleFetch('./api/diagnostics?includeLogs=1&windowMinutes=180');
  assert.equal(diagLogsRes.status, 200);
  const diagLogsBody = (await diagLogsRes.json()) as {
    diagnostics: { options: { includeLogs: boolean; windowMinutes: number }; logs: { unitsQueried: string[] } };
  };
  assert.equal(diagLogsBody.diagnostics.options.includeLogs, true);
  assert.equal(diagLogsBody.diagnostics.options.windowMinutes, 180);
  assert.ok(diagLogsBody.diagnostics.logs.unitsQueried.includes('syslog:xiaomi-plugin-hub-restore'));

  const diagDownloadRes = await router.handleFetch('./api/diagnostics/download?includeLogs=1&windowMinutes=180');
  assert.equal(diagDownloadRes.status, 200);
  assert.ok((diagDownloadRes.headers.get('Content-Disposition') || '').includes('attachment'));
  const diagDownloadJson = JSON.parse(await diagDownloadRes.text()) as {
    options: { fullLogs?: boolean; maxBytes: number };
  };
  assert.equal(diagDownloadJson.options.fullLogs, true);
  assert.equal(diagDownloadJson.options.maxBytes, 16 * 1024 * 1024);

  const diagPrepRes = await router.handleFetch('./api/diagnostics/prepare-download', {
    method: 'POST',
    bodyText: JSON.stringify({ includeLogs: true, windowMinutes: 180 }),
  });
  assert.equal(diagPrepRes.status, 200);
  const diagPrepBody = (await diagPrepRes.json()) as {
    ok: boolean;
    fileServicePath: string;
    browserDownloadUrl: string;
  };
  assert.equal(diagPrepBody.ok, true);
  assert.ok(diagPrepBody.fileServicePath.startsWith('/pool0/data/PluginHub-Exports/diagnostics/'));
  assert.equal(diagPrepBody.browserDownloadUrl, 'api/diagnostics/download?includeLogs=1&windowMinutes=180');

  const nvrSnapPrepRes = await router.handleFetch('/demo/nvr/api/snapshots/prepare-download?filename=cam1.png', {
    method: 'POST',
    bodyBytesLength: 2048,
  });
  assert.equal(nvrSnapPrepRes.status, 200);
  const nvrSnapPrepBody = (await nvrSnapPrepRes.json()) as {
    ok: boolean;
    fileServicePath: string;
    filename: string;
  };
  assert.equal(nvrSnapPrepBody.ok, true);
  assert.equal(nvrSnapPrepBody.filename, 'cam1.png');
  assert.equal(nvrSnapPrepBody.fileServicePath, '/pool0/data/PluginHub-Exports/nvr-snapshots/cam1.png');
  // Retired legacy Hub update routes return 404
  const updRes = await router.handleFetch('./api/hub-update/check', { method: 'POST', bodyText: '{}' });
  assert.equal(updRes.status, 404);
  const autoGetRes = await router.handleFetch('./api/hub-update/auto');
  assert.equal(autoGetRes.status, 404);

  // Auto-update config & status via /api/updates
  const updatesSnapshot = (await (await router.handleFetch('./api/updates')).json()) as {
    ok: boolean;
    auto?: {
      config: { autoUpdateHub: boolean; autoUpdatePlugins: boolean; includeThirdPartySources: boolean };
      idleProfile: { windowLabel: string };
      history: unknown[];
    } | null;
  };
  assert.equal(updatesSnapshot.ok, true);
  assert.ok(updatesSnapshot.auto);
  assert.equal('ok' in updatesSnapshot.auto, false);
  assert.equal(updatesSnapshot.auto.config.autoUpdateHub, false);
  assert.equal(updatesSnapshot.auto.config.autoUpdatePlugins, false);
  assert.equal(updatesSnapshot.auto.config.includeThirdPartySources, false);
  assert.ok(updatesSnapshot.auto.history.length >= 1);

  const autoUpdated = (await (
    await router.handleFetch('./api/hub-update/auto', {
      method: 'POST',
      bodyText: JSON.stringify({ autoUpdateHub: true, autoUpdatePlugins: true, includeThirdPartySources: true }),
    })
  ).json()) as {
    ok: boolean;
    config: { autoUpdateHub: boolean; autoUpdatePlugins: boolean; includeThirdPartySources: boolean };
  };
  assert.equal(autoUpdated.ok, true);
  assert.equal(autoUpdated.config.autoUpdateHub, true);
  assert.equal(autoUpdated.config.autoUpdatePlugins, true);
  assert.equal(autoUpdated.config.includeThirdPartySources, true);

  // Reset restores initial state
  router.reset();
  const afterReset = (await (await router.handleFetch('./api/catalog')).json()) as typeof catData;
  assert.equal(afterReset.catalog.packages.find((p) => p.id === 'aliyundrivesync')?.status, 'not_installed');
  const autoAfterReset = (await (await router.handleFetch('./api/updates')).json()) as typeof updatesSnapshot;
  assert.equal(autoAfterReset.auto?.config.autoUpdateHub, false);
  assert.equal(autoAfterReset.auto?.config.autoUpdatePlugins, false);

  // Custom Web app cards CRUD, discovery, probe, pin, and reset
  const waList = (await (await router.handleFetch('./api/web-apps')).json()) as {
    ok: boolean;
    apps: Array<{ key: string; pinned: boolean }>;
  };
  assert.equal(waList.ok, true);
  assert.equal(waList.apps.length, 2);

  const waCand = (await (await router.handleFetch('./api/web-apps/docker-candidates')).json()) as {
    ok: boolean;
    available: boolean;
    candidates: Array<{ containerId: string; presetId?: string; presetNote?: string }>;
    presets: unknown[];
  };
  assert.equal(waCand.ok, true);
  assert.equal(waCand.available, true);
  assert.ok(waCand.candidates.length >= 2);
  assert.ok(waCand.presets.length >= 2);
  const hbCandidate = waCand.candidates.find((c) => c.containerId === 'demo-homebridge-1');
  assert.ok(hbCandidate?.presetNote?.includes('Homebridge'));
  assert.equal(hbCandidate?.presetNote?.includes('Emby'), false);

  const waProbe = (await (
    await router.handleFetch('./api/web-apps/probe', {
      method: 'POST',
      bodyText: JSON.stringify({ scheme: 'http', port: 8581, entryPath: '/' }),
    })
  ).json()) as { ok: boolean; probe: { recommendedMode: string; favicon: { mimeType: string; dataBase64: string } | null } };
  assert.equal(waProbe.ok, true);
  assert.equal(waProbe.probe.recommendedMode, 'proxy_rewrite_base');
  assert.equal(waProbe.probe.favicon?.mimeType, 'image/png');

  const waCreated = (await (
    await router.handleFetch('./api/web-apps/create', {
      method: 'POST',
      bodyText: JSON.stringify({
        name: 'Homebridge',
        target: { scheme: 'http', port: 8581, entryPath: '/', tlsInsecure: false },
        openMode: 'proxy_rewrite_base',
        pinned: true,
        iconPngBase64: waProbe.probe.favicon?.dataBase64,
      }),
    })
  ).json()) as { ok: boolean; app: { key: string; pinned: boolean }; apps: unknown[] };
  assert.equal(waCreated.ok, true);
  assert.equal(waCreated.app.key, 'xmhubweb12003');
  assert.equal(waCreated.apps.length, 3);
  assert.match(router.hubStore.getWebAppIconDataUrl('xmhubweb12003') ?? '', /^data:image\/png;base64,/);

  const waPinned = (await (
    await router.handleFetch('./api/web-apps/pin', {
      method: 'POST',
      bodyText: JSON.stringify({ key: 'xmhubweb12003', pinned: false }),
    })
  ).json()) as { ok: boolean; app: { pinned: boolean } };
  assert.equal(waPinned.app.pinned, false);

  const waUpdated = (await (
    await router.handleFetch('./api/web-apps/update', {
      method: 'POST',
      bodyText: JSON.stringify({ key: 'xmhubweb12003', name: 'Homebridge UI' }),
    })
  ).json()) as { ok: boolean; app: { name: string } };
  assert.equal(waUpdated.app.name, 'Homebridge UI');

  const waDeleted = (await (
    await router.handleFetch('./api/web-apps/delete', {
      method: 'POST',
      bodyText: JSON.stringify({ key: 'xmhubweb12003' }),
    })
  ).json()) as { ok: boolean; apps: unknown[] };
  assert.equal(waDeleted.apps.length, 2);

  router.reset();
  const waAfterReset = (await (await router.handleFetch('./api/web-apps')).json()) as typeof waList;
  assert.equal(waAfterReset.apps.length, 2);
});

