import type { DeveloperModeState, DeveloperModeStatus } from '../../../frontend/src/lib/developerModeState';
import type {
  CatalogPackage,
  OfficialAppItem,
  PluginInfoDetail,
} from '../../../frontend/src/lib/pluginCardState';
import type { WebAppCardItem } from '../../../frontend/src/lib/webApps';
import { errorResponse, jsonResponse, type DemoEndpointHandler, type DemoRequestContext } from './types';
import {
  buildInitialOfficialApps,
  buildInitialPackages,
  buildInitialSources,
  CATEGORIES,
  OFFICIAL_SIGNER,
  type DemoSourceItem,
} from './hubStore/fixtures';
import { DemoDeveloperModeStore } from './hubStore/developerMode';
import { DemoDiagnosticsStore } from './hubStore/diagnostics';
import { DemoNotificationStore } from './hubStore/notifications';
import { DemoUpdatesStore } from './hubStore/updates';
import { DemoWebAppsStore } from './hubStore/webApps';

export class HubStoreMock implements DemoEndpointHandler {
  private authenticated = true;
  private authUserId = 'u10001';
  private authTokenSeq = 0;
  private authConfigCorrupted = false;
  private packages: CatalogPackage[] = [];
  private officialApps: OfficialAppItem[] = [];
  private cacheClearedByPlugin = new Set<string>();
  private serviceStatusByPlugin = new Map<string, string>();
  private sources: DemoSourceItem[] = [];
  private pendingPreviewCandidate: DemoSourceItem | null = null;
  private manualUploadPreview: {
    token: string;
    id: string;
    name: string;
    version: string;
  } | null = null;
  private readonly notificationStore = new DemoNotificationStore();
  private readonly diagnosticsStore = new DemoDiagnosticsStore();
  private readonly updatesStore = new DemoUpdatesStore(this.notificationStore);
  private readonly developerModeStore = new DemoDeveloperModeStore();
  private readonly webAppsStore = new DemoWebAppsStore();

  constructor() {
    this.reset();
  }

  reset(): void {
    const nowMs = Date.now();
    this.authenticated = true;
    this.authUserId = 'u10001';
    this.authTokenSeq = 0;
    this.authConfigCorrupted = false;
    this.packages = buildInitialPackages(nowMs);
    this.officialApps = buildInitialOfficialApps();
    this.cacheClearedByPlugin.clear();
    this.serviceStatusByPlugin.clear();
    this.diagnosticsStore.reset();
    this.updatesStore.reset();
    this.developerModeStore.reset(nowMs);
    this.sources = buildInitialSources();
    this.pendingPreviewCandidate = null;
    this.manualUploadPreview = null;
    this.webAppsStore.reset(nowMs);
    this.notificationStore.clear();
  }

  publishPluginNotification(payload: Record<string, unknown>): void {
    this.notificationStore.upsert(payload, Date.now());
  }

  removePluginNotification(id: string, owner: string): boolean {
    return this.notificationStore.remove(id, owner);
  }

  setAuthConfigCorrupted(corrupted: boolean): void {
    this.authConfigCorrupted = Boolean(corrupted);
  }

  getCatalogPackages(): readonly CatalogPackage[] {
    return this.packages;
  }

  getWebApps(): readonly WebAppCardItem[] {
    return this.webAppsStore.getWebApps();
  }

  getWebAppIconDataUrl(key: string): string | null {
    return this.webAppsStore.getIconDataUrl(key);
  }

  getDeveloperModeState(): DeveloperModeState {
    return this.developerModeStore.getState();
  }

  subscribeDeveloperMode(listener: (state: DeveloperModeState) => void): () => void {
    return this.developerModeStore.subscribe(listener);
  }

  approveDeveloperModeForDemo(): DeveloperModeStatus {
    return this.developerModeStore.approveForDemo();
  }

  private resolveCleanTargetPaths(pluginId: string): {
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

  private finalizeClearedPackage(pkg: CatalogPackage): void {
    pkg.storedDataVersion = null;
    pkg.storedDataVersionExplicit = false;
    pkg.retainedOnly = false;
    pkg.statusLabel = '未安装';
    pkg.residualData = null;
    if (pkg.marketPackageAvailable === false) {
      this.packages = this.packages.filter((item) => item.id !== pkg.id);
    }
  }

  private buildPluginInfo(pkg: CatalogPackage): PluginInfoDetail {
    const cacheCleared = this.cacheClearedByPlugin.has(pkg.id);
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
    const { configPaths, extraAllPaths } = this.resolveCleanTargetPaths(pkg.id);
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
          : this.getManagedServiceStatus(pkg.id),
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

  private getManagedServiceStatus(pkgId: string): string {
    return this.serviceStatusByPlugin.get(pkgId) ?? 'active';
  }

  handle(req: DemoRequestContext): Response {
    const p = req.path;

    if (p === '/api/auth/session' && req.method === 'GET') {
      return jsonResponse({
        ok: true,
        authenticated: this.authenticated,
        userId: this.authenticated ? this.authUserId : null,
      });
    }
    if (p === '/api/auth/login' && req.method === 'POST') {
      const body = req.bodyJson<{ userId?: unknown; password?: unknown }>();
      const userId = typeof body.userId === 'string' ? body.userId.trim() : '';
      const password = typeof body.password === 'string' ? body.password : '';
      if (!userId || !password.trim()) {
        return errorResponse('请输入 NAS 机主账号 ID 和管理密码', 400);
      }
      this.authenticated = true;
      this.authUserId = userId;
      this.authTokenSeq += 1;
      return jsonResponse({
        ok: true,
        userId: this.authUserId,
        sessionToken: `demo-hub-session-${this.authTokenSeq}`,
        csrfToken: `demo-hub-csrf-${this.authTokenSeq}`,
      });
    }
    if (p === '/api/auth/logout' && req.method === 'POST') {
      if (!this.authenticated) {
        return errorResponse('当前局域网管理会话已失效，请重新登录', 401);
      }
      this.authenticated = false;
      return jsonResponse({ ok: true, loggedOut: true });
    }
    if (!this.authenticated) {
      return errorResponse('登录会话已失效，请重新验证管理员身份', 401);
    }
    if (p === '/api/auth/security' && req.method === 'GET') {
      if (this.authConfigCorrupted) {
        return jsonResponse({
          ok: true,
          customPasswordConfigured: false,
          corrupted: true,
          error: '管理密码记录损坏，请重新设置密码',
        });
      }
      return jsonResponse({
        ok: true,
        customPasswordConfigured: true,
      });
    }
    if (p === '/api/auth/password' && req.method === 'POST') {
      const body = req.bodyJson<{ newPassword?: unknown; confirmPassword?: unknown }>();
      const newPassword = typeof body.newPassword === 'string' ? body.newPassword : '';
      const confirmPassword = typeof body.confirmPassword === 'string' ? body.confirmPassword : '';
      if (Array.from(newPassword.trim()).length < 12) {
        return errorResponse('新密码至少需要 12 个字符', 400);
      }
      if (newPassword !== confirmPassword) {
        return errorResponse('两次输入的新密码不一致', 400);
      }
      this.authConfigCorrupted = false;
      this.authTokenSeq += 1;
      return jsonResponse({
        ok: true,
        sessionToken: `demo-hub-session-${this.authTokenSeq}`,
        csrfToken: `demo-hub-csrf-${this.authTokenSeq}`,
      });
    }
    if (p === '/api/catalog' && req.method === 'GET') {
      return jsonResponse({
        ok: true,
        catalog: {
          categories: CATEGORIES,
          packages: this.packages.map((pkg) => {
            const next = this.updatesStore.applyIgnoreToPackage(pkg);
            if (next.managed && next.installedVersion) {
              return {
                ...next,
                serviceStatus: this.getManagedServiceStatus(next.id),
              };
            }
            return next;
          }),
          officialApps: this.officialApps,
        },
        operations: [],
      });
    }
    if (p === '/api/operations' && req.method === 'GET') {
      return jsonResponse({ ok: true, operations: [] });
    }
    const notificationResponse = this.notificationStore.handle(req);
    if (notificationResponse) return notificationResponse;
    if (p === '/api/install' && req.method === 'POST') {
      const body = req.bodyJson<{ id?: string; pluginId?: string }>();
      const id = String(body.id ?? body.pluginId ?? '');
      const pkg = this.packages.find((x) => x.id === id);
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
      this.cacheClearedByPlugin.delete(pkg.id);
      this.updatesStore.clearVersionIgnoreOnInstall(pkg.id, pkg.version);
      this.notificationStore.recordHubOperation(
        'install',
        `安装插件：${pkg.name}`,
        `已完成 ${pkg.name} (${pkg.version}) 部署`,
      );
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
      const pkg = this.packages.find((x) => x.id === id);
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
      const { configPaths, extraAllPaths } = this.resolveCleanTargetPaths(pkg.id);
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
        this.finalizeClearedPackage(pkg);
      }
      this.notificationStore.evictByOwner(pkg.id);
      this.updatesStore.deleteIgnore(`plugin:${pkg.id}`);
      this.notificationStore.recordHubOperation(
        'uninstall',
        `卸载插件：${pkg.name}`,
        `已完成 ${pkg.name} 卸载`,
      );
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
      const pkg = this.packages.find((x) => x.id === body.id);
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
        this.finalizeClearedPackage(pkg);
      }
      this.notificationStore.recordHubOperation(
        'clean',
        `清理残留数据：${pkg.name}`,
        `已清理 ${pkg.name} 残留数据`,
      );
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
      const pkg = this.packages.find((x) => x.id === body.id);
      if (!pkg) return errorResponse('未找到目标插件', 404);
      pkg.nativeProjected = Boolean(body.enabled);
      pkg.nativeProjectionKey = `xmhub${pkg.id}`;
      return jsonResponse({ ok: true });
    }
    if (p === '/api/plugin/info' && req.method === 'GET') {
      const id = req.searchParams.get('id') ?? '';
      const pkg = this.packages.find((x) => x.id === id);
      if (!pkg) return errorResponse('未找到插件元信息', 404);
      return jsonResponse({ ok: true, plugin: this.buildPluginInfo(pkg) });
    }
    if ((p === '/api/plugin/start' || p === '/api/plugin/stop' || p === '/api/plugin/restart') && req.method === 'POST') {
      const action = p.slice('/api/plugin/'.length) as 'start' | 'stop' | 'restart';
      const body = req.bodyJson<{ id?: string }>();
      const pkg = this.packages.find((x) => x.id === body.id);
      if (!pkg) return errorResponse('未找到目标插件', 404, { errorCode: 'PLUGIN_NOT_FOUND' });
      if (!pkg.managed || pkg.status === 'not_installed' || pkg.status === 'external') {
        return errorResponse(`插件 ${pkg.id} 未由社区插件中心托管安装，无法执行服务控制。`, 400, {
          errorCode: 'PLUGIN_NOT_MANAGED',
        });
      }
      const nextStatus = action === 'stop' ? 'inactive' : 'active';
      this.serviceStatusByPlugin.set(pkg.id, nextStatus);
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
      const pkg = this.packages.find((x) => x.id === body.id);
      if (!pkg) return errorResponse('未找到目标插件', 404);
      if (!pkg.managed || pkg.status === 'not_installed') {
        return errorResponse(`插件 ${pkg.id} 未由社区插件中心托管安装，无法清理缓存`, 400);
      }
      this.cacheClearedByPlugin.add(pkg.id);
      this.notificationStore.recordHubOperation(
        'cache',
        `清理插件缓存：${pkg.name}`,
        `已释放 ${pkg.name} 缓存空间`,
      );
      return jsonResponse({
        ok: true,
        freedBytes: 38_400_000,
        plugin: this.buildPluginInfo(pkg),
      });
    }
    const diagnosticsResponse = this.diagnosticsStore.handle(req, {
      packages: this.packages,
      officialApps: this.officialApps,
      hubVersion: this.updatesStore.getHubVersion(),
      webApps: this.webAppsStore.getWebApps(),
      liveDeveloperMode: () => this.developerModeStore.liveStatus(),
      autoUpdateConfig: this.updatesStore.getAutoUpdateConfig(),
      autoUpdateHistory: this.updatesStore.getAutoUpdateHistory(),
      sources: this.sources,
    });
    if (diagnosticsResponse) return diagnosticsResponse;

    const updatesResponse = this.updatesStore.handle(req, () => this.packages);
    if (updatesResponse) return updatesResponse;

    if (p === '/api/sources' && req.method === 'GET') {
      return jsonResponse({ ok: true, sources: this.sources });
    }
    if (p === '/api/sources/preview' && req.method === 'POST') {
      const body = req.bodyJson<{ url?: string }>();
      const url = String(body.url || '').trim();
      const candidate: DemoSourceItem = {
        id: `src-${Date.now()}`,
        name: '第三方签名社区源 (Demo)',
        url,
        fingerprint: 'SHA256:4a91f0c8e7b2d1650f3a9e8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d3e2f1a0b9c8d',
        enabled: true,
      };
      this.pendingPreviewCandidate = candidate;
      return jsonResponse({ ok: true, source: candidate });
    }
    if (p === '/api/sources/add' && req.method === 'POST') {
      const body = req.bodyJson<{ url?: string; fingerprint?: string }>();
      const item = this.pendingPreviewCandidate ?? {
        id: `src-${Date.now()}`,
        name: '第三方软件源',
        url: String(body.url || 'https://example.com/catalog.json'),
        fingerprint: String(body.fingerprint || 'SHA256:demo'),
        enabled: true,
      };
      if (!this.sources.some((s) => s.url === item.url)) {
        this.sources.push(item);
      }
      this.pendingPreviewCandidate = null;
      return jsonResponse({ ok: true, sources: this.sources });
    }
    if ((p === '/api/sources/enable' || p === '/api/sources/disable') && req.method === 'POST') {
      const body = req.bodyJson<{ id?: string }>();
      const enabled = p.endsWith('/enable');
      this.sources = this.sources.map((s) => (s.id === body.id ? { ...s, enabled } : s));
      return jsonResponse({ ok: true, sources: this.sources });
    }
    if (p === '/api/sources/remove' && req.method === 'POST') {
      const body = req.bodyJson<{ id?: string }>();
      this.sources = this.sources.filter((s) => s.id !== body.id || s.id === 'official');
      return jsonResponse({ ok: true, sources: this.sources });
    }
    if (p === '/api/sources/refresh' && req.method === 'POST') {
      return jsonResponse({ ok: true, sources: this.sources });
    }
    const developerModeResponse = this.developerModeStore.handle(req);
    if (developerModeResponse) return developerModeResponse;

    if (p === '/api/install/preview' && req.method === 'POST') {
      const token = `prev-${Date.now()}`;
      this.manualUploadPreview = {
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
      const targetId = this.manualUploadPreview?.id ?? 'aliyundrivesync';
      const pkg = this.packages.find((x) => x.id === targetId);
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
        this.cacheClearedByPlugin.delete(pkg.id);
        this.notificationStore.recordHubOperation(
          'manual',
          `手动安装插件：${pkg.name}`,
          `已完成 ${pkg.name} (${pkg.version}) 手动安装`,
        );
      }
      this.manualUploadPreview = null;
      return jsonResponse({ ok: true });
    }
    if (p === '/api/install/discard' && req.method === 'POST') {
      this.manualUploadPreview = null;
      return jsonResponse({ ok: true });
    }
    const webAppsResponse = this.webAppsStore.handle(req);
    if (webAppsResponse) return webAppsResponse;

    return errorResponse(`Unsupported hub endpoint: ${req.method} ${p}`, 404);
  }
}
