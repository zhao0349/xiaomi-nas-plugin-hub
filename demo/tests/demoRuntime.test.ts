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
import { summarizeDiagnosticsReport, type DiagnosticsReport } from '../../frontend/src/lib/diagnosticsClient.ts';
import {
  derivePluginCardModel,
  type CatalogPackage,
  type PluginInfoDetail,
} from '../../frontend/src/lib/pluginCardState.ts';

const DEMO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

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

test('All 10 plugin mocks answer interactive read/write APIs and honor abort/guards', async () => {
  const router = new DemoBackendRouter();

  // 1. DeviceManager: live telemetry, details, policy toggle & ups/watch abort safety
  const dmLive = (await (await router.handleFetch('/demo/devicemanager/api/live')).json()) as { ok: boolean; ups: { policyEnabled: boolean } };
  assert.equal(dmLive.ok, true);
  assert.equal(dmLive.ups.policyEnabled, true);
  const dmDetails = (await (await router.handleFetch('/demo/devicemanager/api/details')).json()) as {
    drives: { items: Array<{ standby: boolean }> };
    history: { points: unknown[] };
  };
  assert.ok(dmDetails.drives.items.some((d) => d.standby === true));
  assert.ok(dmDetails.history.points.length >= 24);
  const dmAbort = new AbortController();
  const watchPromise = router.handleFetch('/demo/devicemanager/api/ups/watch?mode=ADAPTER', {
    signal: dmAbort.signal,
  });
  setTimeout(() => dmAbort.abort(), 25);
  await assert.rejects(() => watchPromise, /abort/i);

  // 2. Songloft: SVG cover, ok:true envelope on APIs, playlists, playback control
  const coverRes = await router.handleFetch('/demo/songloft/api/cover?songId=101');
  assert.equal(coverRes.status, 200);
  assert.match(coverRes.headers.get('content-type') || '', /image\/svg\+xml/);
  assert.ok((await coverRes.text()).includes('<svg'));
  for (const slUrl of [
    '/demo/songloft/api/local/state',
    '/demo/songloft/api/library/scan/progress',
    '/demo/songloft/api/player',
    '/demo/songloft/api/library/playlists',
    '/demo/songloft/api/library/songs?playlistId=1',
    '/demo/songloft/api/accounts',
    '/demo/songloft/api/devices',
    '/demo/songloft/api/local/devices',
  ]) {
    const slPayload = (await (await router.handleFetch(slUrl)).json()) as {
      ok?: boolean;
      total?: number;
      failed_files?: number;
      scan?: { failed_files?: number };
    };
    assert.equal(slPayload.ok, true, `${slUrl} missing ok:true`);
    if (slUrl === '/demo/songloft/api/local/state') {
      assert.equal(slPayload.scan?.failed_files, 0);
    }
    if (slUrl === '/demo/songloft/api/library/scan/progress') {
      assert.equal(slPayload.failed_files, 0);
    }
    if (slUrl.includes('/library/songs')) {
      assert.ok((slPayload.total ?? 0) >= 6);
    }
  }
  const slNext = await router.handleFetch('/demo/songloft/api/player/next', { method: 'POST', bodyText: '{}' });
  assert.equal(slNext.status, 200);
  assert.equal(((await slNext.json()) as { ok?: boolean }).ok, true);
  const login = async (action: string, accountId?: string) => {
    const result = await router.handleFetch('/demo/songloft/api/auth/' + action, {
      method: 'POST', bodyText: JSON.stringify({ accountId }),
    });
    return await result.json() as { accountId: string; loginUrl?: string; qrUrl?: string; state: string; ok: boolean };
  };
  const first = await login('qrcode');
  const second = await login('qrcode');
  assert.notEqual(first.accountId, second.accountId);
  assert.match(first.qrUrl || '', /^data:image\/png;base64,/);
  assert.ok(classifyDemoAnchorInterception(first.loginUrl || '').intercepted);
  assert.equal((await login('poll', first.accountId)).state, 'waiting');
  assert.equal((await login('cancel', first.accountId)).ok, true);
  assert.equal((await login('poll', first.accountId)).state, 'error');
  for (const expected of ['waiting', 'waiting', 'success']) {
    assert.equal((await login('poll', second.accountId)).state, expected);
  }
  const accountResult = await router.handleFetch('/demo/songloft/api/accounts');
  const bound = (await accountResult.json() as { accounts: { id: string }[] }).accounts.map(a => a.id);
  assert.ok(!bound.includes(first.accountId) && bound.includes(second.accountId));

  // Songloft password + 2FA push/verify + cancel + import mocks
  const pwStart = await (await router.handleFetch('/demo/songloft/api/auth/password/start', {
    method: 'POST', bodyText: JSON.stringify({ account: 'demo-user', password: 'fixture-password' }),
  })).json() as { ok: boolean; status: string; flowId: string; availableChannels?: { channel: string }[] };
  assert.equal(pwStart.ok, true);
  assert.equal(pwStart.status, 'twofa_required');
  assert.ok(pwStart.availableChannels?.some((c) => c.channel === 'device_push'));
  const pwSelect = await (await router.handleFetch('/demo/songloft/api/auth/password/twofa-select', {
    method: 'POST', bodyText: JSON.stringify({ flowId: pwStart.flowId, channel: 'device_push' }),
  })).json() as { ok: boolean; challengeSent: boolean };
  assert.equal(pwSelect.ok, true);
  assert.equal(pwSelect.challengeSent, true);
  const pwStatus1 = await (await router.handleFetch(`/demo/songloft/api/auth/password/twofa-status?flowId=${pwStart.flowId}`)).json() as { status: string };
  assert.equal(pwStatus1.status, 'waiting');
  const pwStatus2 = await (await router.handleFetch(`/demo/songloft/api/auth/password/twofa-status?flowId=${pwStart.flowId}`)).json() as { status: string; account?: { id: string } };
  assert.equal(pwStatus2.status, 'completed');
  assert.ok(pwStatus2.account?.id);

  const pwCancelStart = await (await router.handleFetch('/demo/songloft/api/auth/password/start', {
    method: 'POST', bodyText: JSON.stringify({ account: 'captcha-user', password: 'fixture-password' }),
  })).json() as { status: string; flowId: string };
  assert.equal(pwCancelStart.status, 'captcha_required');
  const pwCancel = await (await router.handleFetch('/demo/songloft/api/auth/password/cancel', {
    method: 'POST', bodyText: JSON.stringify({ flowId: pwCancelStart.flowId }),
  })).json() as { ok: boolean; cancelled: boolean };
  assert.equal(pwCancel.cancelled, true);

  const badImport = await router.handleFetch('/demo/songloft/api/auth/import', {
    method: 'POST', bodyText: JSON.stringify({ userId: '10099' }),
  });
  assert.equal(badImport.status, 400);
  const okImport = await (await router.handleFetch('/demo/songloft/api/auth/import', {
    method: 'POST', bodyText: JSON.stringify({ curlText: "curl 'https://i.mi.com' -H 'Cookie: userId=10099; passToken=demo-pt'" }),
  })).json() as { ok: boolean; account: { id: string } };
  assert.equal(okImport.ok, true);
  assert.equal(okImport.account.id, '10099');
  const boundAfterImport = ((await (await router.handleFetch('/demo/songloft/api/accounts')).json()) as { accounts: { id: string }[] }).accounts.map((a) => a.id);
  assert.ok(boundAfterImport.includes('10099'));

  // Songloft logout removes account & its speakers, and returns 404 on repeat logout
  const devicesBeforeLogout = ((await (await router.handleFetch('/demo/songloft/api/devices')).json()) as { devices: { accountId: string }[] }).devices;
  assert.ok(devicesBeforeLogout.some((d) => d.accountId === '10099'));
  const logoutRes = await router.handleFetch('/demo/songloft/api/auth/logout', {
    method: 'POST',
    bodyText: JSON.stringify({ accountId: '10099' }),
  });
  assert.equal(logoutRes.status, 200);
  const logoutJson = await logoutRes.json() as { ok: boolean; accountId: string; loggedOut: boolean };
  assert.deepEqual(logoutJson, { ok: true, accountId: '10099', loggedOut: true });
  const boundAfterLogout = ((await (await router.handleFetch('/demo/songloft/api/accounts')).json()) as { accounts: { id: string }[] }).accounts.map((a) => a.id);
  assert.ok(!boundAfterLogout.includes('10099'));
  const devicesAfterLogout = ((await (await router.handleFetch('/demo/songloft/api/devices')).json()) as { devices: { accountId: string }[] }).devices;
  assert.ok(!devicesAfterLogout.some((d) => d.accountId === '10099'));
  const repeatLogout = await router.handleFetch('/demo/songloft/api/auth/logout', {
    method: 'POST',
    bodyText: JSON.stringify({ accountId: '10099' }),
  });
  assert.equal(repeatLogout.status, 404);
  const repeatLogoutJson = await repeatLogout.json() as { ok: boolean; errorCode?: string };
  assert.equal(repeatLogoutJson.errorCode, 'ACCOUNT_NOT_FOUND');

  // 3. Docker: protected container guard & volume creation
  const dkOverview = (await (await router.handleFetch('/demo/dockerctl/api/overview')).json()) as { ok: boolean; containers: Array<{ name: string }> };
  assert.equal(dkOverview.ok, true);
  assert.ok(dkOverview.containers.some((c) => c.name === 'miot_central'));
  const dkStopMiot = await router.handleFetch('/demo/dockerctl/api/containers/action', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'c-miot-central', action: 'stop' }),
  });
  assert.equal(dkStopMiot.status, 403);
  const dkRemoveMiot = await router.handleFetch('/demo/dockerctl/api/containers/action', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'c-miot-central', action: 'remove', confirmProtectedRestart: true }),
  });
  assert.equal(dkRemoveMiot.status, 403);
  assert.equal(((await dkRemoveMiot.json()) as { errorCode?: string }).errorCode, 'PROTECTED_CONTAINER');
  const dkRestartMiotUnconfirmed = await router.handleFetch('/demo/dockerctl/api/containers/action', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'c-miot-central', action: 'restart' }),
  });
  assert.equal(dkRestartMiotUnconfirmed.status, 409);
  assert.equal(
    ((await dkRestartMiotUnconfirmed.json()) as { errorCode?: string }).errorCode,
    'PROTECTED_CONTAINER_CONFIRM_REQUIRED',
  );
  const dkRestartMiotBadFlag = await router.handleFetch('/demo/dockerctl/api/containers/action', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'c-miot-central', action: 'restart', confirmProtectedRestart: 'yes' }),
  });
  assert.equal(dkRestartMiotBadFlag.status, 400);
  assert.equal(((await dkRestartMiotBadFlag.json()) as { errorCode?: string }).errorCode, 'INVALID_FIELD_TYPE');
  const dkRestartMiotOk = await router.handleFetch('/demo/dockerctl/api/containers/action', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'c-miot-central', action: 'restart', confirmProtectedRestart: true }),
  });
  assert.equal(dkRestartMiotOk.status, 200);
  assert.equal(((await dkRestartMiotOk.json()) as { ok?: boolean }).ok, true);
  const dkRemoveRunning = await router.handleFetch('/demo/dockerctl/api/containers/action', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'c-jellyfin', action: 'remove' }),
  });
  assert.equal(dkRemoveRunning.status, 409);
  assert.equal(((await dkRemoveRunning.json()) as { errorCode?: string }).errorCode, 'CONTAINER_IN_USE');
  const dkRemoveStopped = await router.handleFetch('/demo/dockerctl/api/containers/action', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'c-watchtower', action: 'remove' }),
  });
  assert.equal(dkRemoveStopped.status, 200);
  const dkRemoveStoppedBody = (await dkRemoveStopped.json()) as {
    ok: boolean;
    action: string;
    containers: Array<{ id: string }>;
  };
  assert.equal(dkRemoveStoppedBody.ok, true);
  assert.equal(dkRemoveStoppedBody.action, 'remove');
  assert.equal(dkRemoveStoppedBody.containers.some((c) => c.id === 'c-watchtower'), false);
  const dkVol = await router.handleFetch('/demo/dockerctl/api/volumes/create', {
    method: 'POST',
    bodyText: JSON.stringify({ name: 'test_vol' }),
  });
  assert.equal(dkVol.status, 200);

  // 3a. Docker: fine-grained GET routes, log tail bounds, and remove image payload
  const dkImagesAsc = (await (
    await router.handleFetch('/demo/dockerctl/api/images?sort=pulled_asc')
  ).json()) as { ok: boolean; images: Array<{ id: string; pulledAtMs: number }> };
  assert.equal(dkImagesAsc.ok, true);
  assert.ok(dkImagesAsc.images.length >= 2);
  assert.ok(dkImagesAsc.images[0].pulledAtMs <= dkImagesAsc.images[1].pulledAtMs);
  const dkImagesBad = await router.handleFetch('/demo/dockerctl/api/images?sort=bad');
  assert.equal(dkImagesBad.status, 400);
  assert.equal(((await dkImagesBad.json()) as { errorCode?: string }).errorCode, 'INVALID_SORT_ORDER');

  const dkVolumesRes = (await (await router.handleFetch('/demo/dockerctl/api/volumes')).json()) as {
    ok: boolean;
    volumes: Array<{ name: string }>;
  };
  assert.equal(dkVolumesRes.ok, true);
  assert.ok(dkVolumesRes.volumes.some((v) => v.name === 'test_vol'));

  const dkNetworksRes = (await (await router.handleFetch('/demo/dockerctl/api/networks')).json()) as {
    ok: boolean;
    networks: Array<{ name: string }>;
  };
  assert.equal(dkNetworksRes.ok, true);
  assert.ok(dkNetworksRes.networks.some((n) => n.name === 'bridge'));

  const dkEngineRes = (await (
    await router.handleFetch('/demo/dockerctl/api/compose/engine')
  ).json()) as { ok: boolean; composeEngine: { available: boolean } };
  assert.equal(dkEngineRes.ok, true);
  assert.equal(dkEngineRes.composeEngine.available, true);

  const dkStackMasked = (await (
    await router.handleFetch('/demo/dockerctl/api/compose/stack?name=media-stack')
  ).json()) as {
    ok: boolean;
    stack: { name: string };
    yaml: string;
    env: Array<{ key: string; value: string; secret: boolean; masked: boolean }>;
  };
  assert.equal(dkStackMasked.ok, true);
  assert.equal(dkStackMasked.stack.name, 'media-stack');
  assert.ok(dkStackMasked.yaml.includes('${DB_PASSWORD}'));
  const maskedPwd = dkStackMasked.env.find((e) => e.key === 'DB_PASSWORD');
  assert.ok(maskedPwd?.secret && maskedPwd.masked && maskedPwd.value === '');

  const dkStackRevealed = (await (
    await router.handleFetch('/demo/dockerctl/api/compose/stack?name=media-stack&reveal=1')
  ).json()) as {
    ok: boolean;
    env: Array<{ key: string; value: string; secret: boolean; masked: boolean }>;
  };
  assert.equal(dkStackRevealed.ok, true);
  const revealedPwd = dkStackRevealed.env.find((e) => e.key === 'DB_PASSWORD');
  assert.ok(revealedPwd && !revealedPwd.masked && revealedPwd.value.length > 0);

  const dkStopStack = (await (
    await router.handleFetch('/demo/dockerctl/api/compose/action', {
      method: 'POST',
      bodyText: JSON.stringify({ stackName: 'media-stack', action: 'stop' }),
    })
  ).json()) as { ok: boolean; composeStacks: Array<{ name: string; status?: string; runningCount?: number }> };
  assert.equal(dkStopStack.ok, true);
  assert.equal(dkStopStack.composeStacks.find((s) => s.name === 'media-stack')?.status, 'stopped');

  const dkPullStack = (await (
    await router.handleFetch('/demo/dockerctl/api/compose/pull', {
      method: 'POST',
      bodyText: JSON.stringify({ stackName: 'media-stack' }),
    })
  ).json()) as { ok: boolean; composeStacks: Array<{ name: string; status?: string }> };
  assert.equal(dkPullStack.ok, true);
  assert.equal(dkPullStack.composeStacks.find((s) => s.name === 'media-stack')?.status, 'running');

  const dkDownKeepConfig = (await (
    await router.handleFetch('/demo/dockerctl/api/compose/down', {
      method: 'POST',
      bodyText: JSON.stringify({ stackName: 'media-stack', removeConfig: false }),
    })
  ).json()) as {
    ok: boolean;
    removedConfig: boolean;
    composeStacks: Array<{ name: string; status?: string; totalCount?: number }>;
  };
  assert.equal(dkDownKeepConfig.ok, true);
  assert.equal(dkDownKeepConfig.removedConfig, false);
  const emptyMediaStack = dkDownKeepConfig.composeStacks.find((s) => s.name === 'media-stack');
  assert.equal(emptyMediaStack?.status, 'empty');
  assert.equal(emptyMediaStack?.totalCount, 0);

  // start action only operates on existing containers and must not recreate removed containers
  const dkStartEmptyStack = (await (
    await router.handleFetch('/demo/dockerctl/api/compose/action', {
      method: 'POST',
      bodyText: JSON.stringify({ stackName: 'media-stack', action: 'start' }),
    })
  ).json()) as {
    ok: boolean;
    composeStacks: Array<{ name: string; status?: string; totalCount?: number }>;
  };
  assert.equal(dkStartEmptyStack.ok, true);
  assert.equal(
    dkStartEmptyStack.composeStacks.find((s) => s.name === 'media-stack')?.status,
    'empty',
  );

  // redeploy via POST /api/compose/up recreates containers and preserves masked secrets
  const dkRedeployStack = (await (
    await router.handleFetch('/demo/dockerctl/api/compose/up', {
      method: 'POST',
      bodyText: JSON.stringify({
        stackName: 'media-stack',
        env: [
          { key: 'IMMICH_PORT', value: '2283' },
          { key: 'TZ', value: 'Asia/Shanghai' },
          { key: 'DB_PASSWORD', value: '', keepExisting: true },
        ],
      }),
    })
  ).json()) as {
    ok: boolean;
    composeStacks: Array<{ name: string; status?: string; totalCount?: number }>;
  };
  assert.equal(dkRedeployStack.ok, true);
  const redeployedMedia = dkRedeployStack.composeStacks.find((s) => s.name === 'media-stack');
  assert.equal(redeployedMedia?.status, 'running');
  assert.ok((redeployedMedia?.totalCount ?? 0) >= 1);

  const dkDownStack = (await (
    await router.handleFetch('/demo/dockerctl/api/compose/down', {
      method: 'POST',
      bodyText: JSON.stringify({ stackName: 'home-automation', removeConfig: true }),
    })
  ).json()) as { ok: boolean; removedConfig: boolean; composeStacks: Array<{ name: string }> };
  assert.equal(dkDownStack.ok, true);
  assert.equal(dkDownStack.removedConfig, true);
  assert.ok(!dkDownStack.composeStacks.some((s) => s.name === 'home-automation'));

  const dkLogs100 = (await (
    await router.handleFetch('/demo/dockerctl/api/containers/logs?id=c-jellyfin&tail=100')
  ).json()) as { ok: boolean; containerId: string; logs: string; truncated: boolean; fetchedAt: string };
  assert.equal(dkLogs100.ok, true);
  assert.equal(dkLogs100.containerId, 'c-jellyfin');
  assert.equal(dkLogs100.logs.split('\n').length, 100);
  assert.equal(dkLogs100.truncated, false);
  assert.match(dkLogs100.fetchedAt, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/);
  assert.ok(dkLogs100.logs.includes('jellyfin-hw'));
  assert.ok(dkLogs100.logs.includes('Healthcheck passing'));

  const dkLogsTsSince = (await (
    await router.handleFetch(
      `/demo/dockerctl/api/containers/logs?id=c-jellyfin&tail=100&timestamps=1&since=${encodeURIComponent(dkLogs100.fetchedAt)}`,
    )
  ).json()) as { ok: boolean; logs: string; truncated: boolean; fetchedAt: string };
  assert.equal(dkLogsTsSince.ok, true);
  assert.ok(dkLogsTsSince.logs.includes('Incremental follow tick'));
  assert.match(dkLogsTsSince.logs, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z /);

  const dkLogs500 = (await (
    await router.handleFetch('/demo/dockerctl/api/containers/logs?id=c-jellyfin&tail=500')
  ).json()) as { ok: boolean; logs: string };
  assert.equal(dkLogs500.ok, true);
  assert.equal(dkLogs500.logs.split('\n').length, 500);

  const dkLogsBad = await router.handleFetch('/demo/dockerctl/api/containers/logs?id=c-jellyfin&tail=abc');
  assert.equal(dkLogsBad.status, 400);
  assert.equal(((await dkLogsBad.json()) as { errorCode?: string }).errorCode, 'INVALID_TAIL');

  const dkLogsBadTs = await router.handleFetch('/demo/dockerctl/api/containers/logs?id=c-jellyfin&timestamps=maybe');
  assert.equal(dkLogsBadTs.status, 400);
  assert.equal(((await dkLogsBadTs.json()) as { errorCode?: string }).errorCode, 'INVALID_TIMESTAMPS');

  const dkLogsBadSince = await router.handleFetch('/demo/dockerctl/api/containers/logs?id=c-jellyfin&since=--follow');
  assert.equal(dkLogsBadSince.status, 400);
  assert.equal(((await dkLogsBadSince.json()) as { errorCode?: string }).errorCode, 'INVALID_SINCE');

  const dkRemoveImg = (await (
    await router.handleFetch('/demo/dockerctl/api/images/remove', {
      method: 'POST',
      bodyText: JSON.stringify({ image: 'containrrr/watchtower:latest' }),
    })
  ).json()) as { ok: boolean; removedImage: string; images: Array<{ repository: string }> };
  assert.equal(dkRemoveImg.ok, true);
  assert.equal(dkRemoveImg.removedImage, 'containrrr/watchtower:latest');
  assert.ok(Array.isArray(dkRemoveImg.images));
  assert.ok(!dkRemoveImg.images.some((img) => img.repository === 'containrrr/watchtower'));

  // 3b. Docker: lightweight GET /api/host-privilege lifecycle, dynamic remaining seconds & expiry
  const hpInitRes = (await (await router.handleFetch('/demo/dockerctl/api/host-privilege')).json()) as {
    ok: boolean;
    hostPrivilege: { state: string; pendingCode: string; pendingRemainingSec: number };
  };
  assert.equal(hpInitRes.ok, true);
  assert.equal(hpInitRes.hostPrivilege.state, 'DISABLED');
  assert.equal(hpInitRes.hostPrivilege.pendingRemainingSec, 0);

  const realNow = Date.now;
  let fakeNow = realNow();
  Date.now = () => fakeNow;
  try {
    const hpReq = (await (
      await router.handleFetch('/demo/dockerctl/api/host-privilege/request', {
        method: 'POST',
        bodyText: '{}',
      })
    ).json()) as {
      ok: boolean;
      hostPrivilege: { state: string; pendingCode: string; pendingRemainingSec: number };
    };
    assert.equal(hpReq.ok, true);
    assert.equal(hpReq.hostPrivilege.state, 'PENDING');
    assert.ok(hpReq.hostPrivilege.pendingCode.length > 0);
    assert.equal(hpReq.hostPrivilege.pendingRemainingSec, 600);

    fakeNow += 125_000;
    const hpMid = (await (await router.handleFetch('/demo/dockerctl/api/host-privilege')).json()) as {
      ok: boolean;
      hostPrivilege: { state: string; pendingRemainingSec: number };
    };
    assert.equal(hpMid.hostPrivilege.state, 'PENDING');
    assert.equal(hpMid.hostPrivilege.pendingRemainingSec, 475);

    fakeNow += 480_000;
    const hpExpired = (await (await router.handleFetch('/demo/dockerctl/api/host-privilege')).json()) as {
      ok: boolean;
      hostPrivilege: { state: string; pendingCode: string; pendingRemainingSec: number };
    };
    assert.equal(hpExpired.hostPrivilege.state, 'DISABLED');
    assert.equal(hpExpired.hostPrivilege.pendingCode, '');
    assert.equal(hpExpired.hostPrivilege.pendingRemainingSec, 0);
  } finally {
    Date.now = realNow;
  }

  // 4. NVR: ok:true envelope, Unix-seconds media session, bounds, days, list, prepare-playback
  const nvrState = (await (await router.handleFetch('/demo/nvr/api/state')).json()) as {
    ok: boolean;
    cameras: Array<{ id: string }>;
    deviceTimeZone: string;
    legacyShm?: { count: number; files?: unknown[] };
  };
  assert.equal(nvrState.ok, true);
  assert.equal(nvrState.legacyShm?.count, 0);
  const clearShm = (await (
    await router.handleFetch('/demo/nvr/api/storage/legacy-shm/clear', { method: 'POST', bodyText: '{}' })
  ).json()) as { ok: boolean; cleared: number; legacyShm: { count: number } };
  assert.equal(clearShm.ok, true);
  assert.equal(clearShm.cleared, 0);
  assert.equal(clearShm.legacyShm.count, 0);
  const nvrCat = (await (await router.handleFetch('./api/catalog')).json()) as {
    catalog: { packages: Array<{ id: string; version: string }> };
  };
  const nvrPkg = nvrCat.catalog.packages.find((pkg) => pkg.id === 'nvr');
  assert.equal(nvrPkg?.version, '0.1.6');
  assert.ok(nvrState.cameras.length >= 2);
  const nowSec = Math.floor(Date.now() / 1000);
  const mediaSess = (await (
    await router.handleFetch('/demo/nvr/api/media/session', { method: 'POST', bodyText: '{}' })
  ).json()) as { ok: boolean; expiresAt: number };
  assert.equal(mediaSess.ok, true);
  assert.ok(mediaSess.expiresAt > nowSec && mediaSess.expiresAt < nowSec + 7200, 'media session expiresAt must be unix seconds');
  const bounds = (await (
    await router.handleFetch(`/demo/nvr/api/recordings/bounds?cameraId=${nvrState.cameras[0].id}`)
  ).json()) as { ok: boolean; firstStart: string | null };
  assert.equal(bounds.ok, true);
  assert.ok(bounds.firstStart);
  const days = (await (
    await router.handleFetch(`/demo/nvr/api/recordings/days?cameraId=${nvrState.cameras[0].id}`)
  ).json()) as { ok: boolean; days: string[] };
  assert.equal(days.ok, true);
  assert.ok(days.days.length >= 1);
  const recList = (await (
    await router.handleFetch(`/demo/nvr/api/recordings/list?cameraId=${nvrState.cameras[0].id}`)
  ).json()) as { ok: boolean; segments: unknown[] };
  assert.equal(recList.ok, true);
  assert.ok(recList.segments.length >= 1);
  const prep = (await (
    await router.handleFetch('/demo/nvr/api/recordings/prepare-playback', {
      method: 'POST',
      bodyText: JSON.stringify({ cameraId: nvrState.cameras[0].id, from: bounds.firstStart }),
    })
  ).json()) as { ok: boolean; state: string; mediaUrl: string };
  assert.equal(prep.ok, true);
  assert.equal(prep.state, 'ready');
  assert.ok(prep.mediaUrl.length > 0);

  // 5-10: pcbackup, webdav, qbittorrent, motrix, 115sync, aliyundrivesync
  for (const pid of ['pcbackup', 'webdav', 'qbittorrent', 'motrix', '115sync', 'aliyundrivesync']) {
    const st = await router.handleFetch(`/demo/${pid}/api/status`);
    assert.equal(st.status, 200, `${pid} status failed`);
    const body = (await st.json()) as {
      ok: boolean;
      companionRelease?: { version: string; downloadUrl: string };
    };
    assert.equal(body.ok, true, `${pid} payload ok!==true`);
    if (pid === 'pcbackup') {
      assert.equal(body.companionRelease?.version, '0.2.0');
      assert.equal(
        body.companionRelease?.downloadUrl,
        'https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/download/v1.1.0/xiaomi-pcbackup-companion-0.2.0-win-x64.zip',
      );
    }
  }

  // Pairing bundle & webdav remote
  const pairRes = (await (
    await router.handleFetch('/demo/pcbackup/api/companion/pairings', {
      method: 'POST',
      bodyText: JSON.stringify({ nasUrl: 'https://192.168.31.10:18443', label: 'DemoPC' }),
    })
  ).json()) as { pairingBundle: string };
  assert.ok(pairRes.pairingBundle.includes('demo-one-time-pair-token'));

  // 11: micloudbackup state, albums excluding 1000, two-stage private folder check, failed retry
  const mcbState = (await (await router.handleFetch('/demo/micloudbackup/api/state')).json()) as {
    ok: boolean;
    accounts: Array<{ accountId: string; e2eeUnlocked: boolean }>;
    tasks: Array<{ id: string; failedCount: number }>;
  };
  assert.equal(mcbState.ok, true);
  assert.equal(mcbState.accounts.length, 2);
  const mcbAlbums = (await (await router.handleFetch('/demo/micloudbackup/api/accounts/albums?accountId=mi_demo_main')).json()) as {
    ok: boolean;
    albums: Array<{ albumId: string }>;
    privateAlbum: { present: boolean; albumId: string };
  };
  assert.equal(mcbAlbums.ok, true);
  assert.equal(mcbAlbums.albums.some((a) => a.albumId === '1000'), false);
  assert.equal(mcbAlbums.privateAlbum.present, true);
  const mcbBadDot = await router.handleFetch('/demo/micloudbackup/api/tasks/save', {
    method: 'POST',
    bodyText: JSON.stringify({
      name: 'bad',
      accountId: 'mi_demo_main',
      targetDir: '/nas/pool0/u10001/data/小米云相册',
      includePrivateAlbum: true,
      privateAlbumConfirmed: true,
      privateParentPath: '/nas/pool0/u10001/data/小米云相册',
      privateFolderName: '../escape',
      privateHideDot: true,
    }),
  });
  assert.equal(mcbBadDot.status, 400);
  const mcbRetry = (await (
    await router.handleFetch('/demo/micloudbackup/api/tasks/retry-failed', {
      method: 'POST',
      bodyText: JSON.stringify({ taskId: 'task_demo_1', retryFailedOnly: true }),
    })
  ).json()) as { ok: boolean; queued: boolean; mode?: string };
  assert.equal(mcbRetry.ok, true);
  assert.equal(mcbRetry.queued, true);
  assert.equal(mcbRetry.mode, 'retry_failed');
  // New dirPreset, mediaFilter cursor reset, xmpSidecar, verify & repair flows
  const mcbSaveFiltered = (await (
    await router.handleFetch('/demo/micloudbackup/api/tasks/save', {
      method: 'POST',
      bodyText: JSON.stringify({
        name: '仅图片归档',
        accountId: 'mi_demo_main',
        targetDir: '/nas/pool0/u10001/data/仅图片归档',
        selectedAlbumIds: ['1'],
        dirPreset: 'ym_album',
        mediaFilter: 'image',
        xmpSidecar: true,
        schedule: 'manual',
      }),
    })
  ).json()) as { ok: boolean; task: { id: string; dirPreset: string; mediaFilter: string; xmpSidecar: boolean }; cursorReset: boolean };
  assert.equal(mcbSaveFiltered.ok, true);
  assert.equal(mcbSaveFiltered.task.dirPreset, 'ym_album');
  assert.equal(mcbSaveFiltered.task.mediaFilter, 'image');
  assert.equal(mcbSaveFiltered.task.xmpSidecar, true);
  assert.equal(mcbSaveFiltered.cursorReset, false);
  const mcbExpandFilter = (await (
    await router.handleFetch('/demo/micloudbackup/api/tasks/save', {
      method: 'POST',
      bodyText: JSON.stringify({
        id: mcbSaveFiltered.task.id,
        name: '仅图片归档',
        accountId: 'mi_demo_main',
        targetDir: '/nas/pool0/u10001/data/仅图片归档',
        selectedAlbumIds: ['1'],
        dirPreset: 'ym_album',
        mediaFilter: 'all',
        xmpSidecar: true,
        schedule: 'manual',
      }),
    })
  ).json()) as { ok: boolean; cursorReset: boolean };
  assert.equal(mcbExpandFilter.ok, true);
  assert.equal(mcbExpandFilter.cursorReset, true);
  const mcbVerify = (await (
    await router.handleFetch('/demo/micloudbackup/api/tasks/verify', {
      method: 'POST',
      bodyText: JSON.stringify({ taskId: 'task_demo_1', mode: 'deep' }),
    })
  ).json()) as { ok: boolean; queued: boolean };
  assert.equal(mcbVerify.ok, true);
  const mcbReport = (await (
    await router.handleFetch('/demo/micloudbackup/api/tasks/verify-report?taskId=task_demo_1')
  ).json()) as { ok: boolean; report: { missingCount: number; suspectedCorruptedCount: number; items: Array<{ itemId: string; defaultAction: string }> } };
  assert.equal(mcbReport.ok, true);
  assert.equal(mcbReport.report.missingCount, 1);
  assert.equal(mcbReport.report.suspectedCorruptedCount, 1);
  const mcbRepair = (await (
    await router.handleFetch('/demo/micloudbackup/api/tasks/repair', {
      method: 'POST',
      bodyText: JSON.stringify({
        taskId: 'task_demo_1',
        actions: [{ itemId: 'demo_miss_1', action: 'redownload' }],
      }),
    })
  ).json()) as { ok: boolean; queued: boolean };
  assert.equal(mcbRepair.ok, true);
  const mcbReportAfter = (await (
    await router.handleFetch('/demo/micloudbackup/api/tasks/verify-report?taskId=task_demo_1')
  ).json()) as { ok: boolean; report: { missingCount: number; totalChecked: number; prunedDeletedCount: number } };
  assert.equal(mcbReportAfter.report.missingCount, 0);
  const prevTotalChecked = mcbReportAfter.report.totalChecked;
  const mcbForget = (await (
    await router.handleFetch('/demo/micloudbackup/api/tasks/repair', {
      method: 'POST',
      bodyText: JSON.stringify({
        taskId: 'task_demo_1',
        actions: [{ itemId: 'demo_edited_1', action: 'forget' }],
      }),
    })
  ).json()) as { ok: boolean; queued: boolean };
  assert.equal(mcbForget.ok, true);
  const mcbReportAfterForget = (await (
    await router.handleFetch('/demo/micloudbackup/api/tasks/verify-report?taskId=task_demo_1')
  ).json()) as { ok: boolean; report: { totalChecked: number; prunedDeletedCount: number } };
  assert.equal(mcbReportAfterForget.report.totalChecked, prevTotalChecked - 1);
  assert.equal(mcbReportAfterForget.report.prunedDeletedCount, 1);
  // Realtime push toggle dynamically reflects account realtimeStatus
  const mcbSaveRt = (await (
    await router.handleFetch('/demo/micloudbackup/api/tasks/save', {
      method: 'POST',
      bodyText: JSON.stringify({
        id: mcbSaveFiltered.task.id,
        name: '仅图片归档',
        accountId: 'mi_demo_main',
        targetDir: '/nas/pool0/u10001/data/仅图片归档',
        selectedAlbumIds: ['1'],
        dirPreset: 'ym_album',
        mediaFilter: 'all',
        xmpSidecar: true,
        realtimeEnabled: true,
        schedule: 'manual',
        enabled: true,
      }),
    })
  ).json()) as { ok: boolean; task: { realtimeEnabled: boolean } };
  assert.equal(mcbSaveRt.ok, true);
  assert.equal(mcbSaveRt.task.realtimeEnabled, true);
  const mcbStateRtOn = (await (await router.handleFetch('/demo/micloudbackup/api/state')).json()) as {
    accounts: Array<{ accountId: string; realtimeStatus: string; realtimeLastEventAt: number | null }>;
  };
  const mcbAcctOn = mcbStateRtOn.accounts.find((a) => a.accountId === 'mi_demo_main');
  assert.equal(mcbAcctOn?.realtimeStatus, 'connected');
  assert.equal(typeof mcbAcctOn?.realtimeLastEventAt, 'number');

  const mcbRefreshRtOn = (await (
    await router.handleFetch('/demo/micloudbackup/api/accounts/refresh', {
      method: 'POST',
      bodyText: JSON.stringify({ accountId: 'mi_demo_main' }),
    })
  ).json()) as { ok: boolean; account: { realtimeStatus: string; realtimeLastEventAt: number | null } };
  assert.equal(mcbRefreshRtOn.ok, true);
  assert.equal(mcbRefreshRtOn.account.realtimeStatus, 'connected');
  assert.equal(typeof mcbRefreshRtOn.account.realtimeLastEventAt, 'number');

  // enabled: false && realtimeEnabled: true -> account realtimeStatus must be disabled
  await router.handleFetch('/demo/micloudbackup/api/tasks/save', {
    method: 'POST',
    bodyText: JSON.stringify({
      id: mcbSaveFiltered.task.id,
      name: '仅图片归档',
      accountId: 'mi_demo_main',
      targetDir: '/nas/pool0/u10001/data/仅图片归档',
      selectedAlbumIds: ['1'],
      dirPreset: 'ym_album',
      mediaFilter: 'all',
      xmpSidecar: true,
      realtimeEnabled: true,
      schedule: 'manual',
      enabled: false,
    }),
  });
  const mcbStateRtPaused = (await (await router.handleFetch('/demo/micloudbackup/api/state')).json()) as {
    accounts: Array<{ accountId: string; realtimeStatus: string; realtimeLastEventAt: number | null }>;
  };
  const mcbAcctPaused = mcbStateRtPaused.accounts.find((a) => a.accountId === 'mi_demo_main');
  assert.equal(mcbAcctPaused?.realtimeStatus, 'disabled');
  assert.equal(mcbAcctPaused?.realtimeLastEventAt, null);

  // Re-enable then delete task -> account realtimeStatus must return to disabled
  await router.handleFetch('/demo/micloudbackup/api/tasks/save', {
    method: 'POST',
    bodyText: JSON.stringify({
      id: mcbSaveFiltered.task.id,
      name: '仅图片归档',
      accountId: 'mi_demo_main',
      targetDir: '/nas/pool0/u10001/data/仅图片归档',
      selectedAlbumIds: ['1'],
      dirPreset: 'ym_album',
      mediaFilter: 'all',
      xmpSidecar: true,
      realtimeEnabled: true,
      schedule: 'manual',
      enabled: true,
    }),
  });
  await router.handleFetch('/demo/micloudbackup/api/tasks/delete', {
    method: 'POST',
    bodyText: JSON.stringify({ taskId: mcbSaveFiltered.task.id }),
  });
  const mcbStateRtOff = (await (await router.handleFetch('/demo/micloudbackup/api/state')).json()) as {
    accounts: Array<{ accountId: string; realtimeStatus: string; realtimeLastEventAt: number | null }>;
  };
  const mcbAcctOff = mcbStateRtOff.accounts.find((a) => a.accountId === 'mi_demo_main');
  assert.equal(mcbAcctOff?.realtimeStatus, 'disabled');
  assert.equal(mcbAcctOff?.realtimeLastEventAt, null);

  // QR relogin for an existing account must update it in place without duplicating accounts
  const qrStartRes = (await (
    await router.handleFetch('/demo/micloudbackup/api/accounts/login-qr/start', {
      method: 'POST',
      bodyText: JSON.stringify({ reloginAccountId: 'mi_demo_main' }),
    })
  ).json()) as { ok: boolean; flowId: string };
  assert.equal(qrStartRes.ok, true);
  await router.handleFetch(`/demo/micloudbackup/api/accounts/login-qr/status?flowId=${qrStartRes.flowId}`);
  await router.handleFetch(`/demo/micloudbackup/api/accounts/login-qr/status?flowId=${qrStartRes.flowId}`);
  const qrDoneRes = (await (
    await router.handleFetch(`/demo/micloudbackup/api/accounts/login-qr/status?flowId=${qrStartRes.flowId}`)
  ).json()) as { ok: boolean; status: string; account: { accountId: string; status: string; realtimeStatus: string } };
  assert.equal(qrDoneRes.ok, true);
  assert.equal(qrDoneRes.status, 'completed');
  assert.equal(qrDoneRes.account.accountId, 'mi_demo_main');
  assert.equal(qrDoneRes.account.status, 'ok');
  assert.equal(qrDoneRes.account.realtimeStatus, 'disabled');
  const mcbStateAfterRelogin = (await (await router.handleFetch('/demo/micloudbackup/api/state')).json()) as {
    accounts: Array<{ accountId: string; status: string; loginMethod: string }>;
  };
  assert.equal(mcbStateAfterRelogin.accounts.length, 2);
  assert.equal(mcbStateAfterRelogin.accounts.find((a) => a.accountId === 'mi_demo_main')?.status, 'ok');
  assert.equal(mcbStateAfterRelogin.accounts.find((a) => a.accountId === 'mi_demo_main')?.loginMethod, 'qr');
  assert.equal(mcbRetry.queued, true);

  // Recorder summary, seeded task_demo_2, create/validate recorder task, immutability, realtime forced false
  const recSummary = (await (
    await router.handleFetch('/demo/micloudbackup/api/accounts/recorder-summary?accountId=mi_demo_main')
  ).json()) as {
    ok: boolean;
    totalCount: number;
    categories: Array<{ category: string; count: number }>;
  };
  assert.equal(recSummary.ok, true);
  assert.equal(recSummary.totalCount, 110);
  assert.equal(recSummary.categories.length, 4);
  const mcbStateWithRec = (await (await router.handleFetch('/demo/micloudbackup/api/state')).json()) as {
    tasks: Array<{ id: string; taskType: string; dirPreset: string }>;
  };
  assert.ok(mcbStateWithRec.tasks.some((t) => t.id === 'task_demo_2' && t.taskType === 'recorder'));

  const recImmutable = await router.handleFetch('/demo/micloudbackup/api/tasks/save', {
    method: 'POST',
    bodyText: JSON.stringify({
      id: 'task_demo_2',
      name: 'try change type',
      accountId: 'mi_demo_main',
      taskType: 'gallery',
      targetDir: '/nas/pool0/u10001/data/小米云录音',
      selectedAlbumIds: ['1'],
    }),
  });
  assert.equal(recImmutable.status, 400);

  const recSave = (await (
    await router.handleFetch('/demo/micloudbackup/api/tasks/save', {
      method: 'POST',
      bodyText: JSON.stringify({
        name: '通话录音归档',
        accountId: 'mi_demo_main',
        taskType: 'recorder',
        targetDir: '/nas/pool0/u10001/data/通话录音归档',
        selectedCategories: ['phonecall', 'app'],
        dirPreset: 'category_ym',
        metadataSidecar: true,
        audioTagBackfillMp3: true,
        realtimeEnabled: true,
        schedule: 'manual',
      }),
    })
  ).json()) as {
    ok: boolean;
    task: {
      id: string;
      taskType: string;
      realtimeEnabled: boolean;
      metadataSidecar: boolean;
      audioTagBackfillMp3: boolean;
    };
  };
  assert.equal(recSave.ok, true);
  assert.equal(recSave.task.taskType, 'recorder');
  assert.equal(recSave.task.realtimeEnabled, false);
  assert.equal(recSave.task.metadataSidecar, true);
  assert.equal(recSave.task.audioTagBackfillMp3, true);

  const recVerify = (await (
    await router.handleFetch('/demo/micloudbackup/api/tasks/verify', {
      method: 'POST',
      bodyText: JSON.stringify({ taskId: recSave.task.id, mode: 'quick' }),
    })
  ).json()) as { ok: boolean };
  assert.equal(recVerify.ok, true);
  const recReport = (await (
    await router.handleFetch(`/demo/micloudbackup/api/tasks/verify-report?taskId=${recSave.task.id}`)
  ).json()) as {
    ok: boolean;
    report: { items: Array<{ itemId: string; cloudDeleted?: boolean }> };
  };
  assert.equal(recReport.ok, true);
  assert.ok(recReport.report.items.some((it) => it.cloudDeleted === true));
});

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

test('download mock validates deleteWithFiles boolean and returns deletedTaskId', async () => {
  const router = new DemoBackendRouter();
  for (const pid of ['motrix', 'qbittorrent'] as const) {
    const createRes = await router.handleFetch(`/demo/${pid}/api/tasks`, {
      method: 'POST',
      bodyText: JSON.stringify({
        sourceUri: 'https://example.org/partial-check.iso',
        savePath: '/nas/pool0/demo/Downloads',
      }),
    });
    assert.equal(createRes.status, 200, `${pid} create task failed`);
    const created = (await createRes.json()) as { ok: boolean; task: { id: string } };
    assert.equal(created.ok, true);

    const badDeleteRes = await router.handleFetch(`/demo/${pid}/api/tasks/action`, {
      method: 'POST',
      bodyText: JSON.stringify({
        taskId: created.task.id,
        action: 'delete',
        deleteWithFiles: 'yes',
      }),
    });
    assert.equal(badDeleteRes.status, 400);

    const stale = await router.handleFetch(`/demo/${pid}/api/tasks/action`, {
      method: 'POST', bodyText: JSON.stringify({
        taskId: pid === 'motrix' ? 'mx-task-2' : 'qb-task-2', action: 'delete',
        deleteWithFiles: true, expectedCompleted: false,
      }),
    });
    assert.equal(stale.status, 409);
    assert.equal((await stale.json() as { errorCode: string }).errorCode, 'DELETE_SCOPE_CHANGED');
    const delRes = await router.handleFetch(`/demo/${pid}/api/tasks/action`, {
      method: 'POST',
      bodyText: JSON.stringify({
        taskId: created.task.id,
        action: 'delete',
        deleteWithFiles: true,
      }),
    });
    assert.equal(delRes.status, 200);
    const delBody = (await delRes.json()) as { ok: boolean; deletedTaskId?: string };
    assert.equal(delBody.ok, true);
    assert.equal(delBody.deletedTaskId, created.task.id);

    const stRes = await router.handleFetch(`/demo/${pid}/api/status`);
    assert.equal(stRes.status, 200);
    const stBody = (await stRes.json()) as {
      tasks: Array<{ id: string }>;
      orphanTasks?: unknown[];
    };
    assert.equal(stBody.tasks.some((t) => t.id === created.task.id), false);
    assert.deepEqual(stBody.orphanTasks, []);

    const badOrphanRes = await router.handleFetch(`/demo/${pid}/api/tasks/orphans/clear`, {
      method: 'POST',
      bodyText: JSON.stringify({ deleteTempFiles: 'yes' }),
    });
    assert.equal(badOrphanRes.status, 400);

    const clrOrphanRes = await router.handleFetch(`/demo/${pid}/api/tasks/orphans/clear`, {
      method: 'POST',
      bodyText: JSON.stringify({ deleteTempFiles: true }),
    });
    assert.equal(clrOrphanRes.status, 200);
    const clrOrphanBody = (await clrOrphanRes.json()) as {
      ok: boolean;
      clearedCount: number;
      orphanTasks: unknown[];
    };
    assert.equal(clrOrphanBody.ok, true);
    assert.equal(clrOrphanBody.clearedCount, 0);
    assert.deepEqual(clrOrphanBody.orphanTasks, []);
  }
  const changed = await router.handleFetch('/demo/qbittorrent/api/tasks/action', {
    method: 'POST', bodyText: JSON.stringify({ taskId: 'qb-task-3', action: 'delete', deleteWithFiles: true }),
  });
  assert.deepEqual(await changed.json(), { ok: true, deletedTaskId: 'qb-task-3', unverifiedFilesKept: 1 });
});

test('Demo directory creation mocks enforce cross-platform folder validation and case conflict guards', async () => {
  const router = new DemoBackendRouter();

  for (const pid of ['qbittorrent', 'motrix', '115sync', 'aliyundrivesync', 'pcbackup', 'webdav'] as const) {
    const parentPath =
      pid === 'qbittorrent' || pid === 'motrix'
        ? '/nas/pool0/u10001/data/Downloads'
        : pid === 'pcbackup'
          ? '/nas/pool0/u10001/data/PCBackups'
          : '/nas/pool0/u10001/data';
    const badRes = await router.handleFetch(`/demo/${pid}/api/directories/mkdir`, {
      method: 'POST',
      bodyText: JSON.stringify({ parentPath, name: 'NUL' }),
    });
    assert.equal(badRes.status, 400, `${pid} should reject NUL`);
    const badBody = (await badRes.json()) as { ok: boolean; errorCode?: string };
    assert.equal(badBody.ok, false);
    assert.equal(badBody.errorCode, 'INVALID_SUBFOLDER_NAME');

    const okRes = await router.handleFetch(`/demo/${pid}/api/directories/mkdir`, {
      method: 'POST',
      bodyText: JSON.stringify({ parentPath, name: 'Archive_2026' }),
    });
    assert.equal(okRes.status, 200, `${pid} should accept valid nested mkdir`);
    const okBody = (await okRes.json()) as { ok: boolean; path?: string };
    assert.equal(okBody.ok, true);
    assert.equal(okBody.path, `${parentPath}/Archive_2026`);

    const caseRes = await router.handleFetch(`/demo/${pid}/api/directories/mkdir`, {
      method: 'POST',
      bodyText: JSON.stringify({ parentPath, name: 'archive_2026' }),
    });
    assert.equal(caseRes.status, 409, `${pid} should reject case conflict`);
    const caseBody = (await caseRes.json()) as { ok: boolean; errorCode?: string };
    assert.equal(caseBody.errorCode, 'SUBFOLDER_CASE_CONFLICT');
  }

  const nvrBad = await router.handleFetch('/demo/nvr/api/storage/dirs', {
    method: 'POST',
    bodyText: JSON.stringify({ parent: '/nas/pool0/u10001/data', name: 'NUL.txt' }),
  });
  assert.equal(nvrBad.status, 400);

  const nvrOk = await router.handleFetch('/demo/nvr/api/storage/dirs', {
    method: 'POST',
    bodyText: JSON.stringify({ parent: '/nas/pool0/u10001/data', name: 'CamVault' }),
  });
  assert.equal(nvrOk.status, 200);

  const nvrCase = await router.handleFetch('/demo/nvr/api/storage/dirs', {
    method: 'POST',
    bodyText: JSON.stringify({ parent: '/nas/pool0/u10001/data', name: 'camvault' }),
  });
  assert.equal(nvrCase.status, 409);

  const songloftEmptyGet = await router.handleFetch('/demo/songloft/api/storage/dirs');
  assert.equal(songloftEmptyGet.status, 200);
  const songloftEmptyBody = (await songloftEmptyGet.json()) as {
    root?: string;
    directories?: string[];
  };
  assert.equal(songloftEmptyBody.root, '/nas/pool0/u10001/data');
  assert.ok(songloftEmptyBody.directories?.includes('/nas/pool0/u10001/data/Music'));

  const songloftRootGet = await router.handleFetch(
    '/demo/songloft/api/storage/dirs?parent=%2Fnas%2Fpool0%2Fu10001%2Fdata',
  );
  assert.equal(songloftRootGet.status, 200);
  const songloftRootBody = (await songloftRootGet.json()) as { directories?: string[] };
  assert.ok(songloftRootBody.directories?.includes('/nas/pool0/u10001/data/Music'));
  assert.equal(
    songloftRootBody.directories?.includes('/nas/pool0/u10001/data/Music/HiRes'),
    false,
  );

  const songloftMusicGet = await router.handleFetch(
    '/demo/songloft/api/storage/dirs?parent=%2Fnas%2Fpool0%2Fu10001%2Fdata%2FMusic',
  );
  assert.equal(songloftMusicGet.status, 200);
  const songloftMusicBody = (await songloftMusicGet.json()) as { directories?: string[] };
  assert.ok(songloftMusicBody.directories?.includes('/nas/pool0/u10001/data/Music/HiRes'));

  const songloftBad = await router.handleFetch('/demo/songloft/api/storage/dirs', {
    method: 'POST',
    bodyText: JSON.stringify({ parent: '/nas/pool0/u10001/data/Music', name: 'NUL' }),
  });
  assert.equal(songloftBad.status, 400);
  assert.equal(
    ((await songloftBad.json()) as { errorCode?: string }).errorCode,
    'INVALID_SUBFOLDER_NAME',
  );

  const songloftOk = await router.handleFetch('/demo/songloft/api/storage/dirs', {
    method: 'POST',
    bodyText: JSON.stringify({ parent: '/nas/pool0/u10001/data/Music', name: 'LiveSessions' }),
  });
  assert.equal(songloftOk.status, 200);
  const songloftOkBody = (await songloftOk.json()) as {
    path?: string;
    directories?: string[];
  };
  assert.equal(songloftOkBody.path, '/nas/pool0/u10001/data/Music/LiveSessions');
  assert.ok(songloftOkBody.directories?.includes('/nas/pool0/u10001/data/Music/LiveSessions'));

  const songloftCase = await router.handleFetch('/demo/songloft/api/storage/dirs', {
    method: 'POST',
    bodyText: JSON.stringify({ parent: '/nas/pool0/u10001/data/Music', name: 'livesessions' }),
  });
  assert.equal(songloftCase.status, 409);
  assert.equal(
    ((await songloftCase.json()) as { errorCode?: string }).errorCode,
    'SUBFOLDER_CASE_CONFLICT',
  );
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

test('WebDAV, PCBackup, and Songloft mocks align with real frontend API contracts', async () => {
  const router = new DemoBackendRouter();

  // WebDAV share sandboxRoot, immediate directory listing, and TLS configure validation/persistence
  const shareInit = (await (await router.handleFetch('/demo/webdav/api/share')).json()) as {
    ok: boolean;
    share: {
      sandboxRoot: string;
      directory: string;
      certificateMode: string;
      trustCertificatePem: string;
    };
  };
  assert.equal(shareInit.ok, true);
  assert.equal(shareInit.share.sandboxRoot, '/nas/pool0/u10001/data');
  assert.equal(shareInit.share.directory, '/nas/pool0/u10001/data/Media');
  assert.ok(shareInit.share.directory.startsWith(`${shareInit.share.sandboxRoot}/`));

  const rootDirs = (await (
    await router.handleFetch('/demo/webdav/api/directories?target=nas&parent=%2Fnas%2Fpool0%2Fu10001%2Fdata')
  ).json()) as { ok: boolean; directories: string[] };
  assert.equal(rootDirs.ok, true);
  assert.ok(rootDirs.directories.includes('/nas/pool0/u10001/data/Media'));
  assert.equal(rootDirs.directories.includes('/nas/pool0/u10001/data/Photos/2026'), false);

  const mediaDirs = (await (
    await router.handleFetch('/demo/webdav/api/directories?target=nas&parent=%2Fnas%2Fpool0%2Fu10001%2Fdata%2FMedia')
  ).json()) as { ok: boolean; directories: string[] };
  assert.deepEqual(mediaDirs.directories, [
    '/nas/pool0/u10001/data/Media',
    '/nas/pool0/u10001/data/Media/Movies',
    '/nas/pool0/u10001/data/Media/Music',
  ]);

  const remoteMkdir = await router.handleFetch('/demo/webdav/api/directories/mkdir', {
    method: 'POST',
    bodyText: JSON.stringify({ target: 'remote', connectionId: 'conn-home', parentPath: '/', name: 'RemoteNew' }),
  });
  assert.equal(remoteMkdir.status, 200);
  const remoteMkdirBody = (await remoteMkdir.json()) as { path: string };
  assert.equal(remoteMkdirBody.path, '/RemoteNew');

  assert.equal(
    (
      await router.handleFetch('/demo/webdav/api/share/configure', {
        method: 'POST',
        bodyText: JSON.stringify({ enabled: true, port: 80 }),
      })
    ).status,
    400,
  );
  assert.equal(
    (
      await router.handleFetch('/demo/webdav/api/share/configure', {
        method: 'POST',
        bodyText: JSON.stringify({ enabled: true, certificateMode: 'custom' }),
      })
    ).status,
    400,
  );

  const customCert = '-----BEGIN CERTIFICATE-----\nDEMO-CUSTOM-CERT\n-----END CERTIFICATE-----';
  const customKey = `-----BEGIN ${['PRIVATE', 'KEY-----'].join(' ')}\nDEMO-CUSTOM-KEY\n-----END ${['PRIVATE', 'KEY-----'].join(' ')}`;
  const cfgCustom = await router.handleFetch('/demo/webdav/api/share/configure', {
    method: 'POST',
    bodyText: JSON.stringify({
      enabled: true,
      directory: '/nas/pool0/u10001/data/Media/Movies',
      port: 5443,
      certificateMode: 'custom',
      certificatePem: customCert,
      privateKeyPem: customKey,
    }),
  });
  assert.equal(cfgCustom.status, 200);
  const cfgCustomBody = (await cfgCustom.json()) as {
    share: {
      address: string;
      directory: string;
      port: number;
      certificateMode: string;
      certificatePem: string;
      trustCertificatePem: string;
    };
  };
  assert.equal(cfgCustomBody.share.address, 'https://192.168.31.10:5443/dav');
  assert.equal(cfgCustomBody.share.directory, '/nas/pool0/u10001/data/Media/Movies');
  assert.equal(cfgCustomBody.share.port, 5443);
  assert.equal(cfgCustomBody.share.certificateMode, 'custom');
  assert.equal(cfgCustomBody.share.certificatePem, customCert);
  assert.equal(cfgCustomBody.share.trustCertificatePem, '');

  const cfgKeepCustom = await router.handleFetch('/demo/webdav/api/share/configure', {
    method: 'POST',
    bodyText: JSON.stringify({ enabled: true, port: 5444, certificateMode: 'custom', readOnly: false }),
  });
  assert.equal(cfgKeepCustom.status, 200);
  const cfgKeepCustomBody = (await cfgKeepCustom.json()) as { share: { address: string; certificatePem: string; readOnly: boolean } };
  assert.equal(cfgKeepCustomBody.share.address, 'https://192.168.31.10:5444/dav');
  assert.equal(cfgKeepCustomBody.share.certificatePem, customCert);
  assert.equal(cfgKeepCustomBody.share.readOnly, false);

  const cfgSelfSigned = await router.handleFetch('/demo/webdav/api/share/configure', {
    method: 'POST',
    bodyText: JSON.stringify({ enabled: true, certificateMode: 'selfSigned' }),
  });
  assert.equal(cfgSelfSigned.status, 200);
  const cfgSelfBody = (await cfgSelfSigned.json()) as { share: { certificateMode: string; trustCertificatePem: string } };
  assert.equal(cfgSelfBody.share.certificateMode, 'selfSigned');
  assert.ok(cfgSelfBody.share.trustCertificatePem.includes('BEGIN CERTIFICATE'));

  const cfgDisable = await router.handleFetch('/demo/webdav/api/share/configure', {
    method: 'POST',
    bodyText: JSON.stringify({ enabled: false }),
  });
  assert.equal(cfgDisable.status, 200);
  const cfgDisableBody = (await cfgDisable.json()) as { share: { running: boolean; address: string } };
  assert.equal(cfgDisableBody.share.running, false);
  assert.equal(cfgDisableBody.share.address, '');

  // WebDAV tasks schedule label & connections URL rules
  const wdTaskRes = (await (
    await router.handleFetch('/demo/webdav/api/tasks', {
      method: 'POST',
      bodyText: JSON.stringify({
        name: '手动核验任务',
        direction: 'upload',
        connectionId: 'conn-home',
        nasPath: '/nas/pool0/u10001/data/Photos',
        remotePath: '/Backup/Photos',
        schedule: 'manual',
      }),
    })
  ).json()) as { ok: boolean; task: { scheduleLabel: string } };
  assert.equal(wdTaskRes.task.scheduleLabel, '仅手动触发');

  assert.equal(
    (
      await router.handleFetch('/demo/webdav/api/connections', {
        method: 'POST',
        bodyText: JSON.stringify({ provider: 'webdav', name: 'NoUrl', url: '   ' }),
      })
    ).status,
    400,
  );
  const oneDriveConn = (await (
    await router.handleFetch('/demo/webdav/api/connections', {
      method: 'POST',
      bodyText: JSON.stringify({ provider: 'onedrive', name: '家庭 OneDrive', credential: '{}' }),
    })
  ).json()) as { ok: boolean; connection: { id: string; url: string } };
  assert.equal(oneDriveConn.connection.url, 'https://onedrive.live.com');

  // Deleting a connection referenced by an active task must return 409 CONNECTION_IN_USE with 0 changes
  const deleteInUseRes = await router.handleFetch('/demo/webdav/api/connections/delete', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'conn-home' }),
  });
  assert.equal(deleteInUseRes.status, 409);
  const deleteInUseBody = (await deleteInUseRes.json()) as {
    ok: boolean;
    errorCode?: string;
    error?: string;
  };
  assert.equal(deleteInUseBody.ok, false);
  assert.equal(deleteInUseBody.errorCode, 'CONNECTION_IN_USE');
  assert.match(deleteInUseBody.error ?? '', /先删除关联任务/);

  // Deleting an unreferenced connection succeeds and removes it
  const deleteFreeRes = await router.handleFetch('/demo/webdav/api/connections/delete', {
    method: 'POST',
    bodyText: JSON.stringify({ id: oneDriveConn.connection.id }),
  });
  assert.equal(deleteFreeRes.status, 200);
  const wdConnsAfterDelete = (await (
    await router.handleFetch('/demo/webdav/api/connections')
  ).json()) as { ok: boolean; connections: Array<{ id: string }> };
  assert.equal(
    wdConnsAfterDelete.connections.some((c) => c.id === 'conn-home'),
    true,
  );
  assert.equal(
    wdConnsAfterDelete.connections.some((c) => c.id === oneDriveConn.connection.id),
    false,
  );

  const wdTasksGet = await router.handleFetch('/demo/webdav/api/tasks');
  assert.equal(wdTasksGet.status, 200);
  const wdTasksBody = (await wdTasksGet.json()) as { ok: boolean; tasks: unknown[] };
  assert.equal(wdTasksBody.ok, true);
  assert.ok(Array.isArray(wdTasksBody.tasks));
  const wdConnsGet = await router.handleFetch('/demo/webdav/api/connections');
  assert.equal(wdConnsGet.status, 200);
  const wdConnsBody = (await wdConnsGet.json()) as { ok: boolean; connections: unknown[] };
  assert.equal(wdConnsBody.ok, true);
  assert.ok(Array.isArray(wdConnsBody.connections));

  for (const csUrl of ['/demo/115sync/api/tasks', '/demo/aliyundrivesync/api/tasks']) {
    const csTasksGet = await router.handleFetch(csUrl);
    assert.equal(csTasksGet.status, 200);
    const csTasksBody = (await csTasksGet.json()) as { ok: boolean; tasks: unknown[] };
    assert.equal(csTasksBody.ok, true);
    assert.ok(Array.isArray(csTasksBody.tasks));

    const csDefaultDl = await router.handleFetch(csUrl, {
      method: 'POST',
      bodyText: JSON.stringify({
        name: '下载默认冲突策略',
        direction: 'download',
        nasPath: '/nas/pool0/u10001/data/Documents',
        cloudPath: '/Docs',
        schedule: 'manual',
      }),
    });
    assert.equal(csDefaultDl.status, 200);
    const csDefaultDlBody = (await csDefaultDl.json()) as {
      ok: boolean;
      task: { id: string; direction: string; conflictPolicy?: string };
    };
    assert.equal(csDefaultDlBody.ok, true);
    assert.equal(csDefaultDlBody.task.conflictPolicy, 'keep_both');

    for (const [direction, badPolicy] of [
      ['download', 'invalid_mode'],
      ['download', 'prefer_remote'],
      ['bidirectional', 'overwrite'],
    ] as const) {
      const csBadPolicy = await router.handleFetch(csUrl, {
        method: 'POST',
        bodyText: JSON.stringify({
          name: '非法冲突策略',
          direction,
          nasPath: '/nas/pool0/u10001/data/Documents',
          cloudPath: '/Docs',
          schedule: 'manual',
          conflictPolicy: badPolicy,
        }),
      });
      assert.equal(csBadPolicy.status, 400);
      const csBadBody = (await csBadPolicy.json()) as { ok: boolean; errorCode?: string };
      assert.equal(csBadBody.ok, false);
      assert.equal(csBadBody.errorCode, 'INVALID_CONFLICT_POLICY');
    }

    const csUpdateUrl = `${csUrl}/update`;
    const csSetOverwrite = await router.handleFetch(csUpdateUrl, {
      method: 'POST',
      bodyText: JSON.stringify({
        taskId: csDefaultDlBody.task.id,
        conflictPolicy: 'overwrite',
      }),
    });
    assert.equal(csSetOverwrite.status, 200);
    assert.equal(
      ((await csSetOverwrite.json()) as { task: { conflictPolicy?: string } }).task.conflictPolicy,
      'overwrite',
    );

    const csBadSwitch = await router.handleFetch(csUpdateUrl, {
      method: 'POST',
      bodyText: JSON.stringify({
        taskId: csDefaultDlBody.task.id,
        direction: 'bidirectional',
        conflictPolicy: 'overwrite',
      }),
    });
    assert.equal(csBadSwitch.status, 400);

    const csSwitchToBidir = await router.handleFetch(csUpdateUrl, {
      method: 'POST',
      bodyText: JSON.stringify({
        taskId: csDefaultDlBody.task.id,
        direction: 'bidirectional',
      }),
    });
    assert.equal(csSwitchToBidir.status, 200);
    const csSwitchToBidirBody = (await csSwitchToBidir.json()) as {
      ok: boolean;
      task: { direction: string; conflictPolicy?: string };
    };
    assert.equal(csSwitchToBidirBody.task.direction, 'bidirectional');
    assert.equal(csSwitchToBidirBody.task.conflictPolicy, 'conflict_copy');

    const csSetPreferRemote = await router.handleFetch(csUpdateUrl, {
      method: 'POST',
      bodyText: JSON.stringify({
        taskId: csDefaultDlBody.task.id,
        conflictPolicy: 'prefer_remote',
      }),
    });
    assert.equal(csSetPreferRemote.status, 200);
    assert.equal(
      ((await csSetPreferRemote.json()) as { task: { conflictPolicy?: string } }).task.conflictPolicy,
      'prefer_remote',
    );

    const csSwitchToDownload = await router.handleFetch(csUpdateUrl, {
      method: 'POST',
      bodyText: JSON.stringify({
        taskId: csDefaultDlBody.task.id,
        direction: 'download',
      }),
    });
    assert.equal(csSwitchToDownload.status, 200);
    const csSwitchToDownloadBody = (await csSwitchToDownload.json()) as {
      ok: boolean;
      task: { direction: string; conflictPolicy?: string };
    };
    assert.equal(csSwitchToDownloadBody.task.direction, 'download');
    assert.equal(csSwitchToDownloadBody.task.conflictPolicy, 'keep_both');
  }

  // PCBackup nasTargetPath and scheduleLabel
  const pcbJobRes = (await (
    await router.handleFetch('/demo/pcbackup/api/jobs', {
      method: 'POST',
      bodyText: JSON.stringify({
        deviceId: 'pc-studio-01',
        sourceId: 'src-projects',
        nasTargetPath: '/nas/pool0/u10001/data/PCBackups/Workstation',
        schedule: '24h',
      }),
    })
  ).json()) as {
    ok: boolean;
    job: {
      nasTargetPath: string;
      scheduleLabel: string;
      retentionPolicy?: { mode: string };
      retentionLabel?: string;
    };
  };
  assert.equal(pcbJobRes.ok, true);
  assert.equal(pcbJobRes.job.nasTargetPath, '/nas/pool0/u10001/data/PCBackups/Workstation');
  assert.equal(pcbJobRes.job.scheduleLabel, '每 24 小时增量同步');
  assert.equal(pcbJobRes.job.retentionPolicy?.mode, 'off');
  assert.equal(pcbJobRes.job.retentionLabel, '未开启历史版本');

  const pcbJobsFull = await router.handleFetch('/demo/pcbackup/api/jobs');
  assert.equal(pcbJobsFull.status, 200);
  const pcbJobsFullBody = (await pcbJobsFull.json()) as Record<string, unknown>;
  assert.equal(pcbJobsFullBody.ok, true);
  for (const field of ['poolReady', 'jobs', 'devices', 'directories', 'lanTlsCertSha256', 'lanTlsPort', 'companionRelease']) {
    assert.equal(field in pcbJobsFullBody, true, `missing ${field} on full GET /api/jobs`);
  }
  const pcbJobsLight = await router.handleFetch('/demo/pcbackup/api/jobs?mode=light');
  assert.equal(pcbJobsLight.status, 200);
  const pcbJobsLightBody = (await pcbJobsLight.json()) as Record<string, unknown>;
  assert.equal(pcbJobsLightBody.ok, true);
  assert.ok(Array.isArray(pcbJobsLightBody.jobs));
  assert.ok(Array.isArray(pcbJobsLightBody.devices));
  assert.equal('directories' in pcbJobsLightBody, false);
  const pcbJobsInvalid = await router.handleFetch('/demo/pcbackup/api/jobs?mode=invalid');
  assert.equal(pcbJobsInvalid.status, 400);
  assert.equal(((await pcbJobsInvalid.json()) as { errorCode?: string }).errorCode, 'INVALID_MODE');

  // Songloft beforeId / afterId reorder & error checks
  const moveBefore = await router.handleFetch('/demo/songloft/api/library/songs/move', {
    method: 'POST',
    bodyText: JSON.stringify({ playlistId: 2, songId: 107, beforeId: 102 }),
  });
  assert.equal(moveBefore.status, 200);
  const afterBeforeSongs = (await (
    await router.handleFetch('/demo/songloft/api/library/songs?playlistId=2')
  ).json()) as { songs: Array<{ id: number }> };
  assert.deepEqual(
    afterBeforeSongs.songs.map((s) => s.id),
    [101, 107, 102, 105],
  );

  const moveAfter = await router.handleFetch('/demo/songloft/api/library/songs/move', {
    method: 'POST',
    bodyText: JSON.stringify({ playlistId: 2, songId: 101, afterId: 105 }),
  });
  assert.equal(moveAfter.status, 200);
  const afterMoveAfterSongs = (await (
    await router.handleFetch('/demo/songloft/api/library/songs?playlistId=2')
  ).json()) as { songs: Array<{ id: number }> };
  assert.deepEqual(
    afterMoveAfterSongs.songs.map((s) => s.id),
    [107, 102, 105, 101],
  );

  assert.equal(
    (
      await router.handleFetch('/demo/songloft/api/library/songs/move', {
        method: 'POST',
        bodyText: JSON.stringify({ playlistId: 2, songId: 101, beforeId: 102, afterId: 105 }),
      })
    ).status,
    400,
  );
  assert.equal(
    (
      await router.handleFetch('/demo/songloft/api/library/songs/move', {
        method: 'POST',
        bodyText: JSON.stringify({ playlistId: 2, songId: 99999, beforeId: 102 }),
      })
    ).status,
    409,
  );
});

test('Demo notification center enforces active 409, anti-resurrection, clearFinished, and Hub owner eviction', async () => {
  const router = new DemoBackendRouter();

  // Upsert an active NVR notification
  const activeUpsert = await router.handleFetch('./api/notifications/upsert', {
    method: 'POST',
    bodyText: JSON.stringify({
      id: 'nvr:download:seg-1',
      ownerPluginId: 'nvr',
      ownerLabel: '摄像头录像',
      title: '下载录像 (10:00 – 10:05)',
      status: 'running',
      stage: 'preparing',
      progressMode: 'indeterminate',
      detail: '正在准备下载文件',
    }),
  });
  assert.equal(activeUpsert.status, 200);

  // Active notification cannot be dismissed (HTTP 409)
  const activeDismiss = await router.handleFetch('./api/notifications/dismiss', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'nvr:download:seg-1' }),
  });
  assert.equal(activeDismiss.status, 409);
  const activeDismissBody = (await activeDismiss.json()) as { errorCode?: string };
  assert.equal(activeDismissBody.errorCode, 'NOTIFICATION_ACTIVE');

  // Cross-owner overwrite is rejected
  const crossOwner = await router.handleFetch('./api/notifications/upsert', {
    method: 'POST',
    bodyText: JSON.stringify({
      id: 'nvr:download:seg-1',
      ownerPluginId: 'dockerctl',
      ownerLabel: 'Docker 控制台',
      title: 'hijack',
      status: 'failed',
    }),
  });
  assert.equal(crossOwner.status, 400);

  // Heartbeat is alive only for active notifications
  const activeHb = (await (
    await router.handleFetch('./api/notifications/heartbeat', {
      method: 'POST',
      bodyText: JSON.stringify({ id: 'nvr:download:seg-1', ownerPluginId: 'nvr' }),
    })
  ).json()) as { ok: boolean; alive: boolean };
  assert.equal(activeHb.alive, true);

  // Transition to terminal and dismiss
  const finishUpsert = await router.handleFetch('./api/notifications/upsert', {
    method: 'POST',
    bodyText: JSON.stringify({
      id: 'nvr:download:seg-1',
      ownerPluginId: 'nvr',
      ownerLabel: '摄像头录像',
      title: '下载录像 (10:00 – 10:05)',
      status: 'succeeded',
      progressMode: 'determinate',
      percent: 100,
    }),
  });
  assert.equal(finishUpsert.status, 200);

  const terminalHb = (await (
    await router.handleFetch('./api/notifications/heartbeat', {
      method: 'POST',
      bodyText: JSON.stringify({ id: 'nvr:download:seg-1', ownerPluginId: 'nvr' }),
    })
  ).json()) as { ok: boolean; alive: boolean };
  assert.equal(terminalHb.alive, false);

  // remove requires valid ownerPluginId and returns 200 removed=false on mismatch
  assert.equal(
    (
      await router.handleFetch('./api/notifications/remove', {
        method: 'POST',
        bodyText: JSON.stringify({ id: 'nvr:download:seg-1' }),
      })
    ).status,
    400,
  );
  const mismatchRmRes = await router.handleFetch('./api/notifications/remove', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'nvr:download:seg-1', ownerPluginId: 'dockerctl' }),
  });
  assert.equal(mismatchRmRes.status, 200);
  const mismatchRmBody = (await mismatchRmRes.json()) as { removed: boolean };
  assert.equal(mismatchRmBody.removed, false);

  // Empty dismiss body returns 400
  assert.equal(
    (
      await router.handleFetch('./api/notifications/dismiss', {
        method: 'POST',
        bodyText: JSON.stringify({}),
      })
    ).status,
    400,
  );

  const dismissDone = await router.handleFetch('./api/notifications/dismiss', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'nvr:download:seg-1' }),
  });
  assert.equal(dismissDone.status, 200);
  const dismissDoneBody = (await dismissDone.json()) as {
    dismissedCount: number;
    notifications: unknown[];
  };
  assert.equal(dismissDoneBody.dismissedCount, 1);
  assert.equal(dismissDoneBody.notifications.length, 0);

  // Anti-resurrection: stale terminal upsert keeps it dismissed
  const staleResend = await router.handleFetch('./api/notifications/upsert', {
    method: 'POST',
    bodyText: JSON.stringify({
      id: 'nvr:download:seg-1',
      ownerPluginId: 'nvr',
      ownerLabel: '摄像头录像',
      title: '下载录像 (10:00 – 10:05)',
      status: 'succeeded',
      progressMode: 'determinate',
      percent: 100,
    }),
  });
  assert.equal(staleResend.status, 200);
  const staleResendBody = (await staleResend.json()) as { notifications: unknown[] };
  assert.equal(staleResendBody.notifications.length, 0);

  // Stateless plain-text notice: no task status/progress/finishedAtMs, heartbeat false, independently dismissible
  const noticeUpsert = await router.handleFetch('./api/notifications/upsert', {
    method: 'POST',
    bodyText: JSON.stringify({
      id: 'hub:notice:plain-1',
      ownerPluginId: 'hub',
      ownerLabel: '插件中心',
      title: '系统提醒',
      status: 'notice',
      detail: '这是一条不依赖任务状态的普通文本通知',
      percent: 80,
      progressMode: 'determinate',
    }),
  });
  assert.equal(noticeUpsert.status, 200);
  const noticeBody = (await noticeUpsert.json()) as {
    notification: { status: string; percent: number | null; finishedAtMs: number | null };
    notifications: Array<{ id: string }>;
  };
  assert.equal(noticeBody.notification.status, 'notice');
  assert.equal(noticeBody.notification.percent, null);
  assert.equal(noticeBody.notification.finishedAtMs, null);
  assert.ok(noticeBody.notifications.some((n) => n.id === 'hub:notice:plain-1'));

  const noticeHb = (await (
    await router.handleFetch('./api/notifications/heartbeat', {
      method: 'POST',
      bodyText: JSON.stringify({ id: 'hub:notice:plain-1', ownerPluginId: 'hub' }),
    })
  ).json()) as { ok: boolean; alive: boolean };
  assert.equal(noticeHb.alive, false);

  const dismissNotice = await router.handleFetch('./api/notifications/dismiss', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'hub:notice:plain-1' }),
  });
  assert.equal(dismissNotice.status, 200);
  const dismissNoticeBody = (await dismissNotice.json()) as {
    dismissedCount: number;
    notifications: Array<{ id: string }>;
  };
  assert.equal(dismissNoticeBody.dismissedCount, 1);
  assert.equal(dismissNoticeBody.notifications.length, 0);

  // Hub install & uninstall: uninstalling nvr evicts nvr-owned notifications & emits hub notification
  await router.handleFetch('./api/notifications/upsert', {
    method: 'POST',
    bodyText: JSON.stringify({
      id: 'nvr:download:seg-2',
      ownerPluginId: 'nvr',
      ownerLabel: '摄像头录像',
      title: '下载录像 (11:00 – 11:05)',
      status: 'running',
      progressMode: 'indeterminate',
    }),
  });
  const uninstallRes = await router.handleFetch('./api/uninstall', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'nvr', cleanMode: 'none' }),
  });
  assert.equal(uninstallRes.status, 200);

  const afterUninstall = (await (
    await router.handleFetch('./api/notifications')
  ).json()) as {
    ok: boolean;
    notifications: Array<{ id: string; ownerPluginId: string; stage?: string }>;
  };
  assert.equal(afterUninstall.ok, true);
  assert.equal(
    afterUninstall.notifications.some((n) => n.ownerPluginId === 'nvr'),
    false,
  );
  const hubUninstallNotif = afterUninstall.notifications.find((n) => n.ownerPluginId === 'hub');
  assert.ok(hubUninstallNotif);
  assert.equal(hubUninstallNotif.stage, '已完成');

  // Demo NVR missing-cleanup follows real cumulative + jobId dismiss contract
  // and pushes single-run notifications directly to HubStoreMock
  const cleanupUnconfirmed = await router.handleFetch('/demo/nvr/api/recordings/missing-cleanup/start', {
    method: 'POST',
    bodyText: JSON.stringify({ confirmed: false }),
  });
  assert.equal(cleanupUnconfirmed.status, 400);

  const cleanupStart1 = await router.handleFetch('/demo/nvr/api/recordings/missing-cleanup/start', {
    method: 'POST',
    bodyText: JSON.stringify({ confirmed: true }),
  });
  assert.equal(cleanupStart1.status, 200);
  const body1 = (await cleanupStart1.json()) as {
    job: { id: string; status: string; removed: number } | null;
    notice: { id: string; removed: number; runs: number } | null;
  };
  assert.equal(body1.job?.status, 'completed');
  assert.equal(body1.job?.removed, 2);
  assert.equal(body1.notice?.id, body1.job?.id);
  assert.equal(body1.notice?.runs, 1);
  assert.equal(body1.notice?.removed, 2);

  const afterCleanup1 = (await (
    await router.handleFetch('./api/notifications')
  ).json()) as {
    notifications: Array<{ id: string; ownerPluginId: string; status: string; detail: string }>;
  };
  const cleanupNotif1 = afterCleanup1.notifications.find(
    (n) => n.id === `nvr:missing-cleanup:${body1.job?.id}`,
  );
  assert.ok(cleanupNotif1);
  assert.equal(cleanupNotif1.ownerPluginId, 'nvr');
  assert.equal(cleanupNotif1.status, 'succeeded');
  assert.equal(cleanupNotif1.detail, '已清除 2 条失效录像记录');

  const cleanupStatus1 = (await (
    await router.handleFetch('/demo/nvr/api/recordings/missing-cleanup/status')
  ).json()) as typeof body1;
  assert.deepEqual(cleanupStatus1.job, body1.job);
  assert.deepEqual(cleanupStatus1.notice, body1.notice);

  const cleanupStart2 = await router.handleFetch('/demo/nvr/api/recordings/missing-cleanup/start', {
    method: 'POST',
    bodyText: JSON.stringify({ confirmed: true }),
  });
  assert.equal(cleanupStart2.status, 200);
  const body2 = (await cleanupStart2.json()) as typeof body1;
  assert.ok(body2.job && body1.job && body2.job.id !== body1.job.id);
  assert.equal(body2.notice?.id, body2.job?.id);
  assert.equal(body2.notice?.runs, 2);
  assert.equal(body2.notice?.removed, 4);

  const dismissMissingId = await router.handleFetch('/demo/nvr/api/recordings/missing-cleanup/dismiss', {
    method: 'POST',
    bodyText: JSON.stringify({}),
  });
  assert.equal(dismissMissingId.status, 400);

  const dismissWrongId = await router.handleFetch('/demo/nvr/api/recordings/missing-cleanup/dismiss', {
    method: 'POST',
    bodyText: JSON.stringify({ jobId: 'cl-other-nonexistent' }),
  });
  assert.equal(dismissWrongId.status, 200);
  const wrongBody = (await dismissWrongId.json()) as typeof body1;
  assert.equal(wrongBody.job?.id, body2.job?.id);
  assert.equal(wrongBody.notice?.id, body2.notice?.id);

  const dismissMatched = await router.handleFetch('/demo/nvr/api/recordings/missing-cleanup/dismiss', {
    method: 'POST',
    bodyText: JSON.stringify({ jobId: body2.job?.id }),
  });
  assert.equal(dismissMatched.status, 200);
  const clearedBody = (await dismissMatched.json()) as typeof body1;
  assert.equal(clearedBody.job, null);
  assert.equal(clearedBody.notice, null);

  const cleanupStatusAfter = (await (
    await router.handleFetch('/demo/nvr/api/recordings/missing-cleanup/status')
  ).json()) as typeof body1;
  assert.equal(cleanupStatusAfter.job, null);
  assert.equal(cleanupStatusAfter.notice, null);

  // Docker & Download mocks push backend notifications directly to HubStoreMock
  const pullRes = await router.handleFetch('/demo/dockerctl/api/images/pull', {
    method: 'POST',
    bodyText: JSON.stringify({ image: 'alpine:3.20' }),
  });
  assert.equal(pullRes.status, 200);

  const deployRes = await router.handleFetch('/demo/qbittorrent/api/engine/deploy', {
    method: 'POST',
    bodyText: JSON.stringify({}),
  });
  assert.equal(deployRes.status, 200);

  const afterPluginPushes = (await (
    await router.handleFetch('./api/notifications')
  ).json()) as {
    notifications: Array<{ id: string; ownerPluginId: string; status: string; title: string }>;
  };
  assert.ok(
    afterPluginPushes.notifications.some(
      (n) => n.ownerPluginId === 'dockerctl' && n.title === '拉取镜像 alpine:3.20' && n.status === 'succeeded',
    ),
  );
  assert.ok(
    afterPluginPushes.notifications.some(
      (n) => n.ownerPluginId === 'qbittorrent' && n.title === '部署受管 qBittorrent 引擎' && n.status === 'succeeded',
    ),
  );

  // clearFinished clears all terminal items:
  // 1 hub uninstall + 2 nvr cleanup + 1 docker pull + 1 qbittorrent deploy = 5
  const clearAll = (await (
    await router.handleFetch('./api/notifications/dismiss', {
      method: 'POST',
      bodyText: JSON.stringify({ clearFinished: true }),
    })
  ).json()) as { ok: boolean; dismissedCount: number; notifications: unknown[] };
  assert.equal(clearAll.ok, true);
  assert.equal(clearAll.dismissedCount, 5);
  assert.equal(clearAll.notifications.length, 0);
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

test('MiCloudBackup demo allocates non-colliding task IDs on first recorder creation', async () => {
  const router = new DemoBackendRouter();
  const res = await router.handleFetch('/demo/micloudbackup/api/tasks/save', {
    method: 'POST',
    bodyText: JSON.stringify({
      name: '首次创建云录音任务',
      accountId: 'mi_demo_main',
      taskType: 'recorder',
      targetDir: '/nas/pool0/u10001/data/首次创建云录音',
      selectedCategories: ['phonecall'],
      dirPreset: 'ym_flat',
      schedule: 'manual',
    }),
  });
  assert.equal(res.status, 200);
  const body = (await res.json()) as { ok: boolean; task: { id: string; taskType: string } };
  assert.equal(body.ok, true);
  assert.equal(body.task.taskType, 'recorder');
  assert.notEqual(body.task.id, 'task_demo_1');
  assert.notEqual(body.task.id, 'task_demo_2');

  const state = (await (await router.handleFetch('/demo/micloudbackup/api/state')).json()) as {
    tasks: Array<{ id: string; taskType: string }>;
  };
  assert.ok(state.tasks.some((t) => t.id === 'task_demo_1' && t.taskType === 'gallery'));
  assert.ok(state.tasks.some((t) => t.id === 'task_demo_2' && t.taskType === 'recorder'));
  assert.ok(state.tasks.some((t) => t.id === 'task_demo_3' && t.taskType === 'drive'));
  assert.ok(state.tasks.some((t) => t.id === body.task.id && t.taskType === 'recorder'));
});

test('MiCloudBackup demo supports drive folders, 3 sync modes, verify, and validation', async () => {
  const router = new DemoBackendRouter();
  const folderRes = await router.handleFetch('/demo/micloudbackup/api/accounts/drive-folders?accountId=mi_demo_main');
  assert.equal(folderRes.status, 200);
  const folderBody = (await folderRes.json()) as {
    ok: boolean;
    folders: Array<{ folderId: string; name: string }>;
    rootFileCount: number;
  };
  assert.equal(folderBody.ok, true);
  assert.ok(folderBody.folders.length >= 2);
  assert.ok(folderBody.rootFileCount > 0);

  const badRes = await router.handleFetch('/demo/micloudbackup/api/tasks/save', {
    method: 'POST',
    bodyText: JSON.stringify({
      name: '空范围云盘任务',
      accountId: 'mi_demo_main',
      taskType: 'drive',
      targetDir: '/nas/pool0/u10001/data/小米云盘',
      driveScope: 'selected',
      selectedDriveFolderIds: [],
      includeDriveRootFiles: false,
      driveSyncMode: 'smart',
    }),
  });
  assert.equal(badRes.status, 400);

  const saveRes = await router.handleFetch('/demo/micloudbackup/api/tasks/save', {
    method: 'POST',
    bodyText: JSON.stringify({
      name: '工作文档只增不减',
      accountId: 'mi_demo_main',
      taskType: 'drive',
      targetDir: '/nas/pool0/u10001/data/工作备份',
      driveScope: 'selected',
      selectedDriveFolderIds: [folderBody.folders[0].folderId],
      includeDriveRootFiles: true,
      driveSyncMode: 'append_only',
      realtimeEnabled: true,
      schedule: 'manual',
    }),
  });
  assert.equal(saveRes.status, 200);
  const saveBody = (await saveRes.json()) as {
    ok: boolean;
    task: { id: string; taskType: string; driveSyncMode: string; realtimeEnabled: boolean };
  };
  assert.equal(saveBody.ok, true);
  assert.equal(saveBody.task.taskType, 'drive');
  assert.equal(saveBody.task.driveSyncMode, 'append_only');
  assert.equal(saveBody.task.realtimeEnabled, true);
  assert.notEqual(saveBody.task.id, 'task_demo_3');

  const runRes = await router.handleFetch('/demo/micloudbackup/api/tasks/run', {
    method: 'POST',
    bodyText: JSON.stringify({ taskId: saveBody.task.id }),
  });
  assert.equal(runRes.status, 200);

  const verRes = await router.handleFetch('/demo/micloudbackup/api/tasks/verify', {
    method: 'POST',
    bodyText: JSON.stringify({ taskId: saveBody.task.id, mode: 'quick' }),
  });
  assert.equal(verRes.status, 200);
  const repRes = await router.handleFetch(
    `/demo/micloudbackup/api/tasks/verify-report?taskId=${encodeURIComponent(saveBody.task.id)}`,
  );
  const repBody = (await repRes.json()) as { ok: boolean; report: { missingCount: number } };
  assert.equal(repBody.ok, true);
  assert.equal(repBody.report.missingCount, 1);
});

const MICLOUD_DEMO_ROOT = '/nas/pool0/u10001/data';

async function saveMiCloudDemoTask(router: DemoBackendRouter, payload: Record<string, unknown>) {
  const response = await router.handleFetch('/demo/micloudbackup/api/tasks/save', {
    method: 'POST',
    bodyText: JSON.stringify({ accountId: 'mi_demo_main', ...payload }),
  });
  return {
    status: response.status,
    body: await response.json() as {
      ok: boolean; errorCode?: string; privateEffectivePath?: string;
      task?: {
        id: string; targetDir: string; runtimeState: string; realtimeEnabled: boolean;
        privateParentPath: string; privateFolderName: string; privateEffectivePath: string;
        syncedCount: number; lastRunAt: number | null;
      };
    },
  };
}

// Demo manual runs finish synchronously. Inject a running state only for tests
// of the asynchronous backend API's configuration-write contract.
function runningDemoTask(router: DemoBackendRouter, id: string) {
  const mock = router.plugins.micloudbackup as unknown as {
    tasks: Array<{ id: string; runtimeState: string; targetDir: string }>;
  };
  const task = mock.tasks.find((t) => t.id === id);
  assert.ok(task);
  task.runtimeState = 'running';
  return task;
}

test('MiCloudBackup demo supports note, contact, sms, and calllog tasks with guards', async () => {
  const router = new DemoBackendRouter();
  const save = (payload: Record<string, unknown>) => saveMiCloudDemoTask(router, payload);
  const base = MICLOUD_DEMO_ROOT;

  const summary = await router.handleFetch('/demo/micloudbackup/api/accounts/note-summary?accountId=mi_demo_main');
  assert.equal(summary.status, 200);
  const counts = (await summary.json()) as { ok: boolean; noteCount: number; todoCount: number };
  assert.equal(counts.ok, true);
  assert.ok(counts.noteCount > 0);
  assert.ok(counts.todoCount > 0);

  const noteConfig = {
    name: '笔记与待办归档', taskType: 'note', targetDir: `${base}/小米云笔记`,
    includeTodo: true, noteArchiveHistory: true, includePrivateNotes: true,
    privateNotesConfirmed: true, privateFolderName: '私密笔记', privateHideDot: true,
    realtimeEnabled: true,
  };
  const noConfirm = await save({ ...noteConfig, privateNotesConfirmed: false });
  assert.equal(noConfirm.status, 400);
  assert.equal(noConfirm.body.errorCode, 'PRIVATE_CONFIRM_REQUIRED');
  const dotBad = await save({ ...noteConfig, privateFolderName: '.bad' });
  assert.equal(dotBad.status, 400);
  assert.equal(dotBad.body.errorCode, 'PRIVATE_FOLDER_DOT_FORBIDDEN');

  const { body: noteOk, status: noteStatus } = await save({ ...noteConfig, privateParentPath: noteConfig.targetDir });
  assert.equal(noteStatus, 200);
  assert.equal(noteOk.ok, true);
  assert.equal(noteOk.privateEffectivePath, `${noteConfig.targetDir}/.私密笔记`);
  assert.equal(noteOk.task?.realtimeEnabled, true);

  for (const [taskType, extra] of [
    ['contact', { contactSnapshotRetention: 10, realtimeEnabled: true }],
    ['sms', { smsIncludeLocked: true, smsExportMarkdown: true, smsExportCsv: true, smsLookupContacts: true, realtimeEnabled: true }],
    ['calllog', { calllogExportCsv: true, calllogLookupContacts: true, realtimeEnabled: true }],
  ] as const) {
    const { status, body } = await save({ name: `${taskType}备份`, taskType, targetDir: `${base}/${taskType}`, ...extra });
    assert.equal(status, 200);
    assert.equal(body.ok, true);
    assert.equal(body.task?.realtimeEnabled, taskType !== 'calllog');
    const verify = await router.handleFetch('/demo/micloudbackup/api/tasks/verify', {
      method: 'POST', bodyText: JSON.stringify({ taskId: body.task!.id, mode: 'quick' }),
    });
    assert.equal(verify.status, 200);
  }

  const publicNote = {
    id: noteOk.task!.id, name: noteConfig.name, taskType: 'note', targetDir: noteConfig.targetDir,
    includePrivateNotes: false, privateParentPath: `${base}/should_clear`, privateFolderName: 'should_clear',
  };
  const { body: noteNoPriv } = await save(publicNote);
  assert.equal(noteNoPriv.ok, true);
  for (const key of ['privateParentPath', 'privateFolderName', 'privateEffectivePath'] as const) {
    assert.equal(noteNoPriv.task?.[key], '');
  }

  // Editing the seeded task preserves the runtime and existing backup metadata.
  const { body: galleryEdit } = await save({
    id: 'task_demo_1', name: '主力相册每日备份-更新', taskType: 'gallery',
    targetDir: `${base}/小米云相册`, selectedAlbumIds: ['1', '2'],
  });
  assert.equal(galleryEdit.ok, true);
  assert.equal(galleryEdit.task?.syncedCount, 1520);
  assert.ok(galleryEdit.task?.lastRunAt != null);

  // These are public API outcomes, not references to the mock's helper functions.
  const rejected = [
    { task: { name: '通讯录非法保留数', taskType: 'contact', targetDir: `${base}/contact_bad`, contactSnapshotRetention: true }, status: 400, code: 'TASK_INVALID_RETENTION' },
    { task: { name: '跨类型冲突', taskType: 'contact', targetDir: `${base}/小米云相册` }, status: 409, code: 'TASK_DIR_CONFLICT' },
    { task: { ...noteConfig, name: '私密与待办冲突', targetDir: `${base}/note_intra`, privateParentPath: `${base}/note_intra`, privateFolderName: 'todos', privateHideDot: false }, status: 400, code: 'PRIVATE_DIR_CONFLICT' },
    { task: { ...noteConfig, name: '字符串布尔', targetDir: `${base}/note_strbool`, includePrivateNotes: 'false' }, status: 400, code: 'TASK_INVALID_PARAM' },
    { task: { name: '同类型冲突相册', taskType: 'gallery', targetDir: `${base}/小米云相册`, selectedAlbumIds: ['1'] }, status: 409, code: 'TASK_DIR_CONFLICT' },
    { task: { name: '非空目录新建', taskType: 'gallery', targetDir: `${base}/我的照片`, selectedAlbumIds: ['1'] }, status: 409, code: 'TASK_DIR_NOT_EMPTY' },
  ];
  for (const { task, status, code } of rejected) {
    const result = await save(task);
    assert.equal(result.status, status);
    assert.equal(result.body.errorCode, code);
  }

  // A running note task without private notes accepts a harmless name edit,
  // but malformed private flags must still return 400 rather than TASK_RUNNING.
  runningDemoTask(router, publicNote.id);
  const rename = await save({ ...publicNote, name: '笔记运行中改名' });
  assert.equal(rename.status, 200);
  assert.equal(rename.body.task?.runtimeState, 'running');
  const invalid = await save({ ...publicNote, includePrivateNotes: 'false' });
  assert.equal(invalid.status, 400);
  assert.equal(invalid.body.errorCode, 'TASK_INVALID_PARAM');
});

test('MiCloudBackup demo validates running-task scope sets and private-folder input', async () => {
  const router = new DemoBackendRouter();
  const base = MICLOUD_DEMO_ROOT;
  const save = (payload: Record<string, unknown>) => saveMiCloudDemoTask(router, payload);
  const scenarios = [
    {
      config: { taskType: 'drive', name: '运行云盘', targetDir: `${base}/scope-drive`,
        driveScope: 'selected', selectedDriveFolderIds: ['folder1', 'folder2'], includeDriveRootFiles: false },
      reordered: { selectedDriveFolderIds: ['folder2', 'folder1', 'folder2'] },
      changed: [{ selectedDriveFolderIds: ['folder1'] }],
    },
    {
      config: { taskType: 'recorder', name: '运行录音', targetDir: `${base}/scope-rec`,
        selectedCategories: ['recorder', 'fm'] },
      reordered: { selectedCategories: ['fm', 'recorder'] },
      changed: [{ selectedCategories: ['recorder'] }, { dirPreset: 'category_flat' }],
    },
    {
      config: { taskType: 'gallery', name: '运行相册', targetDir: `${base}/scope-gallery`,
        selectedAlbumIds: ['1', '2'], selectedSharedAlbumIds: ['shared1', 'shared2'] },
      reordered: { selectedAlbumIds: ['2', '1'], selectedSharedAlbumIds: ['shared2', 'shared1'] },
      changed: [{ selectedSharedAlbumIds: ['shared1'] }, { dirPreset: 'album_ym' }, { mediaFilter: 'image' }],
    },
  ];
  for (const { config, reordered, changed } of scenarios) {
    const created = await save(config);
    assert.equal(created.status, 200);
    const id = created.body.task!.id;
    runningDemoTask(router, id);
    const unchanged = await save({ ...config, id, ...reordered });
    assert.equal(unchanged.status, 200);
    assert.equal(unchanged.body.task?.runtimeState, 'running');
    for (const patch of changed) {
      const result = await save({ ...config, id, ...patch });
      assert.equal(result.status, 409);
      assert.equal(result.body.errorCode, 'TASK_RUNNING');
    }
    // The omitted preset meant the default on creation. Explicitly sending
    // that default when editing must remain allowed (and vice versa).
    if (config.taskType === 'recorder' || config.taskType === 'gallery') {
      const defPreset = config.taskType === 'recorder' ? 'category_ym' : 'album_flat';
      const explicit = await save({ ...config, id, dirPreset: defPreset });
      assert.equal(explicit.status, 200);
      assert.equal(explicit.body.task?.runtimeState, 'running');
      assert.equal((await save({ ...config, id })).status, 200);
      if (config.taskType === 'gallery') {
        const noAlbums = await save({ ...config, id, selectedAlbumIds: undefined, selectedSharedAlbumIds: undefined });
        assert.equal(noAlbums.status, 400);
        assert.equal(noAlbums.body.errorCode, 'TASK_NO_ALBUMS');
      } else {
        // Missing categories default to all, rather than to the old subset.
        const allCategories = await save({ ...config, id, selectedCategories: undefined });
        assert.equal(allCategories.status, 409);
        assert.equal(allCategories.body.errorCode, 'TASK_RUNNING');
      }
    }
  }

  for (const taskType of ['gallery', 'note']) {
    const config = {
      name: `运行私密-${taskType}`, taskType, targetDir: `${base}/scope-private-${taskType}`,
      ...(taskType === 'gallery' ? {
        selectedAlbumIds: ['1'], includePrivateAlbum: true, privateAlbumConfirmed: true,
      } : {
        includePrivateNotes: true, privateNotesConfirmed: true,
      }),
      privateFolderName: '私密备份',
    };
    const created = await save(config);
    assert.equal(created.status, 200);
    const id = created.body.task!.id;
    runningDemoTask(router, id);
    const sameEffectiveParent = await save({ ...config, id, privateParentPath: `${config.targetDir}/` });
    assert.equal(sameEffectiveParent.status, 200);
    assert.equal(sameEffectiveParent.body.task?.runtimeState, 'running');
    const invalid = await save({ ...config, id, privateFolderName: undefined });
    assert.equal(invalid.status, 400);
    assert.equal(invalid.body.errorCode, 'PRIVATE_FOLDER_INVALID');
    const changed = await save({ ...config, id, privateFolderName: '新私密备份' });
    assert.equal(changed.status, 409);
    assert.equal(changed.body.errorCode, 'TASK_RUNNING');
  }
});

test('MiCloudBackup demo requires targetDir for every new and existing task', async () => {
  const router = new DemoBackendRouter();
  const save = (payload: Record<string, unknown>) => saveMiCloudDemoTask(router, payload);
  for (const taskType of ['gallery', 'recorder', 'drive', 'note', 'contact', 'sms', 'calllog']) {
    const config = {
      taskType,
      name: `目录必填-${taskType}`,
      selectedAlbumIds: ['1'],
    };
    const targetDir = `${MICLOUD_DEMO_ROOT}/required-${taskType}`;
    for (const missing of [undefined, '', ' \t ']) {
      const rejected = await save({ ...config, targetDir: missing });
      assert.equal(rejected.status, 400);
      assert.equal(rejected.body.errorCode, 'TASK_INVALID_TARGET');
    }

    const created = await save({ ...config, targetDir: `  ${targetDir}  ` });
    assert.equal(created.status, 200);
    assert.equal(created.body.task?.targetDir, targetDir);
    const id = created.body.task!.id;
    const task = runningDemoTask(router, id);
    for (const state of ['idle', 'running']) {
      task.runtimeState = state;
      for (const missing of [undefined, '', ' \t ']) {
        const rejected = await save({ ...config, id, targetDir: missing });
        assert.equal(rejected.status, 400);
        assert.equal(rejected.body.errorCode, 'TASK_INVALID_TARGET');
        // Check the public state, not just the stale task object used to inject activity.
        const response = await router.handleFetch('/demo/micloudbackup/api/state');
        const snapshot = await response.json() as { tasks: Array<{ id: string; targetDir: string; runtimeState: string }> };
        const current = snapshot.tasks.find((t) => t.id === id);
        assert.equal(current?.targetDir, targetDir);
        assert.equal(current?.runtimeState, state);
      }
    }
  }
});

test('MiCloudBackup password CAPTCHA supports manual refresh and rejects stale or expired challenges', async () => {
  const router = new DemoBackendRouter();
  // This map contains only local, generated demo challenges. No real Xiaomi
  // account or external CAPTCHA is involved in the regression.
  const mock = router.plugins.micloudbackup as unknown as {
    passwordFlows: Map<string, { code: string; updatedAt: number }>;
  };
  const credentials = { account: 'synthetic-demo', password: 'demo-only' };
  const submit = async (path: string, body: Record<string, unknown>) => {
    const response = await router.handleFetch(`/demo/micloudbackup/api/accounts/login-password/${path}`, {
      method: 'POST',
      bodyText: JSON.stringify(body),
    });
    return {
      status: response.status,
      data: await response.json() as {
        status?: string; flowId?: string; captchaDataUrl?: string; errorCode?: string;
        account?: { accountId: string };
      },
    };
  };
  const first = await submit('start', credentials);
  assert.equal(first.status, 200);
  assert.equal(first.data.status, 'captcha_required');
  assert.ok(first.data.flowId);
  assert.match(first.data.captchaDataUrl || '', /^data:image\/svg\+xml;base64,/);
  const flowId = first.data.flowId!;
  const oldCode = mock.passwordFlows.get(flowId)!.code;
  const refreshed = await submit('captcha-refresh', { flowId });
  assert.equal(refreshed.status, 200);
  assert.equal(refreshed.data.flowId, flowId);
  assert.notEqual(refreshed.data.captchaDataUrl, first.data.captchaDataUrl);
  assert.notEqual(mock.passwordFlows.get(flowId)!.code, oldCode);

  const stale = await submit('start', { ...credentials, flowId, captchaCode: oldCode });
  assert.equal(stale.status, 200);
  assert.equal(stale.data.status, 'captcha_required');
  assert.equal(stale.data.account, undefined);
  const currentCode = mock.passwordFlows.get(flowId)!.code;
  const done = await submit('start', { ...credentials, flowId, captchaCode: currentCode });
  assert.equal(done.status, 200);
  assert.equal(done.data.status, 'completed');
  assert.ok(done.data.account?.accountId);
  assert.equal((await submit('captcha-refresh', { flowId })).data.errorCode, 'LOGIN_FLOW_NOT_FOUND');

  const second = await submit('start', credentials);
  const expiredId = second.data.flowId!;
  mock.passwordFlows.get(expiredId)!.updatedAt -= 601000;
  const expired = await submit('captcha-refresh', { flowId: expiredId });
  assert.equal(expired.status, 404);
  assert.equal(expired.data.errorCode, 'LOGIN_FLOW_NOT_FOUND');
  assert.equal((await submit('start', { ...credentials, flowId: expiredId })).status, 404);
  const restarted = await submit('start', credentials);
  assert.equal(restarted.status, 200);
  assert.equal(restarted.data.status, 'captcha_required');
  assert.notEqual(restarted.data.flowId, expiredId);
});

test('MiCloudBackup demo supports configurable runHistoryLimit with immediate pruning', async () => {
  const router = new DemoBackendRouter();
  const stateRes = await (await router.handleFetch('/demo/micloudbackup/api/state')).json() as {
    ok: boolean;
    runHistoryLimit: number;
    recentRuns: Array<{ runId: string }>;
  };
  assert.equal(stateRes.ok, true);
  assert.equal(stateRes.runHistoryLimit, 30);

  const badRes = await router.handleFetch('/demo/micloudbackup/api/runs/settings', {
    method: 'POST',
    bodyText: JSON.stringify({ limit: 42 }),
  });
  assert.equal(badRes.status, 400);
  const badBody = await badRes.json() as { errorCode?: string };
  assert.equal(badBody.errorCode, 'INVALID_RUN_HISTORY_LIMIT');

  const set50Res = await router.handleFetch('/demo/micloudbackup/api/runs/settings', {
    method: 'POST',
    bodyText: JSON.stringify({ limit: 50 }),
  });
  assert.equal(set50Res.status, 200);
  const set50Body = await set50Res.json() as { ok: boolean; runHistoryLimit: number; deletedCount: number };
  assert.equal(set50Body.runHistoryLimit, 50);
  assert.equal(set50Body.deletedCount, 0);

  for (let i = 0; i < 40; i += 1) {
    const runRes = await router.handleFetch('/demo/micloudbackup/api/tasks/run', {
      method: 'POST',
      bodyText: JSON.stringify({ taskId: 'task_demo_1' }),
    });
    assert.equal(runRes.status, 200);
  }
  const beforePrune = await (await router.handleFetch('/demo/micloudbackup/api/state')).json() as {
    recentRuns: Array<{ runId: string }>;
  };
  assert.equal(beforePrune.recentRuns.length, 42);

  const set30Res = await router.handleFetch('/demo/micloudbackup/api/runs/settings', {
    method: 'POST',
    bodyText: JSON.stringify({ limit: 30 }),
  });
  assert.equal(set30Res.status, 200);
  const set30Body = await set30Res.json() as {
    ok: boolean;
    runHistoryLimit: number;
    deletedCount: number;
    recentRuns: Array<{ runId: string }>;
  };
  assert.equal(set30Body.runHistoryLimit, 30);
  assert.equal(set30Body.deletedCount, 12);
  assert.equal(set30Body.recentRuns.length, 30);

  // Increasing back to 100 does not backfill pruned runs
  const set100Body = await (await router.handleFetch('/demo/micloudbackup/api/runs/settings', {
    method: 'POST',
    bodyText: JSON.stringify({ limit: 100 }),
  })).json() as { ok: boolean; runHistoryLimit: number; deletedCount: number; recentRuns: Array<{ runId: string }> };
  assert.equal(set100Body.runHistoryLimit, 100);
  assert.equal(set100Body.deletedCount, 0);
  assert.equal(set100Body.recentRuns.length, 30);

  const tasksOnly = await (await router.handleFetch('/demo/micloudbackup/api/tasks')).json() as Record<string, unknown>;
  assert.equal(tasksOnly.ok, true);
  assert.ok(Array.isArray(tasksOnly.tasks));
  assert.ok('queue' in tasksOnly && 'defaultDataRoot' in tasksOnly);
  assert.equal('accounts' in tasksOnly, false);
  assert.equal('recentRuns' in tasksOnly, false);

  const accountsOnly = await (await router.handleFetch('/demo/micloudbackup/api/accounts')).json() as Record<string, unknown>;
  assert.equal(accountsOnly.ok, true);
  assert.ok(Array.isArray(accountsOnly.accounts));
  assert.equal('tasks' in accountsOnly, false);
  assert.equal('recentRuns' in accountsOnly, false);

  const runsOnly = await (await router.handleFetch('/demo/micloudbackup/api/runs')).json() as Record<string, unknown>;
  assert.equal(runsOnly.ok, true);
  assert.equal(runsOnly.runHistoryLimit, 100);
  assert.ok(Array.isArray(runsOnly.runs));
  assert.equal((runsOnly.runs as unknown[]).length, 30);
  const readRuns = async (query: string) => (await (await router.handleFetch(`/demo/micloudbackup/api/runs${query}`)).json()) as { runs: Array<{ taskId: string }>; runHistoryLimit: number };
  const filtered = await readRuns('?taskId=task_demo_1&limit=2');
  assert.equal(filtered.runs.length, 2);
  assert.ok(filtered.runs.every((r) => r.taskId === 'task_demo_1'));
  assert.equal(filtered.runHistoryLimit, 100);
  assert.equal((await readRuns('?taskId=no-such-task')).runs.length, 0);
  assert.equal((await readRuns('?limit=-1')).runs.length, 1);
  assert.equal((await readRuns('?limit=bad')).runs.length, 30);
});

test('MiCloudBackup demo supports 2FA device_push polling, channel switching, verify, and cancel', async () => {
  const router = new DemoBackendRouter();
  const mock = router.plugins.micloudbackup as unknown as {
    passwordFlows: Map<string, { code: string; cooldowns?: Record<string, number> }>;
  };
  const post = async (path: string, body: Record<string, unknown>) => {
    const resp = await router.handleFetch(`/demo/micloudbackup/api/accounts/login-password/${path}`, {
      method: 'POST',
      bodyText: JSON.stringify(body),
    });
    return { status: resp.status, data: await resp.json() as Record<string, unknown> };
  };

  // Flow 1: multi-channel defers send until user confirms, then device_push completes on second poll
  const creds = { account: 'demo-2fa@example.invalid', password: 'pw' };
  const cap = await post('start', creds);
  const fid1 = String(cap.data.flowId);
  const twofa1 = await post('start', { ...creds, flowId: fid1, captchaCode: mock.passwordFlows.get(fid1)!.code });
  assert.equal(twofa1.status, 200);
  assert.equal(twofa1.data.status, 'twofa_required');
  assert.equal(twofa1.data.channel, 'device_push');
  assert.equal(twofa1.data.challengeSent, false);
  assert.equal(Array.isArray(twofa1.data.availableChannels), true);
  const poll = async (id: string) => (await router.handleFetch(`/demo/micloudbackup/api/accounts/login-password/twofa-status?flowId=${id}`)).json();
  assert.equal((await poll(fid1)).status, 'idle');
  assert.equal((await poll(fid1)).account, null);
  const triggeredPush = await post('twofa-select', { flowId: fid1, channel: 'device_push' });
  assert.equal(triggeredPush.status, 200);
  assert.equal(triggeredPush.data.challengeSent, true);
  const poll1 = await (await router.handleFetch(`/demo/micloudbackup/api/accounts/login-password/twofa-status?flowId=${fid1}`)).json() as Record<string, unknown>;
  assert.equal(poll1.status, 'waiting');
  const poll2 = await (await router.handleFetch(`/demo/micloudbackup/api/accounts/login-password/twofa-status?flowId=${fid1}`)).json() as Record<string, unknown>;
  assert.equal(poll2.status, 'completed');
  assert.ok(poll2.account);

  // Flow 2: switch to phone, verify before send rejected, wrong code fails cleanly, right code succeeds
  const cap2 = await post('start', creds);
  const fid2 = String(cap2.data.flowId);
  await post('start', { ...creds, flowId: fid2, captchaCode: mock.passwordFlows.get(fid2)!.code });
  const unsent = await post('verify', { flowId: fid2, code: '123456' });
  assert.equal(unsent.status, 400);
  assert.equal(unsent.data.errorCode, 'LOGIN_INVALID_INPUT');
  // A synthetic SMS send refusal before any confirmed ticket is still an error.
  mock.passwordFlows.get(fid2)!.cooldowns = { phone: Date.now() + 30_000 };
  const firstDenied = await post('twofa-select', { flowId: fid2, channel: 'phone' });
  assert.equal(firstDenied.status, 429);
  assert.equal((await post('verify', { flowId: fid2, code: '123456' })).status, 400);
  mock.passwordFlows.get(fid2)!.cooldowns!.phone = Date.now() - 1;
  const switched = await post('twofa-select', { flowId: fid2, channel: 'phone' });
  assert.equal(switched.status, 200);
  assert.equal(switched.data.channel, 'phone');
  assert.equal(switched.data.challengeSent, true);
  assert.ok(Number(switched.data.resendCooldownSec) > 0);
  // A resend of the same live challenge is a no-op during its cooldown.
  const phoneCooldown = mock.passwordFlows.get(fid2)!.cooldowns!.phone;
  const resend = await post('twofa-select', { flowId: fid2, channel: 'phone' });
  assert.equal(resend.status, 200);
  assert.equal(resend.data.challengeSent, true);
  assert.equal(mock.passwordFlows.get(fid2)!.cooldowns!.phone, phoneCooldown);
  // Explicit refusal to send to email must leave the prior SMS available.
  mock.passwordFlows.get(fid2)!.cooldowns!.email = Date.now() + 30_000;
  const deniedSwitch = await post('twofa-select', { flowId: fid2, channel: 'email' });
  assert.equal(deniedSwitch.status, 200);
  assert.equal(deniedSwitch.data.channel, 'phone');
  assert.equal(deniedSwitch.data.challengeSent, true);
  assert.ok(deniedSwitch.data.sendError);
  const wrongAfterDenial = await post('verify', { flowId: fid2, code: '000000' });
  assert.equal(wrongAfterDenial.data.errorCode, 'LOGIN_2FA_WRONG');
  assert.equal(mock.passwordFlows.get(fid2)!.cooldowns!.phone, phoneCooldown);

  // An actual successful switch replaces the active ticket. Trying to switch
  // back in the earlier cooldown retains email, not the old SMS.
  mock.passwordFlows.get(fid2)!.cooldowns!.email = Date.now() - 1;
  assert.equal((await post('twofa-select', { flowId: fid2, channel: 'email' })).data.channel, 'email');
  const stillCooling = await post('twofa-select', { flowId: fid2, channel: 'phone' });
  assert.equal(stillCooling.status, 200);
  assert.equal(stillCooling.data.channel, 'email');
  assert.equal(stillCooling.data.challengeSent, true);
  assert.ok(stillCooling.data.sendError);
  mock.passwordFlows.get(fid2)!.cooldowns!.phone = Date.now() - 1;
  const freshPhone = await post('twofa-select', { flowId: fid2, channel: 'phone' });
  assert.equal(freshPhone.status, 200);
  assert.equal(freshPhone.data.challengeSent, true);
  assert.ok(Number(freshPhone.data.resendCooldownSec) > 0);
  assert.equal((await poll(fid2)).status, 'idle');
  const wrong = await post('verify', { flowId: fid2, code: '000000' });
  assert.equal(wrong.status, 400);
  assert.equal(wrong.data.errorCode, 'LOGIN_2FA_WRONG');
  const done = await post('verify', { flowId: fid2, code: '123456' });
  assert.equal(done.status, 200);
  assert.equal(done.data.status, 'completed');

  // A synthetic chained fixture asks for another factor only after the first
  // succeeds. Both code and push paths require an explicit second send.
  for (const first of ['phone', 'device_push']) {
    const chain = { ...creds, account: 'demo-2fa-chain@example.invalid' };
    const fid = String((await post('start', chain)).data.flowId);
    await post('start', { ...chain, flowId: fid, captchaCode: mock.passwordFlows.get(fid)!.code });
    await post('twofa-select', { flowId: fid, channel: first });
    let next;
    if (first === 'device_push') {
      assert.equal((await poll(fid)).status, 'waiting');
      const result = await poll(fid);
      assert.equal(result.status, 'twofa_required');
      assert.equal(result.account, null);
      assert.equal(result.error, null);
      // Repeated status reads retain the same complete response shape while
      // the second factor is still waiting for an explicit send.
      const repeated = await poll(fid);
      assert.equal(repeated.status, 'twofa_required');
      assert.equal(repeated.account, null);
      assert.equal(repeated.error, null);
      next = result.challenge;
    } else {
      next = (await post('verify', { flowId: fid, code: '123456' })).data;
    }
    assert.equal(next.flowId, fid);
    assert.equal(next.status, 'twofa_required');
    assert.equal(next.challengeSent, false);
    assert.deepEqual(next.availableChannels.map((c: { channel: string }) => c.channel), ['email']);
    assert.equal((await post('verify', { flowId: fid, code: '123456' })).status, 400);
    assert.equal((await post('twofa-select', { flowId: fid, channel: 'phone' })).status, 400);
    assert.equal((await post('twofa-select', { flowId: fid, channel: 'email' })).data.challengeSent, true);
    assert.equal((await post('verify', { flowId: fid, code: '123456' })).data.status, 'completed');
  }

  // Flow 3: cancel removes flow
  const cap3 = await post('start', creds);
  const fid3 = String(cap3.data.flowId);
  await post('start', { ...creds, flowId: fid3, captchaCode: mock.passwordFlows.get(fid3)!.code });
  const cancelled = await post('cancel', { flowId: fid3 });
  assert.equal(cancelled.status, 200);
  const afterCancel = await router.handleFetch(`/demo/micloudbackup/api/accounts/login-password/twofa-status?flowId=${fid3}`);
  assert.equal(afterCancel.status, 404);
});

test('MiCloudBackup rebuild immediately creates a queued task, reports progress, and preserves conflict choices', async () => {
  const router = new DemoBackendRouter();
  const base = '/demo/micloudbackup/api/';
  const task = {
    accountId: 'mi_demo_main', name: '原位重建', taskType: 'gallery', selectedAlbumIds: ['1'],
    targetDir: '/nas/pool0/u10001/data/原位重建演示目录', enabled: true, schedule: '1h',
  };
  const post = (path: string, body: unknown) => router.handleFetch(base + path, {
    method: 'POST', bodyText: JSON.stringify(body),
  });
  const state = async () => (await router.handleFetch(base + 'tasks')).json();
  const failed = async (id: string) => (await router.handleFetch(base + 'tasks/failed?taskId=' + id)).json();
  const initialCount = (await state()).tasks.length;
  const ordinary = await post('tasks/save', { ...task, allowRebuild: true });
  assert.equal(ordinary.status, 409);
  assert.equal((await ordinary.json()).errorCode, 'TASK_DIR_NOT_EMPTY');

  const started = await post('tasks/rebuild/start', task);
  assert.equal(started.status, 200);
  const { taskId, mode, queued, task: created } = await started.json();
  assert.equal(mode, 'rebuild_sync');
  assert.equal(queued, true);
  assert.equal(created.rebuildPending, true);
  assert.equal(created.runtimeState, 'queued');
  assert.equal(created.enabled, true);
  assert.equal(created.schedule, '1h');
  assert.equal((await post('tasks/save', { ...task, name: '目录冲突', targetDir: task.targetDir + '/新目录' })).status, 409);
  assert.equal((await post('tasks/rebuild/start', task)).status, 409);

  const first = await state();
  assert.equal(first.tasks.length, initialCount + 1);
  assert.equal(first.queue.activeTaskId, taskId);
  const running = first.tasks.find((item: { id: string }) => item.id === taskId);
  assert.equal(running.runtimeState, 'running');
  assert.ok(running.progress.processed > 0);
  const localOnlyProgress = (await state()).tasks.find((item: { id: string }) => item.id === taskId).progress;
  assert.equal(localOnlyProgress.phase, 'local_only');
  assert.equal(localOnlyProgress.percent, null);
  const finished = (await state()).tasks.find((item: { id: string }) => item.id === taskId);
  assert.equal(finished.rebuildPending, false);
  assert.equal(finished.syncedCount, 2);
  assert.equal(finished.failedCount, 3);
  assert.equal(finished.lastRunStatus, 'partial');

  const rows = (await failed(taskId)).items as Array<{ itemId: string; errorCode: string; isRebuildConflict?: boolean }>;
  assert.ok(rows.every(row => row.isRebuildConflict));
  assert.deepEqual(rows.map(item => item.errorCode), ['REBUILD_CONFLICT', 'REBUILD_UNKNOWN_DIGEST', 'REBUILD_TYPE_CONFLICT']);
  const runs = (await (await router.handleFetch(base + 'runs?taskId=' + taskId)).json()).runs;
  const run = runs.find((item: { triggerType: string }) => item.triggerType === 'rebuild');
  assert.ok(run.localOnlyReportPath.startsWith(task.targetDir + '/_history/rebuild-local-only-'));
  const reportUrl = base + 'tasks/rebuild-report?taskId=' + taskId + '&runId=' + run.runId;
  const report = await router.handleFetch(reportUrl);
  assert.match(report.headers.get('Content-Disposition') ?? '', /^attachment;/);
  assert.equal(await report.text(), task.targetDir + '/演示目录/本地独有.txt\n');
  assert.equal((await router.handleFetch(base + 'tasks/rebuild-report?taskId=task_demo_1&runId=' + run.runId)).status, 404);
  const hasReportNotice = async () => (await (await router.handleFetch('/api/notifications')).json())
    .notifications.some((item: { detail?: string }) => item.detail?.includes(run.localOnlyReportPath));
  assert.ok(await hasReportNotice());

  // A later successful run does not erase older conflicts or count them as new failures.
  assert.equal((await post('tasks/run', { taskId })).status, 200);
  const latest = (await (await router.handleFetch(base + 'runs?taskId=' + taskId)).json()).runs[0];
  assert.equal(latest.status, 'succeeded');
  assert.equal(latest.failedCount, 0);
  const pending = (await state()).tasks.find((item: { id: string }) => item.id === taskId);
  assert.equal(pending.failedCount, rows.length);
  assert.equal(pending.lastRunStatus, latest.status);

  // Choosing cloud for an item with no reliable digest must not remove it;
  // default + per-item override supports mixed decisions.
  assert.equal((await post('tasks/resolve-conflicts', { taskId, defaultAction: 'keep_cloud' })).status, 400);
  assert.equal((await post('tasks/retry-failed', { taskId })).status, 200);
  assert.equal((await (await post('tasks/clear-failed', { taskId })).json()).cleared, 0);
  assert.equal((await failed(taskId)).items.length, 3);
  const resolve = await post('tasks/resolve-conflicts', { taskId, defaultAction: 'keep_local',
    actions: [{ itemId: rows[0].itemId, action: 'keep_both' }] });
  assert.equal(resolve.status, 200);
  assert.equal((await resolve.json()).mode, 'resolve_conflicts');
  const duplicate = await (await post('tasks/resolve-conflicts', { taskId, defaultAction: 'keep_local' })).json();
  assert.equal(duplicate.queued, false);
  assert.equal(duplicate.alreadyQueued, true);
  for (let i = 0; i < 3; i++) await state();
  assert.equal((await failed(taskId)).items.length, 0);
  assert.equal((await post('tasks/run', { taskId })).status, 200);
  assert.equal((await failed(taskId)).items.length, 0);
  await post('tasks/delete', { taskId });
  assert.equal(await hasReportNotice(), false);
  assert.equal((await router.handleFetch(reportUrl)).status, 404);
  const recent = (await (await router.handleFetch(base + 'state')).json()).recentRuns;
  assert.ok(recent.length > 0);
  assert.ok(recent.every((item: { taskId: string }) => item.taskId !== taskId));
});

test('MiCloudBackup deleting an account clears rebuild and verification records even when retaining tasks', async () => {
  for (const deleteTasks of [true, false]) {
    const router = new DemoBackendRouter();
    const base = '/demo/micloudbackup/api/';
    const post = (path: string, body: unknown) => router.handleFetch(base + path, { method: 'POST', bodyText: JSON.stringify(body) });
    const { taskId } = await (await post('tasks/rebuild/start', {
      accountId: 'mi_demo_main', name: '重建', taskType: 'drive', driveScope: 'all',
      targetDir: '/nas/pool0/u10001/data/原位重建演示目录',
    })).json();
    for (let i = 0; i < 3; i++) await router.handleFetch(base + 'tasks');
    const state = async () => (await (await router.handleFetch(base + 'state')).json());
    const run = (await state()).recentRuns.find((item: { taskId: string }) => item.taskId === taskId);
    const reportUrl = base + 'tasks/rebuild-report?taskId=' + taskId + '&runId=' + run.runId;
    assert.equal((await router.handleFetch(reportUrl)).status, 200);
    assert.equal((await post('tasks/verify', { taskId })).status, 200);
    const verifyUrl = base + 'tasks/verify-report?taskId=' + taskId;
    assert.ok((await (await router.handleFetch(verifyUrl)).json()).report);
    assert.equal((await post('accounts/delete', { accountId: 'mi_demo_main', deleteTasks })).status, 200);
    const after = await state();
    assert.equal(after.recentRuns.length, 0);
    assert.equal((await router.handleFetch(reportUrl)).status, 404);
    assert.equal((await (await router.handleFetch(verifyUrl)).json()).report, null);
    const task = after.tasks.find((item: { id: string }) => item.id === taskId);
    if (deleteTasks) {
      assert.equal(task, undefined);
    } else {
      assert.equal(task.enabled, false);
      assert.equal(task.syncedCount, 0);
      assert.equal(task.failedCount, 0);
      assert.equal(task.lastVerifySummary, null);
      assert.deepEqual((await (await router.handleFetch(base + 'tasks/failed?taskId=' + taskId)).json()).items, []);
    }
  }
});

test('MiCloudBackup cancelled rebuild remains a reserved task and ordinary Run can resume it', async () => {
  const router = new DemoBackendRouter();
  const base = '/demo/micloudbackup/api/';
  const post = (path: string, body: unknown) => router.handleFetch(base + path, { method: 'POST', bodyText: JSON.stringify(body) });
  const task = { accountId: 'mi_demo_main', name: '重建', taskType: 'drive',
    targetDir: '/nas/pool0/u10001/data/原位重建演示目录', driveScope: 'all' };
  const { taskId } = await (await post('tasks/rebuild/start', task)).json();
  await router.handleFetch(base + 'tasks');
  assert.equal((await post('tasks/stop', { taskId })).status, 200);
  const stopped = (await (await router.handleFetch(base + 'tasks')).json()).tasks.find((item: { id: string }) => item.id === taskId);
  assert.equal(stopped.runtimeState, 'idle');
  assert.equal(stopped.rebuildPending, true);
  assert.equal((await post('tasks/rebuild/start', task)).status, 409);
  for (const change of [
    { targetDir: '/nas/pool0/u10001/data/其他空目录' },
    { driveSyncMode: 'append_only' },
  ]) {
    const rejected = await post('tasks/save', { ...task, ...change, id: taskId });
    assert.equal(rejected.status, 409);
    assert.equal((await rejected.json()).errorCode, 'REBUILD_PENDING');
  }
  const renamed = await post('tasks/save', { ...task, id: taskId, name: '重命名任务' });
  assert.equal(renamed.status, 200);
  assert.equal((await renamed.json()).task.rebuildPending, true);
  assert.equal((await (await post('tasks/run', { taskId })).json()).mode, 'rebuild_sync');
  for (let i = 0; i < 3; i++) await router.handleFetch(base + 'tasks');
  const complete = (await (await router.handleFetch(base + 'tasks')).json()).tasks.find((item: { id: string }) => item.id === taskId);
  assert.equal(complete.rebuildPending, false);
});

test('MiCloudBackup structured and private-root rebuilds preserve ordinary directory checks and report both roots', async () => {
  const router = new DemoBackendRouter();
  const base = '/demo/micloudbackup/api/';
  const post = (path: string, body: unknown) => router.handleFetch(base + path, { method: 'POST', bodyText: JSON.stringify(body) });
  const parent = '/nas/pool0/u10001/data';
  const config = { accountId: 'mi_demo_main', name: '已有笔记', targetDir: parent + '/新的笔记',
    taskType: 'note', includePrivateNotes: true, privateNotesConfirmed: true,
    privateFolderName: '原位重建演示目录', privateParentPath: parent, privateHideDot: false };
  const normal = await post('tasks/save', config);
  assert.equal((await normal.json()).errorCode, 'TASK_DIR_NOT_EMPTY');
  assert.equal((await post('tasks/rebuild/start', { ...config, privateNotesConfirmed: false })).status, 400);
  assert.equal((await post('tasks/rebuild/start', { ...config, includePrivateNotes: false })).status, 409);
  const { taskId, privateEffectivePath } = await (await post('tasks/rebuild/start', config)).json();
  assert.ok(taskId);
  for (let i = 0; i < 3; i++) await router.handleFetch(base + 'tasks');
  const runs = (await (await router.handleFetch(base + 'runs?taskId=' + taskId)).json()).runs;
  const report = await router.handleFetch(base + 'tasks/rebuild-report?taskId=' + taskId + '&runId=' + runs[0].runId);
  assert.deepEqual((await report.text()).trimEnd().split('\n'), [config.targetDir + '/演示目录/本地独有.txt', privateEffectivePath + '/演示目录/本地独有.txt']);
  await post('tasks/delete', { taskId });
  for (const taskType of ['contact', 'sms', 'calllog', 'recorder']) {
    const next = await post('tasks/rebuild/start', { name: '已有记录', taskType, accountId: 'mi_demo_main',
      targetDir: parent + '/原位重建演示目录' });
    assert.equal(next.status, 200, taskType);
    const { taskId: id } = await next.json();
    await post('tasks/delete', { taskId: id });
  }
});

test('MiCloudBackup rebuild with no local-only items generates no report', async () => {
  const router = new DemoBackendRouter();
  const { MiCloudBackupMock } = await import('../src/mocks/micloudBackupMock');
  router.plugins.micloudbackup = new MiCloudBackupMock(undefined, [{ relPath: '一致.txt', status: 'identical' }]);
  const base = '/demo/micloudbackup/api/';
  const result = await router.handleFetch(base + 'tasks/rebuild/start', { method: 'POST', bodyText: JSON.stringify({
    accountId: 'mi_demo_main', name: '仅一致文件', taskType: 'drive', targetDir: '/nas/pool0/u10001/data/原位重建演示目录',
  }) });
  const { taskId } = await result.json();
  for (let i = 0; i < 3; i++) await router.handleFetch(base + 'tasks');
  const runs = (await (await router.handleFetch(base + 'runs?taskId=' + taskId)).json()).runs;
  assert.equal(runs[0].localOnlyReportPath, null);
  assert.equal((await router.handleFetch(base + 'tasks/rebuild-report?taskId=' + taskId + '&runId=' + runs[0].runId)).status, 404);
});


test('MiCloudBackup failure pages expose all conflict IDs and allow a default plus an exception on the last page', async () => {
  const router = new DemoBackendRouter();
  const { MiCloudBackupMock } = await import('../src/mocks/micloudBackupMock');
  router.plugins.micloudbackup = new MiCloudBackupMock(undefined, Array.from({ length: 201 }, (_, i) => ({
    relPath: `示例/文件-${i}.txt`, status: 'different', allowedDecisions: ['keep_cloud', 'keep_local', 'keep_both'],
  })));
  const base = '/demo/micloudbackup/api/';
  const result = await router.handleFetch(base + 'tasks/rebuild/start', { method: 'POST', bodyText: JSON.stringify({
    accountId: 'mi_demo_main', name: '多页冲突', taskType: 'drive', targetDir: '/nas/pool0/u10001/data/原位重建演示目录',
  }) });
  const { taskId } = await result.json();
  for (let i = 0; i < 3; i++) await router.handleFetch(base + 'tasks');
  const url = base + 'tasks/failed?taskId=' + taskId;
  const first = await (await router.handleFetch(url)).json();
  const last = await (await router.handleFetch(url + '&offset=' + first.nextOffset)).json();
  assert.deepEqual([first.offset, first.nextOffset, first.items.length, first.conflictCount], [0, 200, 200, 201]);
  assert.deepEqual([last.offset, last.nextOffset, last.items.length, last.conflictCount], [200, null, 1, 201]);
  assert.equal(new Set([...first.items, ...last.items].map((item: { itemId: string }) => item.itemId)).size, 201);
  assert.equal((await router.handleFetch(url + '&offset=-1')).status, 400);
  const resolved = await router.handleFetch(base + 'tasks/resolve-conflicts', {
    method: 'POST', bodyText: JSON.stringify({ taskId, defaultAction: 'keep_local', actions: [{ itemId: last.items[0].itemId, action: 'keep_both' }] }),
  });
  assert.equal(resolved.status, 200);
  for (let i = 0; i < 3; i++) await router.handleFetch(base + 'tasks');
  const run = (await (await router.handleFetch(base + 'runs?taskId=' + taskId)).json()).runs[0];
  assert.equal(run.downloadedCount, 1);
  assert.equal(run.skippedCount, 200);
  assert.equal((await (await router.handleFetch(url)).json()).conflictCount, 0);
});

test('MiCloudBackup clear-failed clears ordinary failed items while preserving historical run summary', async () => {
  const router = new DemoBackendRouter();
  const base = '/demo/micloudbackup/api/';
  const beforeState = await (await router.handleFetch(base + 'state')).json();
  const beforeTask1 = beforeState.tasks.find((t: { id: string }) => t.id === 'task_demo_1');
  assert.ok(beforeTask1);
  const originalLastRunStatus = beforeTask1.lastRunStatus;
  const originalLastRunMessage = beforeTask1.lastRunMessage;

  const beforeFailed = await (await router.handleFetch(base + 'tasks/failed?taskId=task_demo_1')).json();
  assert.equal(beforeFailed.items.length, 1);
  assert.equal(beforeFailed.items[0].errorCode, 'BLOCK_DOWNLOAD_FAILED');

  const clearResp = await (
    await router.handleFetch(base + 'tasks/clear-failed', {
      method: 'POST',
      bodyText: JSON.stringify({ taskId: 'task_demo_1' }),
    })
  ).json();
  assert.equal(clearResp.ok, true);
  assert.equal(clearResp.cleared, 1);

  const afterFailed = await (await router.handleFetch(base + 'tasks/failed?taskId=task_demo_1')).json();
  assert.equal(afterFailed.items.length, 0);

  const stateResp = await (await router.handleFetch(base + 'state')).json();
  const task1 = stateResp.tasks.find((t: { id: string }) => t.id === 'task_demo_1');
  assert.ok(task1);
  assert.equal(task1.failedCount, 0);
  assert.equal(task1.lastRunStatus, originalLastRunStatus);
  assert.equal(task1.lastRunMessage, originalLastRunMessage);
});

test('CloudSync demo supports in-place task update, filters, throttling, bidirectional direction, and paginated history', async () => {
  const router = new DemoBackendRouter();
  for (const pluginId of ['115sync', 'aliyundrivesync'] as const) {
    const base = `/demo/${pluginId}/api/`;
    const status = await (await router.handleFetch(base + 'status')).json();
    assert.equal(status.ok, true);
    assert.ok(status.tasks.length >= 2);
    const target = status.tasks[0];

    // Paginated history
    const histRes = await router.handleFetch(`${base}tasks/history?taskId=${encodeURIComponent(target.id)}&page=1&pageSize=2`);
    assert.equal(histRes.status, 200);
    const hist = await histRes.json();
    assert.equal(hist.ok, true);
    assert.equal(hist.entries.length, 2);
    assert.ok(hist.total >= 3);
    assert.ok(hist.totalPages >= 2);
    assert.equal(hist.hasMore, true);
    assert.equal(typeof hist.entries[0].timestamp, 'number');
    assert.ok(hist.entries[0].timestamp > 1_700_000_000);

    // Non-structural update preserves completion state
    const upd1 = await (
      await router.handleFetch(base + 'tasks/update', {
        method: 'POST',
        bodyText: JSON.stringify({
          taskId: target.id,
          name: `${target.name}（已编辑）`,
          uploadLimitKbps: 512,
          downloadLimitKbps: 1024,
          filters: { excludeGlobs: ['*.tmp'], excludeExtensions: ['.log'], maxFileSizeBytes: 1048576 },
        }),
      })
    ).json();
    assert.equal(upd1.ok, true);
    assert.equal(upd1.task.percent, target.percent);
    assert.equal(upd1.task.uploadLimitKbps, 512);
    assert.equal(upd1.task.downloadLimitKbps, 1024);

    // Structural update (changing direction) resets progress
    const upd2 = await (
      await router.handleFetch(base + 'tasks/update', {
        method: 'POST',
        bodyText: JSON.stringify({
          taskId: target.id,
          direction: 'upload',
        }),
      })
    ).json();
    assert.equal(upd2.ok, true);
    assert.equal(upd2.task.direction, 'upload');
    assert.equal(upd2.task.percent, 0);
  }
});

test('NVR demo mock supports ONVIF LAN discovery, bounded RFC1918 range validation, and Profile S resolution', async () => {
  const router = new DemoBackendRouter();
  const base = '/demo/nvr/api/cameras/';

  // LAN auto-discovery marks already-added camera 192.168.31.120.
  const lanRes = await router.handleFetch(base + 'discover', {
    method: 'POST',
    bodyText: JSON.stringify({ mode: 'lan' }),
  });
  assert.equal(lanRes.status, 200);
  const lanData = await lanRes.json();
  assert.equal(lanData.ok, true);
  assert.ok(Array.isArray(lanData.devices) && lanData.devices.length >= 2);
  const existingCam = lanData.devices.find((d: { ip: string }) => d.ip === '192.168.31.120');
  const newCam = lanData.devices.find((d: { ip: string }) => d.ip === '192.168.31.126');
  assert.equal(existingCam?.alreadyAdded, true);
  assert.equal(newCam?.alreadyAdded, false);

  // Invalid, public, loopback, and oversized IP ranges return 400 or 403.
  assert.equal(
    (await router.handleFetch(base + 'discover', { method: 'POST', bodyText: JSON.stringify({ mode: 'range', ipRange: '8.8.8.0/28' }) })).status,
    403,
  );
  assert.equal(
    (await router.handleFetch(base + 'discover', { method: 'POST', bodyText: JSON.stringify({ mode: 'range', ipRange: '127.0.0.1-127.0.0.5' }) })).status,
    403,
  );
  assert.equal(
    (await router.handleFetch(base + 'discover', { method: 'POST', bodyText: JSON.stringify({ mode: 'range', ipRange: '192.168.0.0/22' }) })).status,
    400,
  );

  // Valid RFC1918 range succeeds.
  const rangeRes = await router.handleFetch(base + 'discover', {
    method: 'POST',
    bodyText: JSON.stringify({ mode: 'range', ipRange: '192.168.31.120-130' }),
  });
  assert.equal(rangeRes.status, 200);
  assert.equal((await rangeRes.json()).scannedHosts, 11);

  // Auth failure returns 401 ONVIF_AUTH_FAILED.
  const authFailRes = await router.handleFetch(base + 'onvif-resolve', {
    method: 'POST',
    bodyText: JSON.stringify({ xaddr: newCam.xaddr, username: 'admin', password: 'wrong' }),
  });
  assert.equal(authFailRes.status, 401);
  assert.equal((await authFailRes.json()).errorCode, 'ONVIF_AUTH_FAILED');

  // Valid resolve returns clean main and sub RTSP URLs.
  const resolveRes = await router.handleFetch(base + 'onvif-resolve', {
    method: 'POST',
    bodyText: JSON.stringify({ xaddr: newCam.xaddr, username: 'admin', password: 'secret' }),
  });
  assert.equal(resolveRes.status, 200);
  const resolved = await resolveRes.json();
  assert.equal(resolved.mainUrl, 'rtsp://192.168.31.126:554/stream1');
  assert.equal(resolved.subUrl, 'rtsp://192.168.31.126:554/stream2');
});

test('NVR demo mock supports alerts/webhook validation, maxArchiveGb, per-camera retentionDays, and motionEvents', async () => {
  const router = new DemoBackendRouter();
  const base = '/demo/nvr/api/';

  // Initial state includes alerts config (fault-only defaults), maxArchiveGb, and cam-living retentionDays.
  const stateResp = await (await router.handleFetch(base + 'state')).json();
  assert.equal(stateResp.ok, true);
  assert.equal(stateResp.storage.maxArchiveGb, 500);
  assert.equal(stateResp.alerts.enabled, true);
  assert.equal(stateResp.alerts.engineExit, true);
  assert.equal(stateResp.alerts.cameraOffline, true);
  assert.equal(stateResp.alerts.motionDetected, false);
  assert.equal(stateResp.alerts.storageQuota, false);
  const living = stateResp.cameras.find((c: { id: string }) => c.id === 'cam-living');
  assert.equal(living.retentionDays, 14);

  // Webhook validation rejects loopback and cloud metadata URLs.
  const badLoopback = await router.handleFetch(base + 'alerts/config', {
    method: 'POST',
    bodyText: JSON.stringify({ enabled: true, webhookUrl: 'http://127.0.0.1:8080/hook' }),
  });
  assert.equal(badLoopback.status, 400);

  const badMeta = await router.handleFetch(base + 'alerts/config', {
    method: 'POST',
    bodyText: JSON.stringify({ enabled: true, webhookUrl: 'http://169.254.169.254/latest/meta-data/' }),
  });
  assert.equal(badMeta.status, 400);

  // Valid HTTPS webhook and cooldown persist.
  const goodAlerts = await router.handleFetch(base + 'alerts/config', {
    method: 'POST',
    bodyText: JSON.stringify({
      enabled: true,
      engineExit: true,
      cameraOffline: true,
      motionDetected: true,
      storageQuota: true,
      cooldownMinutes: 10,
      webhookUrl: 'https://hooks.example.com/nvr',
    }),
  });
  assert.equal(goodAlerts.status, 200);
  const goodBody = await goodAlerts.json();
  assert.equal(goodBody.alerts.webhookUrl, 'https://hooks.example.com/nvr');
  assert.equal(goodBody.alerts.cooldownMinutes, 10);

  // Storage config updates maxArchiveGb.
  const storageResp = await (
    await router.handleFetch(base + 'storage/config', {
      method: 'POST',
      bodyText: JSON.stringify({
        recordingDir: stateResp.storage.recordingDir,
        retentionDays: 21,
        diskThresholdPercent: 85,
        maxArchiveGb: 300,
      }),
    })
  ).json();
  assert.equal(storageResp.storage.maxArchiveGb, 300);

  // Coverage returns motionEvents for motion-mode camera cam-living.
  const covResp = await (
    await router.handleFetch(
      `${base}recordings/coverage?cameraId=cam-living&from=2020-01-01T00:00:00Z&to=2030-01-01T00:00:00Z`,
    )
  ).json();
  assert.ok(Array.isArray(covResp.coverage) && covResp.coverage.length > 0);
  assert.ok(Array.isArray(covResp.motionEvents) && covResp.motionEvents.length > 0);
});
