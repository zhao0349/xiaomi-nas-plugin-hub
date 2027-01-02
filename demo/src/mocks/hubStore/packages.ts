import type {
  CatalogPackage,
  PluginInfoDetail,
} from '../../../../frontend/src/lib/pluginCardState';
import { errorResponse, jsonResponse, type DemoRequestContext } from '../types';
import { evictNotificationsByOwner, upsertDemoNotification } from './notifications';
import {
  CATEGORIES,
  compareSemver,
  OFFICIAL_SIGNER,
  type HubStoreState,
} from './types';

function resolveCleanTargetPaths(pluginId: string): {
  configPaths: string[];
  extraAllPaths: string[];
} {
  const configPaths =
    pluginId === 'devicemanager'
      ? ['/data/plugin/xiaomi-device-manager/state']
      : [`/data/backup/plugins/${pluginId}/state`];
  if (pluginId === 'motrix' || pluginId === 'qbittorrent') {
    configPaths.push(`/data/plugin/${pluginId}/engine-config`);
  }
  const extraAllPaths =
    pluginId === 'dockerctl'
      ? ['/data/backup/plugins/dockerctl/compose', '/data/plugin/dockerctl/bin']
      : [];
  return { configPaths, extraAllPaths };
}

function finalizeClearedPackage(state: HubStoreState, pkg: CatalogPackage): void {
  pkg.storedDataVersion = null;
  pkg.storedDataVersionExplicit = false;
  pkg.retainedOnly = false;
  pkg.statusLabel = '未安装';
  pkg.residualData = null;
  if (pkg.marketPackageAvailable === false) {
    state.packages = state.packages.filter((item) => item.id !== pkg.id);
  }
}

function getManagedServiceStatus(state: HubStoreState, pkgId: string): string {
  return state.serviceStatusByPlugin.get(pkgId) ?? 'active';
}

function buildPluginInfo(state: HubStoreState, pkg: CatalogPackage): PluginInfoDetail {
  const cacheCleared = state.cacheClearedByPlugin.has(pkg.id);
  const isInstalled = pkg.status !== 'not_installed';
  const isManagedInstalled = pkg.managed && isInstalled;
  const isExternal = pkg.status === 'external';
  const sourceLabel = pkg.sourceName || '内置第一方源';
  const installSource = isExternal
    ? '外部渠道安装（只读）'
    : isManagedInstalled
      ? sourceLabel
      : pkg.retainedOnly
        ? `${sourceLabel}（已卸载 · 保留数据）`
        : `${sourceLabel}（未安装）`;
  const { configPaths, extraAllPaths } = resolveCleanTargetPaths(pkg.id);
  const managedDataPaths = [...configPaths, ...extraAllPaths];
  const residualPaths = pkg.residualData?.present
    ? [...pkg.residualData.configPaths, ...pkg.residualData.extraAllPaths]
    : [];
  const storage: PluginInfoDetail['storage'] = isExternal
    ? null
    : !isInstalled
      ? pkg.residualData?.present
        ? {
            totalBytes: 24_000_000,
            appBytes: 0,
            dataBytes: 24_000_000,
            cacheBytes: 0,
            truncated: false,
            appPaths: [],
            dataPaths: residualPaths,
            cachePaths: [],
            externalUserDataExcluded: true,
            externalUserDataNote: '不包含 /nas/pool0/u10001/data 中的用户个人数据。',
            managedContainer: null,
          }
        : null
      : {
          totalBytes: cacheCleared ? 86_400_000 : 124_800_000,
          appBytes: 62_400_000,
          dataBytes: 24_000_000,
          cacheBytes: cacheCleared ? 0 : 38_400_000,
          truncated: false,
          appPaths: [`/data/plugin/${pkg.id}/src`],
          dataPaths: managedDataPaths,
          cachePaths: [`/data/plugin/${pkg.id}/cache`],
          externalUserDataExcluded: true,
          externalUserDataNote: '不包含 /nas/pool0/u10001/data 中的用户个人数据。',
          managedContainer:
            pkg.id === 'qbittorrent' || pkg.id === 'motrix'
              ? {
                  present: true,
                  name: `xiaomi-hub-${pkg.id}`,
                  state: 'running',
                  status: 'Up 4 days',
                  sizeText: '312 MB',
                  note: '仅访问指定数据池下载目录，已限制内存上限与 PID 配额。',
                }
              : null,
        };
  return {
    extension: pkg.extension ?? null,
    id: pkg.id,
    name: pkg.name,
    version: pkg.version,
    installedVersion: pkg.installedVersion,
    dataVersion: pkg.dataVersion ?? 1,
    minDataVersion: pkg.minDataVersion ?? 1,
    storedDataVersion: pkg.storedDataVersion ?? null,
    storedDataVersionExplicit: Boolean(pkg.storedDataVersionExplicit),
    retainedOnly: Boolean(pkg.retainedOnly),
    residualData: pkg.residualData ?? null,
    category: pkg.category,
    categoryLabel: pkg.categoryLabel,
    summary: pkg.summary,
    icon: pkg.icon,
    status: pkg.status,
    statusLabel: pkg.statusLabel,
    managed: isManagedInstalled,
    channel: 'stable',
    installedAt: pkg.installedAt ?? null,
    installSource,
    signatureVerified: isExternal ? false : pkg.signatureStatus === 'official',
    signatureStatus: isExternal ? null : (pkg.signatureStatus ?? null),
    signerFingerprint: isExternal ? null : OFFICIAL_SIGNER,
    marketPackageAvailable: pkg.marketPackageAvailable ?? true,
    port: pkg.port,
    service: isManagedInstalled ? `xmhub-${pkg.id}.service` : null,
    serviceStatus: isExternal
      ? 'external'
      : pkg.status === 'not_installed'
        ? 'not_installed'
        : getManagedServiceStatus(state, pkg.id),
    unixSocket:
      isManagedInstalled && (pkg.id === 'songloft' || pkg.id === 'webdav')
        ? `/run/xmhub/${pkg.id}.sock`
        : null,
    nativeProjected: isManagedInstalled && Boolean(pkg.nativeProjected),
    nativeProjectionAvailable: isManagedInstalled && Boolean(pkg.nativeProjectionAvailable),
    nativeProjectionKey:
      isManagedInstalled && pkg.nativeProjected ? (pkg.nativeProjectionKey ?? null) : null,
    nativeProjectionUrl:
      isManagedInstalled && pkg.nativeProjected ? `/plugin/10001/pluginhub/apps/${pkg.id}/` : null,
    installDir: isManagedInstalled ? `/data/plugin/${pkg.id}/src` : null,
    dataDirs: isExternal ? [] : !isManagedInstalled ? residualPaths : managedDataPaths,
    externalUserDataNote: isExternal
      ? '该插件由外部渠道安装（非本中心托管），仅提供只读信息与安全入口，不统计占用或执行清理/升级。'
      : '用户媒体/备份目录位于数据池 /nas/pool0/u10001/data，卸载插件时默认完整保留。',
    canClearCache: isManagedInstalled && !cacheCleared,
    storage,
  };
}

function applyIgnoreToPackage(state: HubStoreState, pkg: CatalogPackage): CatalogPackage {
  if (!pkg.managed || !pkg.installedVersion) {
    return pkg;
  }
  const rawHasUpdate = compareSemver(pkg.version, pkg.installedVersion) > 0;
  const rule = state.updateIgnores.get(`plugin:${pkg.id}`) ?? null;
  let effectiveRule: { mode: 'version' | 'all'; version?: string; ignoredAt?: number } | null = null;
  let updateIgnored = false;
  if (rule) {
    if (rule.mode === 'all') {
      effectiveRule = { ...rule };
      updateIgnored = rawHasUpdate;
    } else if (rule.mode === 'version' && rule.version) {
      if (rawHasUpdate && compareSemver(pkg.version, rule.version) <= 0) {
        effectiveRule = { ...rule };
        updateIgnored = true;
      } else if (!rawHasUpdate && compareSemver(pkg.installedVersion, rule.version) < 0) {
        effectiveRule = { ...rule };
      }
    }
  }
  if (rawHasUpdate && updateIgnored) {
    return {
      ...pkg,
      status: 'installed',
      statusLabel: '已安装',
      updateIgnored: true,
      rawUpdateAvailable: true,
      ignoreRule: effectiveRule,
    };
  }
  if (effectiveRule) {
    return { ...pkg, ignoreRule: effectiveRule };
  }
  return pkg;
}

export function handlePackageRoutes(state: HubStoreState, req: DemoRequestContext): Response | null {
  const p = req.path;

  if (p === '/api/catalog' && req.method === 'GET') {
    return jsonResponse({
      ok: true,
      catalog: {
        categories: CATEGORIES,
        packages: state.packages.map((pkg) => {
          const next = applyIgnoreToPackage(state, pkg);
          if (next.managed && next.installedVersion) {
            return {
              ...next,
              serviceStatus: getManagedServiceStatus(state, next.id),
            };
          }
          return next;
        }),
        officialApps: state.officialApps,
      },
      operations: [],
    });
  }

  if (p === '/api/operations' && req.method === 'GET') {
    return jsonResponse({ ok: true, operations: [] });
  }

  if (p === '/api/install' && req.method === 'POST') {
    const body = req.bodyJson<{ id?: string; pluginId?: string }>();
    const id = String(body.id ?? body.pluginId ?? '');
    const pkg = state.packages.find((x) => x.id === id);
    if (!pkg) return errorResponse('未找到目标插件包', 404);
    if (pkg.status === 'external') {
      return errorResponse('外部安装插件暂不支持在本中心覆盖安装', 409);
    }
    pkg.status = 'installed';
    pkg.statusLabel = '已安装';
    pkg.managed = true;
    pkg.installedVersion = pkg.version;
    pkg.entryUrl = `/demo/${pkg.id}/`;
    pkg.installedAt = pkg.installedAt ?? Date.now();
    pkg.storedDataVersion = pkg.dataVersion ?? 1;
    pkg.storedDataVersionExplicit = true;
    pkg.retainedOnly = false;
    pkg.residualData = null;
    state.cacheClearedByPlugin.delete(pkg.id);
    const rule = state.updateIgnores.get(`plugin:${pkg.id}`);
    if (rule && rule.mode === 'version' && rule.version && compareSemver(pkg.version, rule.version) >= 0) {
      state.updateIgnores.delete(`plugin:${pkg.id}`);
    }
    upsertDemoNotification(state, {
      id: `hub:op:install-${++state.notificationSeq}`,
      ownerPluginId: 'hub',
      ownerLabel: '插件中心',
      title: `安装插件：${pkg.name}`,
      status: 'succeeded',
      stage: '已完成',
      progressMode: 'determinate',
      percent: 100,
      detail: `已完成 ${pkg.name} (${pkg.version}) 部署`,
    });
    return jsonResponse({ ok: true, package: pkg });
  }

  if (p === '/api/uninstall' && req.method === 'POST') {
    const body = req.bodyJson<{
      id?: string;
      pluginId?: string;
      cleanMode?: string;
      confirmClean?: boolean;
    }>();
    const id = String(body.id ?? body.pluginId ?? '');
    const pkg = state.packages.find((x) => x.id === id);
    if (!pkg) return errorResponse('未找到目标插件', 404);
    if (pkg.status === 'external') return errorResponse('外部安装插件需由原安装渠道卸载', 400);
    if (pkg.status === 'not_installed' || !pkg.managed) {
      return errorResponse(`插件 ${pkg.id} 当前未安装`, 409);
    }
    const cleanMode = body.cleanMode ?? 'none';
    if (cleanMode !== 'none' && cleanMode !== 'config' && cleanMode !== 'all') {
      return errorResponse('无效的清理模式', 400);
    }
    if (cleanMode !== 'none' && body.confirmClean !== true) {
      return errorResponse('清理安装/卸载需要显式确认（confirmClean=true）', 409);
    }
    const oldVer = pkg.installedVersion || pkg.version;
    const isRetainedOnly = pkg.marketPackageAvailable === false;
    const { configPaths, extraAllPaths } = resolveCleanTargetPaths(pkg.id);
    pkg.status = 'not_installed';
    pkg.managed = false;
    pkg.installedVersion = null;
    pkg.entryUrl = null;
    pkg.installedAt = null;
    pkg.nativeProjected = false;
    if (cleanMode === 'none') {
      pkg.storedDataVersion = pkg.dataVersion ?? 1;
      pkg.storedDataVersionExplicit = true;
      pkg.retainedOnly = isRetainedOnly;
      pkg.statusLabel = isRetainedOnly ? '已卸载 · 保留数据' : '未安装';
      pkg.residualData = {
        present: true,
        hasConfig: true,
        hasAllOnly: extraAllPaths.length > 0,
        configPaths,
        extraAllPaths,
        storedDataVersion: pkg.storedDataVersion,
        dataVersionExplicit: true,
        highestVersion: oldVer,
        requiredCleanModeForReset: 'config',
        isExternal: false,
      };
    } else if (cleanMode === 'config' && extraAllPaths.length > 0) {
      pkg.storedDataVersion = null;
      pkg.storedDataVersionExplicit = false;
      pkg.retainedOnly = isRetainedOnly;
      pkg.statusLabel = isRetainedOnly ? '已卸载 · 保留数据' : '未安装';
      pkg.residualData = {
        present: true,
        hasConfig: false,
        hasAllOnly: true,
        configPaths: [],
        extraAllPaths,
        storedDataVersion: null,
        dataVersionExplicit: false,
        highestVersion: null,
        requiredCleanModeForReset: 'config',
        isExternal: false,
      };
    } else {
      finalizeClearedPackage(state, pkg);
    }
    evictNotificationsByOwner(state, pkg.id);
    state.updateIgnores.delete(`plugin:${pkg.id}`);
    upsertDemoNotification(state, {
      id: `hub:op:uninstall-${++state.notificationSeq}`,
      ownerPluginId: 'hub',
      ownerLabel: '插件中心',
      title: `卸载插件：${pkg.name}`,
      status: 'succeeded',
      stage: '已完成',
      progressMode: 'determinate',
      percent: 100,
      detail: `已完成 ${pkg.name} 卸载`,
    });
    return jsonResponse({ ok: true });
  }

  if (p === '/api/plugin/clean-data' && req.method === 'POST') {
    const body = req.bodyJson<{ id?: string; cleanMode?: 'config' | 'all'; confirmClean?: boolean }>();
    if (body.confirmClean !== true) {
      return errorResponse('清理安装/卸载需要显式确认（confirmClean=true）', 409);
    }
    const cleanMode = body.cleanMode ?? 'config';
    if (cleanMode !== 'config' && cleanMode !== 'all') {
      return errorResponse('无效的清理模式', 400);
    }
    const pkg = state.packages.find((x) => x.id === body.id);
    if (!pkg) return errorResponse('未找到目标插件', 404);
    if (pkg.status === 'external') {
      return errorResponse(`插件 ${pkg.id} 由外部渠道安装，暂不支持在本中心清理数据。`, 409);
    }
    if (pkg.status !== 'not_installed') {
      return errorResponse(`插件 ${pkg.id} 当前仍处于已安装状态，请通过卸载弹窗执行清理。`, 409);
    }
    if (cleanMode === 'config' && pkg.residualData?.hasAllOnly) {
      const isRetainedOnly = pkg.marketPackageAvailable === false;
      pkg.storedDataVersion = null;
      pkg.storedDataVersionExplicit = false;
      pkg.retainedOnly = isRetainedOnly;
      pkg.statusLabel = isRetainedOnly ? '已卸载 · 保留数据' : '未安装';
      pkg.residualData = {
        ...pkg.residualData,
        present: true,
        hasConfig: false,
        configPaths: [],
        storedDataVersion: null,
        dataVersionExplicit: false,
        highestVersion: null,
      };
    } else {
      finalizeClearedPackage(state, pkg);
    }
    upsertDemoNotification(state, {
      id: `hub:op:clean-${++state.notificationSeq}`,
      ownerPluginId: 'hub',
      ownerLabel: '插件中心',
      title: `清理残留数据：${pkg.name}`,
      status: 'succeeded',
      stage: '已完成',
      progressMode: 'determinate',
      percent: 100,
      detail: `已清理 ${pkg.name} 残留数据`,
    });
    return jsonResponse({
      ok: true,
      id: pkg.id,
      cleanMode,
      residualData: pkg.residualData,
    });
  }

  if (p === '/api/install/cancel' && req.method === 'POST') {
    return jsonResponse({ ok: true });
  }

  if (p === '/api/native-projection' && req.method === 'POST') {
    const body = req.bodyJson<{ id?: string; enabled?: boolean }>();
    const pkg = state.packages.find((x) => x.id === body.id);
    if (!pkg) return errorResponse('未找到目标插件', 404);
    pkg.nativeProjected = Boolean(body.enabled);
    pkg.nativeProjectionKey = `xmhub${pkg.id}`;
    return jsonResponse({ ok: true });
  }

  if (p === '/api/plugin/info' && req.method === 'GET') {
    const id = req.searchParams.get('id') ?? '';
    const pkg = state.packages.find((x) => x.id === id);
    if (!pkg) return errorResponse('未找到插件元信息', 404);
    return jsonResponse({ ok: true, plugin: buildPluginInfo(state, pkg) });
  }

  if (
    (p === '/api/plugin/start' || p === '/api/plugin/stop' || p === '/api/plugin/restart') &&
    req.method === 'POST'
  ) {
    const action = p.slice('/api/plugin/'.length) as 'start' | 'stop' | 'restart';
    const body = req.bodyJson<{ id?: string }>();
    const pkg = state.packages.find((x) => x.id === body.id);
    if (!pkg) return errorResponse('未找到目标插件', 404, { errorCode: 'PLUGIN_NOT_FOUND' });
    if (!pkg.managed || pkg.status === 'not_installed' || pkg.status === 'external') {
      return errorResponse(`插件 ${pkg.id} 未由社区插件中心托管安装，无法执行服务控制。`, 400, {
        errorCode: 'PLUGIN_NOT_MANAGED',
      });
    }
    const nextStatus = action === 'stop' ? 'inactive' : 'active';
    state.serviceStatusByPlugin.set(pkg.id, nextStatus);
    return jsonResponse({
      ok: true,
      id: pkg.id,
      action,
      service: `xmhub-${pkg.id}.service`,
      serviceStatus: nextStatus,
    });
  }

  if (p === '/api/plugin/clear-cache' && req.method === 'POST') {
    const body = req.bodyJson<{ id?: string }>();
    const pkg = state.packages.find((x) => x.id === body.id);
    if (!pkg) return errorResponse('未找到目标插件', 404);
    if (!pkg.managed || pkg.status === 'not_installed') {
      return errorResponse(`插件 ${pkg.id} 未由社区插件中心托管安装，无法清理缓存`, 400);
    }
    state.cacheClearedByPlugin.add(pkg.id);
    upsertDemoNotification(state, {
      id: `hub:op:cache-${++state.notificationSeq}`,
      ownerPluginId: 'hub',
      ownerLabel: '插件中心',
      title: `清理插件缓存：${pkg.name}`,
      status: 'succeeded',
      stage: '已完成',
      progressMode: 'determinate',
      percent: 100,
      detail: `已释放 ${pkg.name} 缓存空间`,
    });
    return jsonResponse({
      ok: true,
      freedBytes: 38_400_000,
      plugin: buildPluginInfo(state, pkg),
    });
  }

  if (p === '/api/install/preview' && req.method === 'POST') {
    const token = `prev-${Date.now()}`;
    state.manualUploadPreview = {
      token,
      id: 'aliyundrivesync',
      name: '阿里云盘备份 (手动包预览)',
      version: '0.1.14',
    };
    return jsonResponse({
      ok: true,
      preview: {
        token,
        id: 'aliyundrivesync',
        name: '阿里云盘备份',
        version: '0.1.14',
        dataVersion: 2,
        minDataVersion: 1,
        compatibility: {
          status: 'compatible',
          isDowngrade: false,
          installedVersion: null,
          highestRecordedVersion: null,
          storedDataVersion: null,
          storedDataVersionExplicit: false,
          targetDataVersion: 2,
          targetMinDataVersion: 1,
          requiredCleanMode: 'none',
          cleanTargetPaths: [],
          message: '数据结构版本兼容，可直接安装。',
        },
        installedVersion: null,
        description: '通过手动上传预览的 .mihub 安装包。',
        iconUrl: '/demo/aliyundrivesync/icon.png',
        signatureStatus: 'official',
        installedSignatureStatus: null,
        signerFingerprint: OFFICIAL_SIGNER,
        extension: {
          author: 'zhao0349',
          source: 'https://github.com/zhao0349/xiaomi-nas-plugin-hub',
          license: 'GPL-3.0-only',
          minHubVersion: '1.3.4',
          architecture: 'aarch64',
        },
      },
    });
  }

  if (p === '/api/install/manual' && req.method === 'POST') {
    const targetId = state.manualUploadPreview?.id ?? 'aliyundrivesync';
    const pkg = state.packages.find((x) => x.id === targetId);
    if (pkg) {
      if (pkg.status === 'external') {
        return errorResponse('外部安装插件暂不支持在本中心覆盖安装', 409);
      }
      pkg.status = 'installed';
      pkg.statusLabel = '已安装';
      pkg.managed = true;
      pkg.installedVersion = pkg.version;
      pkg.entryUrl = `/demo/${pkg.id}/`;
      pkg.installedAt = Date.now();
      pkg.storedDataVersion = pkg.dataVersion ?? 1;
      pkg.storedDataVersionExplicit = true;
      pkg.retainedOnly = false;
      pkg.residualData = null;
      state.cacheClearedByPlugin.delete(pkg.id);
      upsertDemoNotification(state, {
        id: `hub:op:manual-${++state.notificationSeq}`,
        ownerPluginId: 'hub',
        ownerLabel: '插件中心',
        title: `手动安装插件：${pkg.name}`,
        status: 'succeeded',
        stage: '已完成',
        progressMode: 'determinate',
        percent: 100,
        detail: `已完成 ${pkg.name} (${pkg.version}) 手动安装`,
      });
    }
    state.manualUploadPreview = null;
    return jsonResponse({ ok: true });
  }

  if (p === '/api/install/discard' && req.method === 'POST') {
    state.manualUploadPreview = null;
    return jsonResponse({ ok: true });
  }

  return null;
}
