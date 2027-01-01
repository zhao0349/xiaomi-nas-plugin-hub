import test from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { PluginCard, signatureToastTones } from '../components/PluginCard.tsx';
import { OfficialAppsMonitor } from '../components/OfficialAppsMonitor.tsx';
import {
  buildPluginMetadataRows,
  buildPluginMutationPayload,
  derivePluginCardModel,
  executePluginInfoRefresh,
  executePluginServiceControl,
  filterCatalogPackages,
  formatCleanDataSuccessToast,
  formatHubOperationSuccessToast,
  formatInstalledTime,
  formatOfficialAppStatus,
  formatStorageBytes,
  formatUninstallSuccessToast,
  getResidualCleanOptions,
  getUninstallCleanOptions,
  normalizeServiceStatus,
  partitionOfficialApps,
  type CatalogPackage,
  type PluginInfoDetail,
} from './pluginCardState';

const samplePackages: CatalogPackage[] = [
  {
    id: 'devicemanager',
    name: '设备管家',
    version: '1.0.0-hub.4',
    installedVersion: '1.0.0-hub.4',
    category: 'monitoring',
    categoryLabel: '系统监控',
    status: 'installed',
    statusLabel: '已安装',
    managed: true,
    port: 18080,
    summary: 'CPU、内存、传感器温度、SMART 休眠保护与 UPS 策略管理',
    icon: 'icons/devicemanager.png',
    entryUrl: '/plugin/10001/pluginhub/apps/devicemanager/index.html#/',
  },
  {
    id: 'dockerctl',
    name: 'Docker 控制台',
    version: '1.0.0-hub.1',
    installedVersion: '0.9.0-hub.1',
    category: 'container',
    categoryLabel: '容器管理',
    status: 'update_available',
    statusLabel: '可升级',
    managed: true,
    port: 9302,
    summary: '容器、镜像、Compose 与存储卷管理',
    icon: 'icons/dockerctl.png',
    entryUrl: '/plugin/10001/dockerctl/',
  },
  {
    id: 'pcbackup',
    name: 'PC 备份',
    version: '1.6.4-hub.1',
    installedVersion: '2.0.0',
    category: 'backup',
    categoryLabel: '备份同步',
    status: 'installed',
    statusLabel: '已安装',
    managed: true,
    port: 9303,
    summary: '将电脑目录增量备份到 NAS',
    icon: 'icons/pcbackup.png',
    entryUrl: '/plugin/10001/pcbackup/',
  },
  {
    id: 'webdav',
    name: 'WebDAV 文件桥',
    version: '0.2.0-hub.1',
    installedVersion: '0.1.9',
    category: 'files',
    categoryLabel: '文件共享',
    status: 'external',
    statusLabel: '外部安装',
    managed: false,
    port: 18120,
    summary: '双向加密 WebDAV 文件共享与定时同步备份',
    icon: 'icons/webdav.png',
    entryUrl: '/plugin/10001/webdav/',
  },
  {
    id: 'motrix',
    name: 'Motrix 全能下载',
    version: '0.3.30-hub.1',
    installedVersion: null,
    category: 'download',
    categoryLabel: '下载工具',
    status: 'not_installed',
    statusLabel: '未安装',
    managed: false,
    port: 8080,
    summary: 'HTTP / BT / 磁力链接多协议高速下载器',
    icon: 'icons/motrix.png',
    entryUrl: null,
  },
];

test('derivePluginCardModel binds upgrade button to version row and keeps 2 buttons in footer for update_available', () => {
  const vm = derivePluginCardModel(samplePackages[1]);
  assert.equal(vm.badgeTone, 'warn');
  assert.equal(vm.versionInlineAction.kind, 'upgrade');
  assert.equal(vm.footer.layout, 'managed-active');
  if (vm.footer.layout === 'managed-active') {
    assert.equal(vm.footer.openLabel, '打开插件');
    assert.equal(vm.footer.moreMenuLabel, '更多操作');
    assert.equal(vm.footer.uninstallLabel, '卸载');
    assert.equal(vm.footer.canOpen, true);
  }
});

test('derivePluginCardModel renders external package as standby read-only without install or uninstall actions', () => {
  const vm = derivePluginCardModel(samplePackages[3]);
  assert.equal(vm.badgeTone, 'standby');
  assert.equal(vm.versionInlineAction.kind, 'none');
  assert.equal(vm.footer.layout, 'external-readonly');
  if (vm.footer.layout === 'external-readonly') {
    assert.equal(vm.footer.openLabel, '打开插件');
    assert.match(vm.footer.readonlyNotice, /由外部渠道安装/);
  }

  const lanExternalVm = derivePluginCardModel({
    ...samplePackages[3],
    entryUrl: null,
  });
  assert.equal(lanExternalVm.badgeTone, 'standby');
  assert.equal(lanExternalVm.footer.layout, 'external-readonly');
  if (lanExternalVm.footer.layout === 'external-readonly') {
    assert.equal(lanExternalVm.footer.openLabel, null);
    assert.match(lanExternalVm.footer.readonlyNotice, /由外部渠道安装/);
  }
});

test('derivePluginCardModel renders entry_missing statusLabel dynamically and gates redeploy by catalog availability', () => {
  const missingDeployVm = derivePluginCardModel({
    id: '115sync',
    name: '115 云备份',
    version: '0.1.8',
    installedVersion: '0.1.8',
    category: 'backup',
    categoryLabel: '备份同步',
    status: 'entry_missing',
    statusLabel: '部署文件缺失',
    managed: true,
    port: 18115,
    summary: '115 云备份',
    icon: 'icons/115sync.png',
    entryUrl: null,
    marketPackageAvailable: true,
  });
  assert.equal(missingDeployVm.badgeLabel, '部署文件缺失');
  assert.equal(missingDeployVm.badgeTone, 'warn');
  assert.match(missingDeployVm.versionLineText, /部署文件缺失/);
  assert.deepEqual(missingDeployVm.versionInlineAction, {
    kind: 'redeploy',
    label: '修复部署',
    targetVersion: '0.1.8',
  });
  assert.equal(missingDeployVm.footer.layout, 'managed-active');
  if (missingDeployVm.footer.layout === 'managed-active') {
    assert.equal(missingDeployVm.footer.canOpen, false);
    assert.equal(missingDeployVm.footer.openLabel, '入口不可用');
  }

  const unavailableVm = derivePluginCardModel({
    id: 'custom',
    name: '手动插件',
    version: '1.0.0',
    installedVersion: '1.0.0',
    category: 'files',
    categoryLabel: '文件共享',
    status: 'entry_missing',
    statusLabel: '客户端入口已移除',
    managed: true,
    port: 18999,
    summary: '手动插件',
    icon: 'icons/custom.png',
    entryUrl: null,
    marketPackageAvailable: false,
  });
  assert.equal(unavailableVm.badgeLabel, '客户端入口已移除');
  assert.deepEqual(unavailableVm.versionInlineAction, { kind: 'none' });
});

test('newer installed versions remain manageable without an in-place downgrade', () => {
  const newerVm = derivePluginCardModel(samplePackages[2]);
  assert.equal(newerVm.versionInlineAction.kind, 'none');
  assert.equal(newerVm.footer.layout, 'managed-active');

  const notInstalledVm = derivePluginCardModel(samplePackages[4]);
  assert.equal(notInstalledVm.footer.layout, 'not-installed');
  if (notInstalledVm.footer.layout === 'not-installed') {
    assert.equal(notInstalledVm.footer.canInstall, true);
    assert.equal(notInstalledVm.footer.canCleanData, false);
  }
  assert.equal(notInstalledVm.badgeTone, 'neutral');
});

test('filterCatalogPackages filters by category and search query across name, id, summary, and port', () => {
  assert.equal(filterCatalogPackages(samplePackages, 'all', '').length, 5);
  assert.deepEqual(
    filterCatalogPackages(samplePackages, 'backup', '').map((p) => p.id),
    ['pcbackup'],
  );
  assert.deepEqual(
    filterCatalogPackages(samplePackages, 'all', '18120').map((p) => p.id),
    ['webdav'],
  );
  assert.deepEqual(
    filterCatalogPackages(samplePackages, 'all', 'ups').map((p) => p.id),
    ['devicemanager'],
  );
});

test('getUninstallCleanOptions exposes two clean tiers only where applicable', () => {
  const dmOptions = getUninstallCleanOptions('devicemanager');
  assert.deepEqual(
    dmOptions.map((o) => o.mode),
    ['none', 'config'],
  );
  assert.match(dmOptions[1].description, /xiaomi-device-manager\/state/);

  const motrixOptions = getUninstallCleanOptions('motrix');
  assert.deepEqual(
    motrixOptions.map((o) => o.mode),
    ['none', 'config'],
  );
  assert.match(motrixOptions[1].description, /\/data\/plugin\/motrix\/engine-config/);

  const dockerOptions = getUninstallCleanOptions('dockerctl');
  assert.deepEqual(
    dockerOptions.map((o) => o.mode),
    ['none', 'config', 'all'],
  );
  assert.match(dockerOptions[2].description, /dockerctl\/compose/);
  assert.match(dockerOptions[2].description, /dockerctl\/bin/);
});

test('buildPluginMutationPayload and formatUninstallSuccessToast reflect cleanMode', () => {
  assert.deepEqual(buildPluginMutationPayload('dockerctl', 'none'), { id: 'dockerctl' });
  assert.deepEqual(buildPluginMutationPayload('dockerctl', 'config'), {
    id: 'dockerctl',
    cleanMode: 'config',
    confirmClean: true,
  });
  assert.deepEqual(buildPluginMutationPayload('dockerctl', 'all'), {
    id: 'dockerctl',
    cleanMode: 'all',
    confirmClean: true,
  });
  assert.match(formatUninstallSuccessToast('Docker 控制台', 'none'), /用户数据与持久状态已保留/);
  assert.match(formatUninstallSuccessToast('Docker 控制台', 'config'), /清理配置与运行状态/);
  assert.match(formatUninstallSuccessToast('Docker 控制台', 'all'), /彻底卸载并清理受管目录/);
  assert.equal(
    formatHubOperationSuccessToast(
      { kind: 'plugin_uninstall', target: 'dockerctl', title: '卸载插件 dockerctl' },
      { pluginName: 'Docker 容器管理', cleanMode: 'config' },
    ),
    formatUninstallSuccessToast('Docker 容器管理', 'config'),
  );
  assert.equal(
    formatHubOperationSuccessToast(
      {
        kind: 'plugin_uninstall',
        target: 'dockerctl',
        title: '卸载插件 dockerctl',
        detail: '停止服务并彻底清理受管目录',
      },
      { pluginName: 'Docker 容器管理' },
    ),
    formatUninstallSuccessToast('Docker 容器管理', 'all'),
  );
  assert.equal(
    formatHubOperationSuccessToast(
      {
        kind: 'plugin_uninstall',
        target: 'devicemanager',
        title: '卸载插件 devicemanager',
        detail: '停止服务并卸载插件（保留用户数据）',
      },
      { pluginName: '设备管家' },
    ),
    formatUninstallSuccessToast('设备管家', 'none'),
  );
  assert.equal(
    formatHubOperationSuccessToast(
      { kind: 'plugin_install', target: 'devicemanager', title: '安装 / 更新插件 devicemanager' },
      { pluginName: '设备管家' },
    ),
    '设备管家 已部署完成',
  );
  assert.equal(
    formatHubOperationSuccessToast({
      kind: 'plugin_clear_cache',
      target: 'dockerctl',
      title: '清理插件缓存 dockerctl',
    }),
    '清理插件缓存 dockerctl 已完成',
  );
  assert.equal(formatStorageBytes(0), '0 B');
  assert.equal(formatStorageBytes(512), '512 B');
  assert.equal(formatStorageBytes(2048), '2.0 KB');
  assert.equal(formatStorageBytes(1048576), '1.0 MB');
  assert.equal(formatInstalledTime(null), '未记录');
  assert.notEqual(formatInstalledTime(1700000000), '未记录');
});

test('partitionOfficialApps hides uninstalled optional apps, splits system vs other normal apps, and renders Other Apps Monitor', () => {
  const sampleApps = [
    { id: 'xunlei', name: '迅雷下载', status: 'running', healthy: true, installed: true, version: '3.18.2', system: false },
    { id: 'mi_photos', name: '小米相册', status: 'running', healthy: true, installed: true, version: '3.2.1', system: true },
    { id: 'baidunetdisk', name: '百度网盘', status: 'stopped', healthy: false, installed: true, version: '2.4.0', system: false },
    { id: 'opt1', name: '未装应用A', status: 'not_installed', installed: true },
    { id: 'opt2', name: '未装应用B', status: 'running', installed: false },
    { id: 'legacy_ok', name: '内置工具', status: 'running' },
    { id: 'missing_stat', name: '缺失状态', status: '' },
  ];
  const res = partitionOfficialApps(sampleApps);

  assert.deepEqual(
    res.normalApps.map((a) => a.id),
    ['xunlei', 'mi_photos', 'legacy_ok'],
  );
  assert.deepEqual(
    res.officialNormalApps.map((a) => a.id),
    ['mi_photos'],
  );
  assert.deepEqual(
    res.otherNormalApps.map((a) => a.id),
    ['xunlei', 'legacy_ok'],
  );
  assert.deepEqual(
    res.abnormalApps.map((a) => a.id),
    ['baidunetdisk', 'missing_stat'],
  );
  assert.equal(formatOfficialAppStatus('running'), '运行中');
  assert.equal(formatOfficialAppStatus('stopped'), '已停止');
  assert.equal(formatOfficialAppStatus('disabled'), '已停用');
  assert.equal(formatOfficialAppStatus('error'), '运行异常');
  assert.equal(formatOfficialAppStatus(''), '状态未知');

  const markup = renderToStaticMarkup(React.createElement(OfficialAppsMonitor, { apps: sampleApps }));
  assert.ok(markup.includes('其他应用监测'));
  assert.ok(!markup.includes('包括官方内置的系统应用、官方应用市场安装的应用，以及其他任何不属于本项目管理、但在应用列表中注册的应用。'));
  assert.ok(markup.includes('异常：百度网盘'));
  assert.ok(markup.includes('+3'));
});

function renderCard(pkg: CatalogPackage) {
  return renderToStaticMarkup(
    React.createElement(PluginCard, {
      pkg,
      iconUrl: './catalog/icons/devicemanager.png',
      busyAction: null,
      onInstallOrUpdate: () => undefined,
      onCancelDownload: async () => undefined,
      onRequestUninstall: () => undefined,
      onToggleProjection: () => undefined,
      onOpenInfo: () => undefined,
      onOpenPlugin: () => undefined,
      onShowSignature: () => undefined,
    }),
  );
}

test('PluginCard renders pinned indicator as pin SVG below plugin icon instead of kicker pill', () => {
  const pinnedHtml = renderCard({ ...samplePackages[0], nativeProjected: true, nativeProjectionAvailable: true });
  assert.match(
    pinnedHtml,
    /<div class="hg-plugin-icon-col">[\s\S]*data-testid="hg-pinned-badge-devicemanager"[\s\S]*<svg[\s\S]*<\/div><div class="hg-plugin-head-meta">/,
  );
  assert.ok(!pinnedHtml.includes('原生入口已固定'));
  assert.ok(!/<div class="hg-plugin-kicker">[\s\S]*hg-pinned-badge-devicemanager/.test(pinnedHtml));
});

test('installed signature shields use the recorded signer and the corresponding publisher notice', () => {
  for (const [signatureStatus, notice] of [
    ['official', '已验签·来自原作者一方分发'],
    ['thirdParty', '三方签名·来自其他作者，原作者不对其做任何担保'],
    ['unsigned', '无签名·无法验证其来源与完整性，仅建议临时测试使用'],
  ] as const) {
    const card = renderCard({ ...samplePackages[0], signatureStatus, nativeProjected: true });
    assert.ok(card.includes(`data-signature="${signatureStatus}"`));
    assert.ok(card.includes(`title="${notice}"`));
    assert.ok(card.includes(`aria-label="${notice}"`));
  }
  assert.deepEqual(signatureToastTones, {
    official: 'success',
    thirdParty: 'warn',
    unsigned: 'error',
  });
  for (const pkg of [samplePackages[0], samplePackages[3], samplePackages[4]]) {
    assert.ok(!renderCard(pkg).includes('data-signature='));
  }
});

test('PluginCard and residual clean options handle uninstalled, retained-only, and two-tier cleanup states', () => {
  const retainedCard = renderCard({
    ...samplePackages[4],
    id: 'custom-note',
    name: '自定义便笺',
    marketPackageAvailable: false,
    retainedOnly: true,
    statusLabel: '已卸载 · 保留数据',
    residualData: {
      present: true,
      hasConfig: true,
      hasAllOnly: false,
      configPaths: ['/data/backup/plugins/custom-note/state'],
      extraAllPaths: [],
      storedDataVersion: 2,
      dataVersionExplicit: true,
      highestVersion: '1.2.0',
      requiredCleanModeForReset: 'config',
      isExternal: true,
    },
  });
  assert.ok(retainedCard.includes('仅保留本地数据'));
  assert.ok(retainedCard.includes('留存数据来源 1.2.0'));
  assert.ok(retainedCard.includes('hg-card-menu-trigger-custom-note'));

  const notInstalledNoResidual = renderCard(samplePackages[4]);
  assert.ok(notInstalledNoResidual.includes('hg-card-menu-trigger-motrix'));
  assert.ok(!notInstalledNoResidual.includes('hg-projection-toggle-motrix'));

  const marketKeepDataPkg: CatalogPackage = {
    ...samplePackages[4],
    marketPackageAvailable: true,
    retainedOnly: false,
    statusLabel: '未安装',
    residualData: {
      present: true,
      hasConfig: true,
      hasAllOnly: false,
      configPaths: ['/data/backup/plugins/motrix/state', '/data/plugin/motrix/engine-config'],
      extraAllPaths: [],
      storedDataVersion: 1,
      dataVersionExplicit: true,
      highestVersion: '0.3.30-hub.1',
      requiredCleanModeForReset: 'config',
      isExternal: false,
    },
  };
  const marketKeepDataVm = derivePluginCardModel(marketKeepDataPkg);
  assert.equal(marketKeepDataVm.footer.layout, 'not-installed');
  if (marketKeepDataVm.footer.layout === 'not-installed') {
    assert.equal(marketKeepDataVm.footer.canInstall, true);
    assert.equal(marketKeepDataVm.footer.canCleanData, true);
  }
  const marketKeepDataCard = renderCard(marketKeepDataPkg);
  assert.ok(marketKeepDataCard.includes('安装'));
  assert.ok(marketKeepDataCard.includes('hg-card-menu-trigger-motrix'));
  assert.ok(!marketKeepDataCard.includes('仅保留本地数据'));

  const dockerResidualOpts = getResidualCleanOptions('dockerctl', {
    present: true,
    hasConfig: false,
    hasAllOnly: true,
    configPaths: [],
    extraAllPaths: ['/data/backup/plugins/dockerctl/compose'],
    storedDataVersion: null,
    dataVersionExplicit: false,
    highestVersion: null,
    requiredCleanModeForReset: 'config',
    isExternal: false,
  });
  assert.deepEqual(dockerResidualOpts.map((o) => o.mode), ['all']);
  assert.match(dockerResidualOpts[0].label, /清理剩余受管目录/);

  const extResidualOpts = getResidualCleanOptions('myext', {
    present: true,
    hasConfig: true,
    hasAllOnly: true,
    configPaths: ['/data/backup/plugins/myext/state'],
    extraAllPaths: ['/data/backup/plugins/myext/data'],
    storedDataVersion: 2,
    dataVersionExplicit: true,
    highestVersion: '0.2.0',
    requiredCleanModeForReset: 'all',
    isExternal: true,
  }, true);
  assert.deepEqual(extResidualOpts.map((o) => o.mode), ['config', 'all']);
  assert.match(extResidualOpts[1].description, /\/data\/backup\/plugins\/myext\/data/);
  assert.match(formatCleanDataSuccessToast('Motrix', 'config'), /已清理「Motrix」残留配置/);
  assert.match(
    formatHubOperationSuccessToast(
      { kind: 'plugin_clean_data', target: 'dockerctl', title: '清理插件残留数据 dockerctl', detail: '正在彻底清理受管残留目录' },
      { pluginName: 'Docker 控制台' },
    ),
    /已彻底清理「Docker 控制台」残留受管目录/,
  );
});

test('buildPluginMetadataRows shows factual author/license/source metadata without hardcoded usage/tested-scope rows', () => {
  const armExt = buildPluginMetadataRows({
    author: 'Xiaomi NAS Plugin Hub',
    license: 'GPL-3.0-only',
    minHubVersion: '1.3.2',
    architecture: 'linux-arm64',
    source: 'https://github.com/zhao0349/xiaomi-nas-plugin-hub',
  });
  assert.deepEqual(armExt.fields, [
    ['作者', 'Xiaomi NAS Plugin Hub'],
    ['许可', 'GPL-3.0-only'],
    ['运行条件', 'Hub 1.3.2 或更高版本 · linux-arm64'],
  ]);
  assert.equal(armExt.sourceUrl, 'https://github.com/zhao0349/xiaomi-nas-plugin-hub');

  const anyExtBadSource = buildPluginMetadataRows({
    author: 'Third Party',
    license: 'MIT',
    minHubVersion: '1.3.2',
    architecture: 'any',
    source: 'http://insecure.example.com/repo',
  });
  assert.deepEqual(anyExtBadSource.fields, [
    ['作者', 'Third Party'],
    ['许可', 'MIT'],
    ['运行条件', 'Hub 1.3.2 或更高版本 · 架构无关'],
  ]);
  assert.equal(anyExtBadSource.sourceUrl, null);

  const officialFallback = buildPluginMetadataRows(null, true);
  assert.deepEqual(officialFallback.fields, [
    ['作者', 'Xiaomi NAS Plugin Hub'],
    ['许可', 'GPL-3.0-only'],
  ]);
  assert.equal(officialFallback.sourceUrl, 'https://github.com/zhao0349/xiaomi-nas-plugin-hub');
  assert.equal(officialFallback.fields.some(([label]) => label === '使用条件' || label === '已测范围' || label === '运行条件'), false);

  assert.deepEqual(buildPluginMetadataRows(null, false), { fields: [], sourceUrl: null });
});

test('derivePluginCardModel maps active, inactive, failed, and transitional serviceStatus while preserving upgrade indicators', () => {
  const baseInstalled = samplePackages[0];
  const runningVm = derivePluginCardModel({ ...baseInstalled, serviceStatus: 'active' });
  assert.equal(runningVm.badgeLabel, '运行中');
  assert.equal(runningVm.badgeTone, 'ok');
  assert.equal(runningVm.serviceBadge, null);

  const stoppedVm = derivePluginCardModel({ ...baseInstalled, serviceStatus: 'inactive' });
  assert.equal(stoppedVm.badgeLabel, '已停止');
  assert.equal(stoppedVm.badgeTone, 'standby');
  assert.equal(stoppedVm.serviceBadge, null);

  const failedVm = derivePluginCardModel({ ...baseInstalled, serviceStatus: 'failed' });
  assert.equal(failedVm.badgeLabel, '运行异常');
  assert.equal(failedVm.badgeTone, 'danger');
  assert.equal(failedVm.serviceBadge, null);

  const unknownVm = derivePluginCardModel({ ...baseInstalled, serviceStatus: 'unknown' });
  assert.equal(unknownVm.badgeLabel, '已安装');
  assert.equal(unknownVm.badgeTone, 'ok');

  // update_available preserves upgrade badge and inline upgrade action alongside live serviceBadge
  const updateStoppedVm = derivePluginCardModel({ ...samplePackages[1], serviceStatus: 'inactive' });
  assert.equal(updateStoppedVm.badgeLabel, '可升级');
  assert.equal(updateStoppedVm.badgeTone, 'warn');
  assert.equal(updateStoppedVm.versionInlineAction.kind, 'upgrade');
  assert.deepEqual(updateStoppedVm.serviceBadge, { state: 'inactive', label: '已停止', tone: 'standby' });

  const updateFailedVm = derivePluginCardModel({ ...samplePackages[1], serviceStatus: 'failed' });
  assert.equal(updateFailedVm.badgeTone, 'warn');
  assert.deepEqual(updateFailedVm.serviceBadge, { state: 'failed', label: '运行异常', tone: 'danger' });

  // PluginCard renders both badges for update_available + serviceStatus and keeps external read-only
  const html = renderToStaticMarkup(
    React.createElement(PluginCard, {
      pkg: { ...samplePackages[1], serviceStatus: 'failed' },
      iconUrl: '',
      busyAction: null,
      onCancelDownload: async () => {},
      onInstallOrUpdate: () => {},
      onRequestUninstall: () => {},
      onControlService: () => {},
      onToggleProjection: () => {},
      onOpenInfo: () => {},
      onOpenPlugin: () => {},
      onShowSignature: () => {},
    }),
  );
  assert.match(html, /运行异常/);
  assert.match(html, /可升级/);

  // Service operation success toasts
  assert.equal(
    formatHubOperationSuccessToast(
      { kind: 'plugin_start', target: 'dockerctl', title: '启动插件 dockerctl' },
      { pluginName: 'Docker 控制台' },
    ),
    '已启动「Docker 控制台」服务',
  );
  assert.equal(
    formatHubOperationSuccessToast(
      { kind: 'plugin_stop', target: 'dockerctl', title: '停止插件 dockerctl' },
      { pluginName: 'Docker 控制台' },
    ),
    '已停止「Docker 控制台」服务',
  );
  assert.equal(
    formatHubOperationSuccessToast(
      { kind: 'plugin_restart', target: 'dockerctl', title: '重启插件 dockerctl' },
      { pluginName: 'Docker 控制台' },
    ),
    '已重启「Docker 控制台」服务',
  );
});

test('failed service control best-effort refreshes catalog and open plugin info while preserving operation error', async () => {
  const pkg = { ...samplePackages[0], serviceStatus: 'active' };
  let catalogPkg: CatalogPackage = { ...pkg };
  let modalDetail: PluginInfoDetail | null = {
    id: pkg.id,
    name: pkg.name,
    version: pkg.version,
    installedVersion: pkg.installedVersion,
    category: pkg.category,
    categoryLabel: pkg.categoryLabel,
    summary: pkg.summary,
    icon: pkg.icon,
    status: pkg.status,
    statusLabel: pkg.statusLabel,
    managed: true,
    channel: 'stable',
    installedAt: 1700000000,
    installSource: '官方源',
    signatureVerified: true,
    port: pkg.port,
    service: 'xmhub-devicemanager.service',
    serviceStatus: 'active',
    unixSocket: null,
    nativeProjected: false,
    nativeProjectionAvailable: true,
    nativeProjectionKey: null,
    nativeProjectionUrl: null,
    installDir: '/data/plugin/devicemanager/src',
    dataDirs: [],
    externalUserDataNote: '',
    canClearCache: false,
    storage: null,
  };
  let serviceError: { pluginId: string; message: string } | null = null;
  let busy: string | null = null;
  const toasts: string[] = [];
  const catalogModes: Array<'refresh' | 'silent'> = [];
  const infoRefreshIds: string[] = [];
  const infoRequestRef: { current: AbortController | null } = { current: null };
  let infoLoading = false;
  let infoError: string | null = null;

  await executePluginServiceControl({
    pkg,
    action: 'restart',
    sendRequest: async () => ({
      status: 500,
      ok: false,
      body: { ok: false, error: '重启服务失败，请稍后重试' },
    }),
    extractActiveOperation: () => null,
    clearServiceError: (id) => {
      if (serviceError?.pluginId === id) serviceError = null;
    },
    setBusy: (_id, act) => {
      busy = act;
    },
    clearBusy: () => {
      busy = null;
    },
    onAuthExpired: () => {
      throw new Error('unexpected auth expiry');
    },
    recordIncomingOperation: () => {},
    recordPendingOperationMeta: () => {},
    applyServiceStatusToDetail: () => {},
    refreshCatalog: (mode) => {
      catalogModes.push(mode);
      catalogPkg = { ...catalogPkg, serviceStatus: 'failed' };
    },
    refreshOpenPluginInfo: (id) => {
      infoRefreshIds.push(id);
      void executePluginInfoRefresh({
        pkgId: id,
        showLoading: false,
        requestRef: infoRequestRef,
        fetchInfo: async () => ({
          status: 200,
          ok: true,
          body: { ok: true, plugin: { ...modalDetail!, serviceStatus: 'failed' } },
        }),
        setLoading: (v) => {
          infoLoading = v;
        },
        setDetail: (d) => {
          modalDetail = d;
        },
        setError: (e) => {
          infoError = e;
        },
        onAuthExpired: () => {},
      });
    },
    setServiceError: (pluginId, message) => {
      serviceError = { pluginId, message };
    },
    showToast: (msg) => {
      toasts.push(msg);
    },
  });

  // Allow microtasks from best-effort info refresh to settle
  await new Promise((resolve) => setTimeout(resolve, 0));

  assert.equal(busy, null);
  assert.deepEqual(catalogModes, ['silent']);
  assert.deepEqual(infoRefreshIds, [pkg.id]);
  assert.equal(derivePluginCardModel(catalogPkg).badgeLabel, '运行异常');
  assert.equal(modalDetail?.serviceStatus, 'failed');
  assert.equal(normalizeServiceStatus(modalDetail?.serviceStatus), 'failed');
  assert.equal(infoLoading, false);
  assert.equal(infoError, null);
  assert.deepEqual(serviceError, { pluginId: pkg.id, message: '重启服务失败，请稍后重试' });
  assert.deepEqual(toasts, ['重启服务失败，请稍后重试']);
});

test('silent plugin info refresh superseding initial loading request still clears loading on 503', async () => {
  const requestRef: { current: AbortController | null } = { current: null };
  let loading = false;
  let detail: PluginInfoDetail | null = null;
  let error: string | null = null;

  let resolveFirst!: (resp: { status: number; ok: boolean; body: null }) => void;
  let firstSignal!: AbortSignal;
  const firstFetchPromise = executePluginInfoRefresh({
    pkgId: 'devicemanager',
    showLoading: true,
    requestRef,
    fetchInfo: (_id, signal) => {
      firstSignal = signal;
      return new Promise((resolve) => {
        resolveFirst = resolve;
      });
    },
    setLoading: (v) => {
      loading = v;
    },
    setDetail: (d) => {
      detail = d;
    },
    setError: (e) => {
      error = e;
    },
    onAuthExpired: () => {},
  });

  assert.equal(loading, true);
  assert.equal(detail, null);

  // Background 202 operation finishes and triggers silent refresh (showLoading: false), aborting request #1
  let resolveSecond!: (resp: { status: number; ok: boolean; body: { ok: false; error: string } }) => void;
  const secondFetchPromise = executePluginInfoRefresh({
    pkgId: 'devicemanager',
    showLoading: false,
    requestRef,
    fetchInfo: () =>
      new Promise((resolve) => {
        resolveSecond = resolve;
      }),
    setLoading: (v) => {
      loading = v;
    },
    setDetail: (d) => {
      detail = d;
    },
    setError: (e) => {
      error = e;
    },
    onAuthExpired: () => {},
  });

  assert.equal(firstSignal.aborted, true);
  // Resolving aborted request #1 must not clear loading while request #2 is still in flight
  resolveFirst({ status: 200, ok: true, body: null });
  await firstFetchPromise;
  assert.equal(loading, true);
  assert.equal(error, null);

  // Request #2 fails with 503; loading must be cleared so modal displays error instead of infinite spinner
  resolveSecond({ status: 503, ok: false, body: { ok: false, error: '服务暂时不可用' } });
  await secondFetchPromise;
  assert.equal(loading, false);
  assert.equal(detail, null);
  assert.equal(error, '服务暂时不可用');
});

test('filterCatalogPackages supports statusFilter, sourceFilter, sortBy, and preserves 3-arg compatibility', () => {
  const richPackages: CatalogPackage[] = [
    {
      ...samplePackages[4], // motrix, not_installed
      sourceId: 'official',
      sourceName: '官方内置源',
      installedAt: null,
    },
    {
      ...samplePackages[0], // devicemanager, installed
      sourceId: 'official',
      sourceName: '官方内置源',
      installedAt: 1700000100,
    },
    {
      ...samplePackages[3], // webdav, external
      sourceId: 'community',
      sourceName: '社区三方源',
      installedAt: 1700000300,
    },
    {
      ...samplePackages[1], // dockerctl, update_available
      sourceId: 'official',
      sourceName: '官方内置源',
      installedAt: 1700000200,
    },
    {
      ...samplePackages[2], // pcbackup, installed
      sourceId: 'community',
      sourceName: '社区三方源',
      installedAt: null,
    },
    {
      id: '115sync',
      name: '115 云备份',
      version: '0.1.8',
      installedVersion: '0.1.8',
      category: 'backup',
      categoryLabel: '备份同步',
      status: 'entry_missing',
      statusLabel: '部署文件缺失',
      managed: true,
      port: 18115,
      summary: '115 云备份',
      icon: 'icons/115sync.png',
      entryUrl: null,
      sourceId: 'community',
      sourceName: '社区三方源',
      installedAt: 1700000200,
    },
  ];
  const originalOrder = richPackages.map((p) => p.id);

  // Backward-compatible 3-argument call preserves default order
  assert.deepEqual(
    filterCatalogPackages(richPackages, 'all', '').map((p) => p.id),
    originalOrder,
  );

  // Status filters
  assert.deepEqual(
    filterCatalogPackages(richPackages, 'all', '', { statusFilter: 'installed' }).map((p) => p.id),
    ['devicemanager', 'webdav', 'dockerctl', 'pcbackup', '115sync'],
  );
  assert.deepEqual(
    filterCatalogPackages(richPackages, 'all', '', { statusFilter: 'not_installed' }).map((p) => p.id),
    ['motrix'],
  );
  assert.deepEqual(
    filterCatalogPackages(richPackages, 'all', '', { statusFilter: 'updatable' }).map((p) => p.id),
    ['dockerctl'],
  );
  assert.deepEqual(
    filterCatalogPackages(richPackages, 'all', '', { statusFilter: 'entry_missing' }).map((p) => p.id),
    ['115sync'],
  );

  // Source filter
  assert.deepEqual(
    filterCatalogPackages(richPackages, 'all', '', { sourceFilter: 'community' }).map((p) => p.id),
    ['webdav', 'pcbackup', '115sync'],
  );
  assert.deepEqual(
    filterCatalogPackages(richPackages, 'all', '', { sourceFilter: 'missing-source' }).map((p) => p.id),
    [],
  );

  // Sort by name (deterministic)
  const byName = filterCatalogPackages(richPackages, 'all', '', { sortBy: 'name' });
  const expectedByName = [...richPackages]
    .sort((a, b) => a.name.localeCompare(b.name, 'zh-CN') || a.id.localeCompare(b.id))
    .map((p) => p.id);
  assert.deepEqual(
    byName.map((p) => p.id),
    expectedByName,
  );

  // Sort by status priority (update_available -> entry_missing -> installed -> external -> not_installed)
  const byStatus = filterCatalogPackages(richPackages, 'all', '', { sortBy: 'status' }).map((p) => p.id);
  assert.equal(byStatus[0], 'dockerctl');
  assert.equal(byStatus[1], '115sync');
  assert.deepEqual(
    byStatus.slice(2, 4),
    [richPackages[1], richPackages[4]]
      .sort((a, b) => a.name.localeCompare(b.name, 'zh-CN') || a.id.localeCompare(b.id))
      .map((p) => p.id),
  );
  assert.equal(byStatus[4], 'webdav');
  assert.equal(byStatus[5], 'motrix');

  // Sort by installedAt (descending; equal timestamps and nulls break deterministically by name/id)
  const byInstalledAt = filterCatalogPackages(richPackages, 'all', '', { sortBy: 'installed_at' }).map((p) => p.id);
  assert.equal(byInstalledAt[0], 'webdav'); // 1700000300
  assert.deepEqual(
    byInstalledAt.slice(1, 3),
    [richPackages[3], richPackages[5]]
      .sort((a, b) => a.name.localeCompare(b.name, 'zh-CN') || a.id.localeCompare(b.id))
      .map((p) => p.id),
  ); // both 1700000200
  assert.equal(byInstalledAt[3], 'devicemanager'); // 1700000100
  assert.deepEqual(
    byInstalledAt.slice(4),
    [richPackages[0], richPackages[4]]
      .sort((a, b) => a.name.localeCompare(b.name, 'zh-CN') || a.id.localeCompare(b.id))
      .map((p) => p.id),
  ); // both null

  // Combined filters + sort and input immutability
  assert.deepEqual(
    filterCatalogPackages(richPackages, 'backup', '备份', {
      statusFilter: 'installed',
      sourceFilter: 'community',
      sortBy: 'status',
    }).map((p) => p.id),
    ['115sync', 'pcbackup'],
  );
  assert.deepEqual(
    richPackages.map((p) => p.id),
    originalOrder,
  );
});
