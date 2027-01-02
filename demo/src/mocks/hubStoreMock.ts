import { diagnosticZip } from './diagnosticZip';
import {
  buildDiagnosticsDownloadEndpoint,
  buildScopedDiagnosticsEndpoint,
  DEFAULT_VIEW_FILTERS,
  type DiagnosticsQuery,
  type DiagnosticsScope,
  type LogSettings,
} from '../../../frontend/src/lib/diagnosticsClient';
import { buildHostPrivilegeChallengeTriplet } from '../../../frontend/src/lib/pluginWorkbenches';
import {
  DEVELOPER_MODE_CLI_BASE,
  type DeveloperModeState,
  type DeveloperModeStatus,
} from '../../../frontend/src/lib/developerModeState';
import type {
  CatalogCategory,
  CatalogPackage,
  OfficialAppItem,
  PluginCleanMode,
  PluginInfoDetail,
} from '../../../frontend/src/lib/pluginCardState';
import type {
  DockerWebCandidate,
  WebAppCardItem,
  WebAppOpenMode,
  WebAppPreset,
  WebAppScheme,
} from '../../../frontend/src/lib/webApps';
import {
  formatBatchTerminalToast,
  isBatchActive,
  type BatchUpdateItem,
  type BatchUpdateSnapshot,
  type UpdateIgnoreMode,
} from '../../../frontend/src/lib/updateCenterState';
import {
  isNotificationActive,
  normalizeNotificationItem,
  sortNotifications,
  type NotificationItem,
} from '../../../frontend/src/lib/notificationCenter';
import {
  dispatchRoutes,
  errorResponse,
  jsonResponse,
  okResponse,
  type DemoEndpointHandler,
  type DemoRequestContext,
  type DemoRouteMap,
} from './types';

const DOCKER_EXTRA_PATHS = ['/data/backup/plugins/dockerctl/compose', '/data/plugin/dockerctl/bin'];

type DemoStoredNotification = NotificationItem & { dismissed: boolean };

type WebAppMutation = Partial<Pick<WebAppCardItem,
  'key' | 'name' | 'summary' | 'openMode' | 'sendForwardedPrefix' | 'autoRedirectOnLan' | 'pinned' | 'container'
>> & {
  target?: Partial<WebAppCardItem['target']>;
  iconPngBase64?: string;
  resetIcon?: boolean;
};

interface DemoSourceItem {
  id: string;
  name: string;
  url: string;
  fingerprint: string;
  enabled: boolean;
}

const CATEGORIES: CatalogCategory[] = [
  { id: 'monitoring', label: '监控运维' },
  { id: 'container', label: '容器服务' },
  { id: 'media', label: '影音录像' },
  { id: 'backup', label: '备份同步' },
  { id: 'files', label: '文件共享' },
  { id: 'download', label: '离线下载' },
];

const OFFICIAL_SIGNER = 'SHA256:9f2c8e1a44d7b0e2196f3a8d10c5e2b79f4a8d3c1e7b905a2d6c8e4b1a3f5d70';
const DEMO_FAVICON_B64 =
  'iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAAGUlEQVR4nGNQKvr2nxLMMGrAqAGjBgwXAwALu4kfBhqRzQAAAABJRU5ErkJggg==';
const RESERVED_PORTS = [18119, 18443, 18080, 9302, 18124, 18127, 9303, 18120, 18123];

const DEMO_WEB_APP_PRESETS: WebAppPreset[] = [
  {
    id: 'portainer',
    label: 'Portainer',
    scheme: 'https',
    defaultPort: 9443,
    entryPath: '/',
    tlsInsecure: true,
    recommendedMode: 'proxy_direct',
    sendForwardedPrefix: false,
    summary: 'Docker 容器与堆栈可视化管理面板',
    note: 'Portainer 默认使用 9443 自签 HTTPS，建议开启「忽略回环自签证书校验」。',
  },
  {
    id: 'jellyfin',
    label: 'Jellyfin',
    scheme: 'http',
    defaultPort: 8096,
    entryPath: '/web/',
    tlsInsecure: false,
    recommendedMode: 'redirect',
    sendForwardedPrefix: false,
    summary: '开源家庭影音库服务器',
    note: '未配置 Base URL 时建议选用局域网直连引导或按需启用反代。',
  },
  {
    id: 'homebridge',
    label: 'Homebridge',
    scheme: 'http',
    defaultPort: 8581,
    entryPath: '/',
    tlsInsecure: false,
    recommendedMode: 'proxy_rewrite_base',
    sendForwardedPrefix: true,
    summary: '智能家居 Apple HomeKit 桥接控制台',
    note: 'Homebridge 默认使用 <base href="/">，建议启用「重写 HTML <base>」。',
  },
];

function mkPkg(
  nowMs: number,
  daysAgo: number | null,
  base: Pick<CatalogPackage, 'id' | 'name' | 'version' | 'category' | 'categoryLabel' | 'port' | 'summary'> &
    Partial<CatalogPackage>,
): CatalogPackage {
  const status = base.status ?? 'installed';
  const isExternal = status === 'external';
  const isNotInstalled = status === 'not_installed';
  return {
    installedVersion: isNotInstalled ? null : (base.installedVersion ?? base.version),
    dataVersion: 1,
    minDataVersion: 1,
    storedDataVersion: isNotInstalled || isExternal ? null : (base.dataVersion ?? 1),
    storedDataVersionExplicit: !isNotInstalled && !isExternal,
    residualData: null,
    status,
    statusLabel:
      status === 'installed'
        ? '已安装'
        : status === 'update_available'
          ? '有新版本可用'
          : status === 'entry_missing'
            ? '部署文件缺失'
            : status === 'external'
              ? '外部安装'
              : '未安装',
    managed: !isNotInstalled && !isExternal,
    icon: `icons/${base.id}.png`,
    signatureStatus: isExternal ? 'thirdParty' : 'official',
    marketPackageAvailable: true,
    sourceId: isExternal ? 'community' : 'official',
    sourceName: isExternal ? '外部渠道' : '内置第一方源',
    entryUrl: isNotInstalled || status === 'entry_missing' ? null : `/demo/${base.id}/`,
    installedAt: daysAgo === null ? null : nowMs - 86400_000 * daysAgo,
    nativeProjected: false,
    nativeProjectionKey: isExternal ? null : `xmhub${base.id}`,
    nativeProjectionAvailable: !isExternal,
    extension: {
      author: 'zhao0349',
      source: 'https://github.com/zhao0349/xiaomi-nas-plugin-hub',
      license: 'GPL-3.0-only',
      minHubVersion: '1.3.4',
      architecture: 'aarch64',
    },
    ...base,
  };
}

function buildInitialPackages(nowMs: number): CatalogPackage[] {
  return [
    mkPkg(nowMs, 14, {
      id: 'devicemanager',
      name: '设备管家',
      version: '1.0.4',
      category: 'monitoring',
      categoryLabel: '监控运维',
      port: 18080,
      nativeProjected: true,
      summary: '实时监测 CPU、内存、存储池、温度风扇与 24 小时历史趋势；支持 SMART 休眠保护与外接 UPS 联动关机。',
    }),
    mkPkg(nowMs, 12, {
      id: 'dockerctl',
      name: 'Docker 控制台',
      version: '1.0.4',
      installedVersion: '1.0.3',
      status: 'update_available',
      category: 'container',
      categoryLabel: '容器服务',
      port: 9302,
      nativeProjected: true,
      summary: '容器启停、重启策略、镜像仓库管理、Docker Compose YAML 编排、受管卷网络与核心系统容器保护。',
    }),
    mkPkg(nowMs, 9, {
      id: 'nvr',
      name: '摄像头录像',
      version: '0.1.6',
      category: 'media',
      categoryLabel: '影音录像',
      port: 18124,
      summary: '支持标准 RTSP/RTSPS 监控拉流、移动侦测与定时录像规则、时间轴连续回放及 MP4 片段导出。',
    }),
    mkPkg(nowMs, 7, {
      id: 'songloft',
      name: '小爱点歌台',
      version: '0.1.13',
      category: 'media',
      categoryLabel: '影音录像',
      port: 18127,
      summary: '将 NAS 无损音乐库直接推送到小米小爱音箱与局域网 DLNA 设备，支持歌单编排与实时进度同步。',
    }),
    mkPkg(nowMs, 6, {
      id: 'pcbackup',
      name: 'PC 备份',
      version: '1.7.5',
      category: 'backup',
      categoryLabel: '备份同步',
      port: 9303,
      summary: '搭配 Windows 伴侣客户端，基于局域网 HTTPS TLS 配对自动同步工作区与照片目录到 NAS。',
    }),
    mkPkg(nowMs, 5, {
      id: 'webdav',
      name: 'WebDAV 文件桥',
      version: '0.2.8',
      category: 'files',
      categoryLabel: '文件共享',
      port: 18120,
      summary: '支持 OpenList/WebDAV 双向定时同步、NAS 沙箱 HTTPS 共享发布以及 DDNS / frp 远程访问配置。',
    }),
    mkPkg(nowMs, 4, {
      id: 'motrix',
      name: 'Motrix 下载',
      version: '0.3.34',
      category: 'download',
      categoryLabel: '离线下载',
      port: 18123,
      summary: '基于受管容器运行高性能 aria2/Motrix 下载引擎，隔离网络与目录权限并提供全局限速调度。',
    }),
    mkPkg(nowMs, null, {
      id: 'aliyundrivesync',
      name: '阿里云盘备份',
      version: '0.1.14',
      dataVersion: 2,
      status: 'not_installed',
      category: 'backup',
      categoryLabel: '备份同步',
      port: 18117,
      summary: '通过阿里云盘开放平台扫码授权，实现 NAS 相册/文档与云端目录的增量同步及双级安全退出。',
    }),
    mkPkg(nowMs, 3, {
      id: '115sync',
      name: '115 云备份',
      version: '0.1.14',
      dataVersion: 2,
      status: 'entry_missing',
      category: 'backup',
      categoryLabel: '备份同步',
      port: 18115,
      summary: '支持 115 开放平台设备扫码授权、多账号任务数据隔离与断点续传，演示一键“修复部署”。',
    }),
    mkPkg(nowMs, 2, {
      id: 'micloudbackup',
      name: '小米云备份',
      version: '1.0.0',
      category: 'backup',
      categoryLabel: '备份同步',
      port: 18128,
      nativeProjectionKey: 'xmhubapp11007',
      summary: '将小米云相册、云录音、云盘、云笔记、通讯录、短信和通话记录备份到 NAS，支持多账号与私密隔离。',
    }),
    mkPkg(nowMs, 8, {
      id: 'qbittorrent',
      name: 'qB 下载',
      version: '0.1.4',
      status: 'external',
      category: 'download',
      categoryLabel: '离线下载',
      port: 18122,
      summary: '面向 PT/BT 场景的 qBittorrent 控制台，提供受管容器管理、出网 NAT 引导、做种统计与限速控制。',
    }),
  ];
}

function buildInitialWebApps(nowMs: number): WebAppCardItem[] {
  const sec = Math.floor(nowMs / 1000);
  return [
    {
      id: 12001,
      key: 'xmhubweb12001',
      name: 'Portainer',
      summary: 'Docker 容器与堆栈可视化管理面板',
      target: { host: '127.0.0.1', scheme: 'https', port: 9443, entryPath: '/', tlsInsecure: true },
      openMode: 'proxy_direct',
      sendForwardedPrefix: false,
      autoRedirectOnLan: true,
      container: { name: '/portainer', image: 'portainer/portainer-ce:2.21.0', composeProject: 'infra' },
      iconVersion: 1,
      pinned: true,
      iconUrl: 'catalog/webapp-icons/xmhubweb12001.png?v=1',
      nativeProjectionUrl: '/plugin/10001/xmhubweb12001/index.html#/',
      lanProxyPreviewUrl: 'web-apps/xmhubweb12001/app/',
      createdAt: sec - 86400 * 3,
      updatedAt: sec - 86400 * 3,
    },
    {
      id: 12002,
      key: 'xmhubweb12002',
      name: 'Jellyfin',
      summary: '开源家庭影音库服务器',
      target: { host: '127.0.0.1', scheme: 'http', port: 8096, entryPath: '/web/', tlsInsecure: false },
      openMode: 'redirect',
      sendForwardedPrefix: false,
      autoRedirectOnLan: true,
      container: { name: '/jellyfin', image: 'jellyfin/jellyfin:10.9.11', composeProject: 'media' },
      iconVersion: 1,
      pinned: true,
      iconUrl: 'catalog/webapp-icons/xmhubweb12002.png?v=1',
      nativeProjectionUrl: '/plugin/10001/xmhubweb12002/index.html#/',
      lanProxyPreviewUrl: null,
      createdAt: sec - 86400 * 2,
      updatedAt: sec - 86400 * 2,
    },
  ];
}

function makeDeveloperMode(state: DeveloperModeState, nowMs: number): DeveloperModeStatus {
  const pendingCode = state === 'PENDING' ? 'XMHUBDEV9' : '';
  return {
    state,
    enabled: state === 'ENABLED',
    pendingCode,
    pendingExpiresAtMs: state === 'PENDING' ? nowMs + 600_000 : null,
    pendingRemainingSec: state === 'PENDING' ? 600 : 0,
    enabledAtMs: state === 'ENABLED' ? nowMs : null,
    expiresAtMs: null,
    enabledVia: state === 'ENABLED' ? 'ssh_approve' : null,
    updatedAtMs: nowMs,
    sshApproveCommand: `${DEVELOPER_MODE_CLI_BASE} approve --code ${pendingCode || '<CODE>'}`,
    sshRequestCommand: `${DEVELOPER_MODE_CLI_BASE} request`,
    sshRevokeCommand: `${DEVELOPER_MODE_CLI_BASE} revoke`,
  };
}

export class HubStoreMock implements DemoEndpointHandler {
  private authenticated = true;
  private authUserId = 'u10001';
  private authTokenSeq = 0;
  private authConfigCorrupted = false;
  private packages: CatalogPackage[] = [];
  private officialApps: OfficialAppItem[] = [];
  private cacheClearedByPlugin = new Set<string>();
  private serviceStatusByPlugin = new Map<string, string>();
  private logSettings: LogSettings = { level: 'INFO', maxFileMiB: 1 };
  private hubVersion = '1.6.1';
  private hubLatestVersion = '1.6.2';
  private lastUpdateCheckAt = Math.floor(Date.now() / 1000) - 600;
  private updateIgnores = new Map<string, { mode: 'version' | 'all'; version?: string; ignoredAt: number }>();
  private batch: BatchUpdateSnapshot | null = null;
  private batchPolls = 0;
  private autoUpdateConfig = { autoUpdateHub: false, autoUpdatePlugins: false, includeThirdPartySources: false };
  private developerMode: DeveloperModeStatus = makeDeveloperMode('DISABLED', Date.now());
  private developerModeListeners = new Set<(state: DeveloperModeState) => void>();
  private sources: DemoSourceItem[] = [];
  private manualUploadPreviewId: string | null = null;
  private webApps: WebAppCardItem[] = [];
  private webAppIcons = new Map<string, string>();
  private nextWebAppId = 12003;
  private notifications = new Map<string, DemoStoredNotification>();
  private notificationSeq = 0;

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
    this.officialApps = [
      { id: 'mi-photos', name: '小米相册', status: 'running', healthy: true, installed: true, version: '3.2.1', system: true },
      { id: 'mi-samba', name: '文件共享 (SMB)', status: 'running', healthy: true, installed: true, version: '2.8.0', system: true },
      { id: 'mi-docker', name: '官方容器', status: 'running', healthy: true, installed: true, version: '24.0.9', system: true },
      { id: 'xunlei', name: '迅雷下载', status: 'running', healthy: true, installed: true, version: '3.18.2', system: false },
      { id: 'mi-dlna', name: '媒体服务 (DLNA)', status: 'stopped', healthy: false, installed: true, version: '1.9.4', system: true },
    ];
    this.cacheClearedByPlugin.clear();
    this.serviceStatusByPlugin.clear();
    this.logSettings = { level: 'INFO', maxFileMiB: 1 };
    this.hubVersion = '1.6.1';
    this.hubLatestVersion = '1.6.2';
    this.lastUpdateCheckAt = Math.floor(nowMs / 1000) - 600;
    this.updateIgnores.clear();
    this.batch = null;
    this.autoUpdateConfig = { autoUpdateHub: false, autoUpdatePlugins: false, includeThirdPartySources: false };
    this.setDeveloperMode(makeDeveloperMode('DISABLED', nowMs));
    this.sources = [
      {
        id: 'official',
        name: '内置第一方源 (GitHub Releases)',
        url: 'https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases',
        fingerprint: OFFICIAL_SIGNER,
        enabled: true,
      },
    ];
    this.manualUploadPreviewId = null;
    this.webApps = buildInitialWebApps(nowMs);
    this.webAppIcons.clear();
    this.nextWebAppId = 12003;
    this.notifications.clear();
    this.notificationSeq = 0;
  }

  private setDeveloperMode(next: DeveloperModeStatus): void {
    const prev = this.developerMode.state;
    this.developerMode = next;
    if (prev !== next.state) {
      for (const listener of this.developerModeListeners) listener(next.state);
    }
  }

  getDeveloperModeState(): DeveloperModeState {
    const deadline = this.developerMode.pendingExpiresAtMs;
    if (deadline) {
      this.developerMode.pendingRemainingSec = Math.ceil((deadline - Date.now()) / 1000);
      if (this.developerMode.pendingRemainingSec <= 0) this.setDeveloperMode(makeDeveloperMode('DISABLED', Date.now()));
    }
    return this.developerMode.state;
  }

  subscribeDeveloperMode(listener: (state: DeveloperModeState) => void): () => void {
    this.developerModeListeners.add(listener);
    return () => this.developerModeListeners.delete(listener);
  }

  approveDeveloperModeForDemo(): DeveloperModeStatus {
    if (this.getDeveloperModeState() === 'PENDING') this.setDeveloperMode(makeDeveloperMode('ENABLED', Date.now()));
    return { ...this.developerMode };
  }

  setAuthConfigCorrupted(corrupted: boolean): void {
    this.authConfigCorrupted = Boolean(corrupted);
  }

  getCatalogPackages(): readonly CatalogPackage[] {
    return this.packages;
  }

  getWebApps(): readonly WebAppCardItem[] {
    return this.webApps;
  }

  getWebAppIconDataUrl(key: string): string | null {
    const raw = this.webAppIcons.get(key);
    return raw ? `data:image/png;base64,${raw}` : null;
  }

  private listVisibleNotifications(): NotificationItem[] {
    const visible: NotificationItem[] = [];
    for (const { dismissed, ...item } of this.notifications.values()) {
      if (!dismissed) visible.push(item);
    }
    return sortNotifications(visible);
  }

  private upsertNotification(raw: Record<string, unknown>, nowMs = Date.now()): NotificationItem | null {
    const id = typeof raw.id === 'string' ? raw.id.trim() : '';
    const ownerPluginId = typeof raw.ownerPluginId === 'string' ? raw.ownerPluginId.trim() : '';
    if (!id || !ownerPluginId) return null;
    const existing = this.notifications.get(id);
    if (existing && existing.ownerPluginId !== ownerPluginId) return null;
    const normalized = normalizeNotificationItem({
      ...raw,
      id,
      ownerPluginId,
      ownerLabel: typeof raw.ownerLabel === 'string' && raw.ownerLabel.trim() ? raw.ownerLabel.trim() : ownerPluginId,
      createdAtMs: existing?.createdAtMs ?? nowMs,
      updatedAtMs: nowMs,
      finishedAtMs: raw.status === 'queued' || raw.status === 'running' || raw.status === 'notice' ? null : nowMs,
    });
    if (!normalized) return null;
    const dismissed = Boolean(existing?.dismissed && !isNotificationActive(normalized) && existing.status === normalized.status);
    this.notifications.set(id, { ...normalized, dismissed });
    return normalized;
  }

  publishPluginNotification(payload: Record<string, unknown>): void {
    this.upsertNotification(payload);
  }

  removePluginNotification(id: string, owner: string): boolean {
    return this.notifications.get(id)?.ownerPluginId === owner && this.notifications.delete(id);
  }

  private applyCleanup(pkg: CatalogPackage, mode: PluginCleanMode): void {
    const hasConfig = mode === 'none';
    const hasAllOnly = pkg.id === 'dockerctl' && mode !== 'all';
    pkg.retainedOnly = pkg.marketPackageAvailable === false && (hasConfig || hasAllOnly);
    pkg.storedDataVersion = hasConfig ? pkg.dataVersion ?? 1 : null;
    pkg.storedDataVersionExplicit = hasConfig;
    const statePath = pkg.id === 'devicemanager' ? '/data/plugin/xiaomi-device-manager/state' : `/data/backup/plugins/${pkg.id}/state`;
    pkg.residualData = hasConfig || hasAllOnly ? {
      present: true, hasConfig, hasAllOnly, isExternal: false,
      configPaths: hasConfig ? [statePath, ...(pkg.id === 'motrix' ? ['/data/plugin/motrix/engine-config'] : [])] : [],
      extraAllPaths: hasAllOnly ? DOCKER_EXTRA_PATHS : [],
      storedDataVersion: pkg.storedDataVersion, dataVersionExplicit: hasConfig,
      highestVersion: hasConfig ? pkg.installedVersion : null, requiredCleanModeForReset: 'config',
    } : null;
    if (!pkg.residualData && pkg.marketPackageAvailable === false) this.packages = this.packages.filter(p => p !== pkg);
  }

  private buildPluginInfo(pkg: CatalogPackage): PluginInfoDetail {
    const isInstalled = pkg.status !== 'not_installed';
    const isManagedInstalled = pkg.managed && isInstalled;
    const isExternal = pkg.status === 'external';
    const cacheCleared = this.cacheClearedByPlugin.has(pkg.id);
    const dataDirs = pkg.residualData ? [...pkg.residualData.configPaths, ...pkg.residualData.extraAllPaths]
      : isManagedInstalled ? [`/data/backup/plugins/${pkg.id}/state`, ...(pkg.id === 'dockerctl' ? DOCKER_EXTRA_PATHS : [])] : [];
    const appBytes = isManagedInstalled ? 62_400_000 : 0;
    const cacheBytes = isManagedInstalled && !cacheCleared ? 38_400_000 : 0;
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
      installSource: isExternal ? '外部渠道安装（只读）' : pkg.sourceName || '内置第一方源',
      signatureVerified: !isExternal && pkg.signatureStatus === 'official',
      signatureStatus: isExternal ? null : (pkg.signatureStatus ?? null),
      signerFingerprint: isExternal ? null : OFFICIAL_SIGNER,
      marketPackageAvailable: pkg.marketPackageAvailable ?? true,
      port: pkg.port,
      service: isManagedInstalled ? `xmhub-${pkg.id}.service` : null,
      serviceStatus: isExternal
        ? 'external'
        : isInstalled
          ? (this.serviceStatusByPlugin.get(pkg.id) ?? 'active')
          : 'not_installed',
      unixSocket: isManagedInstalled && ['webdav', 'songloft'].includes(pkg.id) ? `/run/xmhub/${pkg.id}.sock` : null,
      nativeProjected: isManagedInstalled && Boolean(pkg.nativeProjected),
      nativeProjectionAvailable: isManagedInstalled && Boolean(pkg.nativeProjectionAvailable),
      nativeProjectionKey: isManagedInstalled && pkg.nativeProjected ? (pkg.nativeProjectionKey ?? null) : null,
      nativeProjectionUrl: isManagedInstalled && pkg.nativeProjected ? `/plugin/10001/pluginhub/apps/${pkg.id}/` : null,
      installDir: isManagedInstalled ? `/data/plugin/${pkg.id}/src` : null,
      dataDirs,
      externalUserDataNote: '用户数据目录位于数据池 /nas/pool0/u10001/data，卸载插件时默认保留。',
      canClearCache: isManagedInstalled && !cacheCleared,
      storage: isManagedInstalled || pkg.residualData?.present
        ? {
            totalBytes: appBytes + 24_000_000 + cacheBytes,
            appBytes,
            dataBytes: 24_000_000,
            cacheBytes,
            truncated: false,
            appPaths: isManagedInstalled ? [`/data/plugin/${pkg.id}/src`] : [],
            dataPaths: dataDirs,
            cachePaths: isManagedInstalled ? [`/data/plugin/${pkg.id}/cache`] : [],
            externalUserDataExcluded: true,
            externalUserDataNote: '不包含用户个人数据目录。',
            managedContainer: null,
          }
        : null,
    };
  }

  private catalogPackage(pkg: CatalogPackage): CatalogPackage {
    if (!pkg.managed || !pkg.installedVersion) return pkg;
    const ignoreRule = this.updateIgnores.get(`plugin:${pkg.id}`);
    const ignored = pkg.status === 'update_available' && (ignoreRule?.mode === 'all' || ignoreRule?.version === pkg.version);
    return {
      ...pkg, ignoreRule, serviceStatus: this.serviceStatusByPlugin.get(pkg.id) ?? 'active',
      ...(ignored ? { status: 'installed', statusLabel: '已安装', updateIgnored: true, rawUpdateAvailable: true } : {}),
    };
  }

  private buildUpdatesSnapshot() {
    const hubHasUpdate = this.hubLatestVersion !== this.hubVersion;
    const hubRule = this.updateIgnores.get('hub') ?? null;
    const plugins = this.packages
      .filter((pkg) => pkg.managed && Boolean(pkg.installedVersion))
      .map((pkg) => {
        const installedVersion = String(pkg.installedVersion);
        const hasUpdate = pkg.version !== installedVersion;
        const rule = this.updateIgnores.get(`plugin:${pkg.id}`) ?? null;
        const ignored = Boolean(rule && (rule.mode === 'all' || rule.version === pkg.version));
        return {
          targetKey: `plugin:${pkg.id}`,
          id: pkg.id,
          name: pkg.name,
          icon: pkg.icon,
          categoryLabel: pkg.categoryLabel,
          installedVersion,
          latestVersion: pkg.version,
          sourceId: pkg.sourceId || 'official',
          sourceName: pkg.sourceName || '内置第一方源',
          sourceIssue: null,
          signatureStatus: pkg.signatureStatus ?? 'official',
          hasUpdate,
          ignored,
          ignoreRule: rule,
          suppressed: false,
          eligible: hasUpdate,
          ineligibleReason: '',
          requiresHubUpgrade: false,
          canCheck: true,
        };
      });
    const hubIgnored = Boolean(hubRule && (hubRule.mode === 'all' || hubRule.version === this.hubLatestVersion));
    const badgeCount = (hubHasUpdate && !hubIgnored ? 1 : 0) + plugins.filter((p) => p.hasUpdate && !p.ignored).length;
    const nowSec = Math.floor(Date.now() / 1000);
    const autoEnabled = this.autoUpdateConfig.autoUpdateHub || this.autoUpdateConfig.autoUpdatePlugins;
    const lastOutcome = {
      timestamp: nowSec - 2 * 86400, targetType: 'plugin', targetId: 'webdav', targetName: 'WebDAV 文件桥',
      fromVersion: '0.2.1', toVersion: '0.2.2', status: 'succeeded', reason: '空闲时段自动更新成功',
    };
    return {
      ok: true,
      checking: false,
      lastCheckedAt: this.lastUpdateCheckAt,
      badgeCount,
      sourceError: null,
      hub: {
        targetKey: 'hub' as const,
        id: 'hub' as const,
        name: 'Hub 本体',
        currentVersion: this.hubVersion,
        latestVersion: this.hubLatestVersion,
        status: hubHasUpdate ? ('available' as const) : ('up_to_date' as const),
        message: '',
        error: null,
        checkedAt: this.lastUpdateCheckAt,
        refreshing: false,
        hasUpdate: hubHasUpdate,
        ignored: hubIgnored,
        ignoreRule: hubRule,
        suppressed: false,
        autoUpdateAllowed: true,
        eligible: hubHasUpdate,
        ineligibleReason: '',
        canCheck: true,
      },
      plugins,
      batch: this.batch,
      auto: {
        config: { ...this.autoUpdateConfig },
        idleProfile: {
          learning: false,
          sampleHours: 72,
          requiredSampleHours: 48,
          windowHours: [3, 4, 5],
          windowLabel: '03:00 - 06:00',
          currentlyIdle: true,
          idleReason: '',
        },
        lastCheckAt: nowSec - 3600 * 8,
        nextCheckAt: autoEnabled ? nowSec + 3600 * 10 : null,
        summary: { text: autoEnabled ? '已识别偏好空闲时段 03:00 - 06:00' : '自动更新未开启', lastOutcome },
        pausedTargets: [],
        history: [lastOutcome],
      },
    };
  }

  private startBatch(targets: string[]): Response {
    if (isBatchActive(this.batch)) return errorResponse('已有批量更新正在进行中', 409);
    const { hub, plugins } = this.buildUpdatesSnapshot();
    const items = [hub, ...plugins]
      .filter((item) => item.eligible && !item.ignored && targets.includes(item.targetKey))
      .map<BatchUpdateItem>((item, i) => ({
        targetKey: item.targetKey, targetType: item.id === 'hub' ? 'hub' : 'plugin', targetId: item.id, name: item.name,
        sourceId: 'sourceId' in item ? item.sourceId : 'official',
        sourceName: 'sourceName' in item ? item.sourceName : '内置第一方源',
        fromVersion: 'currentVersion' in item ? item.currentVersion : item.installedVersion, toVersion: item.latestVersion,
        status: i === 0 ? 'running' : 'queued', stage: i === 0 ? '正在更新' : '排队中',
        detail: '', percent: null, progressMode: 'indeterminate',
      }));
    if (!items.length) return errorResponse('请至少选择一项可用更新');
    const now = Math.floor(Date.now() / 1000);
    const withHub = items[0].targetType === 'hub';
    this.batchPolls = 0;
    this.batch = {
      batchId: `demo-batch-${++this.notificationSeq}`, status: withHub ? 'waiting_hub_restart' : 'running',
      createdAt: now, updatedAt: now, finishedAt: null, cancelRequested: false, currentTarget: items[0].targetKey,
      hubFromVersion: withHub ? hub.currentVersion : null, hubTargetVersion: withHub ? hub.latestVersion : null, items,
    };
    this.publishBatch(this.batch);
    return jsonResponse(this.buildUpdatesSnapshot(), 202);
  }

  private finishBatch(cancelled: boolean): void {
    const batch = this.batch;
    if (!batch || !isBatchActive(batch)) return;
    batch.status = cancelled ? 'cancelled' : 'completed';
    batch.cancelRequested = cancelled;
    batch.currentTarget = null;
    batch.updatedAt = batch.finishedAt = Math.floor(Date.now() / 1000);
    for (const item of batch.items) {
      item.status = cancelled ? 'cancelled' : 'succeeded';
      item.stage = cancelled ? '已取消' : '已完成';
      if (cancelled) continue;
      item.percent = 100;
      item.progressMode = 'determinate';
      if (item.targetType === 'hub') this.hubVersion = item.toVersion;
      else {
        const pkg = this.packages.find((p) => p.id === item.targetId);
        if (pkg) Object.assign(pkg, { installedVersion: item.toVersion, status: 'installed', statusLabel: '已安装' });
      }
    }
    this.publishBatch(batch);
  }

  private publishBatch(batch: BatchUpdateSnapshot): void {
    const active = isBatchActive(batch);
    this.upsertNotification({
      id: `hub:batch-update:${batch.batchId}`, ownerPluginId: 'hub', ownerLabel: '插件中心',
      title: active ? `正在批量更新（共 ${batch.items.length} 项）` : formatBatchTerminalToast(batch),
      status: active ? 'running' : 'succeeded', stage: batch.items[0].stage, progressMode: 'indeterminate',
      actionKind: active ? 'hub_cancel_batch_update' : null, actionTarget: active ? batch.batchId : null,
    });
  }

  private buildDiagnosticsPayload(includeLogs: boolean, windowMinutes: number, pluginIds: string[], fullLogs = false) {
    const selected = this.packages.filter((p) => p.managed && p.installedVersion && (!pluginIds.length || pluginIds.includes(p.id)));
    if (pluginIds.some((id) => !selected.some((p) => p.id === id))) return null;
    const unit = pluginIds.length ? `xmhub-${pluginIds[0]}.service` : 'xiaomi-plugin-hub.service';
    const generatedAt = new Date().toISOString();
    return {
      schemaVersion: 2,
      generatedAt,
      ...(pluginIds.length === 1 ? { scope: { pluginId: pluginIds[0] } } : {}),
      options: { includeLogs, windowMinutes, fullLogs, maxBytes: fullLogs ? 16 * 1024 ** 2 : 512 * 1024 },
      truncated: false,
      truncationReasons: [],
      sectionStatus: { plugins: 'ok', logs: includeLogs ? 'ok' : 'skipped' },
      reviewNotice: '以下为演示模式合成诊断样本，不含真实 NAS 敏感信息。',
      ...(!pluginIds.length ? {
        host: { architecture: 'aarch64', uptimeSec: 86400, pool0Mounted: true, memory: { totalBytes: 8 * 1024 ** 3, availableBytes: 3 * 1024 ** 3 } },
        preflight: { checks: [] },
      } : {}),
      hub: {
        version: this.hubVersion,
        ...(!pluginIds.length ? {
          developerMode: { enabled: this.developerMode.enabled },
          marketSources: this.sources.map(({ id, name, enabled }) => ({ id, name, enabled })),
          filesPresence: { webAppsJson: true },
          webApps: { count: this.webApps.length, pinnedCount: this.webApps.filter(a => a.pinned).length },
          nativeProjectionKeys: [...selected.filter(p => p.nativeProjected).map(p => p.nativeProjectionKey), ...this.webApps.map(a => a.key)],
          unixSocket: { path: '/run/xiaomi-plugin-hub/http.sock', present: true, mode: '0660', group: 'www-data', proxyUser: 'www-data', proxyAccessible: true },
        } : {}),
      },
      plugins: {
        packages: selected.map((pkg) => ({
          id: pkg.id,
          name: pkg.name,
          installedVersion: pkg.installedVersion,
          managed: true,
          service: `xmhub-${pkg.id}.service`,
          status: pkg.status,
          serviceStatus: { activeState: this.serviceStatusByPlugin.get(pkg.id) ?? 'active', allowed: true },
          unixSocket: { path: `/run/xmhub-${pkg.id}/http.sock`, present: true, mode: '0600', group: 'root', proxyUser: 'root', proxyAccessible: true },
        })),
      },
      logs: {
        enabled: includeLogs,
        windowMinutes,
        unitsQueried: !includeLogs ? [] : pluginIds.length ? [unit] : [unit, 'syslog:xiaomi-plugin-hub-restore'],
        entries: includeLogs
          ? [{ timestamp: generatedAt, unit, priority: '6', message: 'event=service_started' }]
          : [],
        persistentFilesRead: includeLogs && !pluginIds.length ? ['hub.log'] : [],
        persistentEntries: includeLogs && !pluginIds.length
          ? [{ timestamp: generatedAt, service: 'hub', level: 'INFO', priority: '6', file: 'hub.log', message: 'event=service_started' }]
          : [],
        persistentOmittedFiles: [],
        droppedUnsafeCount: 0,
        omittedUnits: [],
      },
    };
  }

  private handleDiagnostics(req: DemoRequestContext, prepareDownload: boolean): Response {
    const scoped = prepareDownload ? req.bodyJson<Partial<DiagnosticsQuery>>() : null;
    const scope = scoped?.scope ?? req.searchParams.get('scope');
    const preview = !prepareDownload && req.path === '/api/diagnostics';

    if (scope !== null) {
      if (!['overview', 'all', 'plugins'].includes(scope)) {
        return errorResponse('范围无效', 400, { errorCode: 'INVALID_REQUEST' });
      }
      const pluginIds =
        scope === 'plugins'
          ? (scoped?.pluginIds ?? (req.searchParams.get('pluginIds') || '').split(',').filter(Boolean))
          : [];
      if (scope === 'plugins' && (!Array.isArray(pluginIds) || !pluginIds.length)) {
        return errorResponse('请至少选择一个插件', 400, { errorCode: 'INVALID_REQUEST' });
      }
      const windowMinutes = Number(scoped?.windowMinutes ?? req.searchParams.get('windowMinutes') ?? 60);
      const includeLogs = scope !== 'overview';
      const base = this.buildDiagnosticsPayload(includeLogs, windowMinutes, pluginIds);
      if (!base) return errorResponse('找不到受管插件', 404, { errorCode: 'PLUGIN_NOT_FOUND' });
      const now = Date.parse(base.generatedAt);
      const sources = includeLogs
        ? [...(scope === 'all' ? [{ id: 'hub', label: 'Hub' }] : []), ...base.plugins.packages.map((p) => ({ id: p.id, label: p.name }))]
        : [];
      // Enough samples for the all-sources preview to offer a second page.
      const entries = Array.from({ length: 32 }, (_, i) => sources.map(({ id }) => ({
        source: id, timestamp: new Date(now - i * 1000).toISOString(),
        level: i % 5 ? 'info' : 'warning', priority: i % 5 ? '6' : '4',
        message: i % 5 ? 'event=service_started' : 'event=retry_scheduled', truncated: false,
      }))).flat();
      const filters = req.searchParams;
      const keyword = filters.get('keyword')?.toLowerCase();
      const filtered = preview ? entries.filter((log) =>
        (!filters.has('source') || filters.get('source') === log.source) &&
        (!filters.has('level') || filters.get('level') === 'all' || filters.get('level') === log.level) &&
        (!keyword || log.message.includes(keyword)) &&
        (!filters.has('from') || Date.parse(log.timestamp) >= Date.parse(filters.get('from')!)) &&
        (!filters.has('to') || Date.parse(log.timestamp) <= Date.parse(filters.get('to')!))
      ) : entries;
      const cursor = preview ? Number(filters.get('cursor') ?? 0) : 0;
      if (!Number.isInteger(cursor) || cursor < 0) return errorResponse('分页范围无效');
      const pageSize = 200;
      const nextCursor = cursor + pageSize < filtered.length ? String(cursor + pageSize) : null;
      const report = {
        ...base,
        schemaVersion: 3,
        scope: { kind: scope, pluginIds },
        options: { includeLogs, windowMinutes, maxBytes: 256 * 1024, maxRawBytes: 64 * 1024 * 1024 },
        logs: {
          enabled: includeLogs,
          windowMinutes,
          entries: preview ? filtered.slice(cursor, cursor + pageSize) : entries,
          sources,
          droppedUnsafeCount: 0,
          omittedUnits: [],
          persistentOmittedFiles: [],
          truncatedRecordCount: 0,
          unknownTimestampCount: 0,
        },
        ...(preview ? { pagination: {
          page: Math.floor(cursor / pageSize) + 1, pageSize, totalEntries: filtered.length, hasMore: !!nextCursor, nextCursor,
        } } : {}),
      };
      const filename = `xiaomi-nas-plugin-hub-demo-diagnostics-${scope}.zip`;
      if (preview) {
        return okResponse({
          filename,
          diagnostics: report,
          downloadBridge: { androidNormalDownload: false, windowsMicroApp: false, browserHttp: true },
        });
      }
      const zip = diagnosticZip({
        'diagnostics.json': `${JSON.stringify(report, null, 2)}\n`,
        'diagnostics.txt': `Generated: ${base.generatedAt} | Scope: ${scope}\n` +
          entries.map((log) => `${log.timestamp} [${log.level}] [${log.source}] ${log.message}`).join('\n'),
      });
      if (prepareDownload) {
        return okResponse({
          fileServicePath: `/pool0/data/PluginHub-Exports/diagnostics/${filename}`,
          filename,
          size: zip.byteLength,
          mtime: Math.floor(Date.now() / 1000),
          mimeType: 'application/zip',
          browserDownloadUrl: buildScopedDiagnosticsEndpoint(
            { ...DEFAULT_VIEW_FILTERS, scope: scope as DiagnosticsScope, pluginIds, windowMinutes },
            true,
          ),
        });
      }
      return new Response(zip, {
        status: 200,
        headers: { 'Content-Type': 'application/zip', 'Content-Disposition': `attachment; filename="${filename}"` },
      });
    }

    const body = prepareDownload ? req.bodyJson<{ pluginId?: string; includeLogs?: boolean; windowMinutes?: number }>() : undefined;
    const pluginId = body ? body.pluginId : (req.searchParams.get('pluginId') ?? undefined);
    const includeLogs = body ? body.includeLogs === true : req.searchParams.get('includeLogs') === '1';
    const windowMinutes = Number(body?.windowMinutes ?? req.searchParams.get('windowMinutes') ?? 60) || 60;
    if (pluginId !== undefined && (typeof pluginId !== 'string' || !pluginId.trim())) return errorResponse('插件范围无效');
    const report = this.buildDiagnosticsPayload(includeLogs, windowMinutes, pluginId ? [pluginId] : [], !preview && includeLogs);
    if (!report) return errorResponse('找不到已安装的受管插件', 404, { errorCode: 'PLUGIN_NOT_FOUND' });
    const filename = `xiaomi-nas-plugin-hub-demo-diagnostics${pluginId ? `-${pluginId}` : ''}.json`;
    if (preview) {
      return okResponse({
        filename,
        diagnostics: report,
        downloadBridge: { androidNormalDownload: false, windowsMicroApp: false, browserHttp: true },
      });
    }
    const text = `${JSON.stringify(report, null, 2)}\n`;
    if (prepareDownload) {
      return okResponse({
        fileServicePath: `/pool0/data/PluginHub-Exports/diagnostics/${filename}`,
        filename,
        size: new TextEncoder().encode(text).length,
        mtime: Math.floor(Date.now() / 1000),
        mimeType: 'application/json',
        browserDownloadUrl: buildDiagnosticsDownloadEndpoint(includeLogs, windowMinutes, pluginId),
      });
    }
    return new Response(text, {
      status: 200,
      headers: { 'Content-Type': 'application/json; charset=utf-8', 'Content-Disposition': `attachment; filename="${filename}"` },
    });
  }

  private readonly routes: DemoRouteMap = {
    'GET /api/auth/security': () =>
      this.authConfigCorrupted
        ? okResponse({ customPasswordConfigured: false, corrupted: true, error: '管理密码记录损坏，请重新设置密码' })
        : okResponse({ customPasswordConfigured: true }),

    'POST /api/auth/password': (req) => {
      const body = req.bodyJson<{ newPassword?: string; confirmPassword?: string }>();
      if (String(body.newPassword || '').trim().length < 12) return errorResponse('新密码至少需要 12 个字符', 400);
      if (body.newPassword !== body.confirmPassword) return errorResponse('两次输入的新密码不一致', 400);
      this.authConfigCorrupted = false;
      this.authTokenSeq += 1;
      return okResponse({ sessionToken: `demo-hub-session-${this.authTokenSeq}`, csrfToken: `demo-hub-csrf-${this.authTokenSeq}` });
    },

    'GET /api/catalog': () =>
      okResponse({
        catalog: {
          categories: CATEGORIES,
          packages: this.packages.map((pkg) => this.catalogPackage(pkg)),
          officialApps: this.officialApps,
        },
        operations: [],
      }),

    'GET /api/operations': () => okResponse({ operations: [] }),

    'GET /api/notifications': () =>
      okResponse({ notifications: this.listVisibleNotifications(), serverNowMs: Date.now(), csrfToken: 'demo-hub-csrf' }),

    'POST /api/notifications/upsert': (req) => {
      const item = this.upsertNotification(req.bodyJson<Record<string, unknown>>());
      if (!item) return errorResponse('通知内容格式无效', 400);
      return okResponse({ notification: item, notifications: this.listVisibleNotifications(), serverNowMs: Date.now() });
    },

    'POST /api/notifications/heartbeat': (req) => {
      const body = req.bodyJson<{ id?: string }>();
      const rec = body.id ? this.notifications.get(body.id) : undefined;
      return okResponse({ alive: Boolean(rec && isNotificationActive(rec) && !rec.dismissed) });
    },

    'POST /api/notifications/remove': (req) => {
      const body = req.bodyJson<{ id?: string; ownerPluginId?: string }>();
      if (!body.id || !body.ownerPluginId) return errorResponse('请选择要移除的通知');
      const removed = this.removePluginNotification(body.id, body.ownerPluginId);
      return okResponse({ removed, notifications: this.listVisibleNotifications(), serverNowMs: Date.now() });
    },

    'POST /api/notifications/dismiss': (req) => {
      const body = req.bodyJson<{ id?: string; clearFinished?: boolean }>();
      if (!body.clearFinished && !body.id) return errorResponse('请选择要清除的通知');
      let dismissedCount = 0;
      if (body.clearFinished) {
        for (const rec of this.notifications.values()) {
          if (!rec.dismissed && !isNotificationActive(rec)) {
            rec.dismissed = true;
            dismissedCount += 1;
          }
        }
      } else if (body.id) {
        const rec = this.notifications.get(body.id);
        if (rec && isNotificationActive(rec)) {
          return errorResponse('进行中的通知暂不可清除', 409, { errorCode: 'NOTIFICATION_ACTIVE' });
        }
        if (rec && !rec.dismissed) {
          rec.dismissed = true;
          dismissedCount = 1;
        }
      }
      return okResponse({ dismissedCount, notifications: this.listVisibleNotifications(), serverNowMs: Date.now() });
    },

    'POST /api/install': (req) => {
      const body = req.bodyJson<{ id?: string; pluginId?: string }>();
      const pkg = this.packages.find((x) => x.id === (body.id ?? body.pluginId));
      if (!pkg) return errorResponse('未找到目标插件包', 404);
      if (pkg.status === 'external') return errorResponse('外部安装插件暂不支持在本中心覆盖安装', 409);
      Object.assign(pkg, {
        status: 'installed',
        statusLabel: '已安装',
        managed: true,
        installedVersion: pkg.version,
        entryUrl: `/demo/${pkg.id}/`,
        installedAt: pkg.installedAt ?? Date.now(),
        storedDataVersion: pkg.dataVersion ?? 1,
        storedDataVersionExplicit: true,
        retainedOnly: false,
        residualData: null,
      });
      this.upsertNotification({
        id: `hub:op:install-${++this.notificationSeq}`,
        ownerPluginId: 'hub',
        ownerLabel: '插件中心',
        title: `安装插件：${pkg.name}`,
        status: 'succeeded',
        stage: '已完成',
        progressMode: 'determinate',
        percent: 100,
        detail: `已完成 ${pkg.name} (${pkg.version}) 部署`,
      });
      return okResponse({ package: pkg });
    },

    'POST /api/uninstall': (req) => {
      const body = req.bodyJson<{ id?: string; pluginId?: string; cleanMode?: PluginCleanMode; confirmClean?: boolean }>();
      const pkg = this.packages.find((x) => x.id === (body.id ?? body.pluginId));
      if (!pkg) return errorResponse('未找到目标插件', 404);
      if (pkg.status === 'external') return errorResponse('外部安装插件需由原安装渠道卸载', 400);
      if (!pkg.managed) return errorResponse('插件未安装', 409);
      const mode = body.cleanMode ?? 'none';
      if (mode !== 'none' && !body.confirmClean) return errorResponse('请先确认清理数据', 409);
      this.applyCleanup(pkg, mode);
      for (const notice of this.notifications.values()) {
        if (notice.ownerPluginId === pkg.id) this.notifications.delete(notice.id);
      }
      this.upsertNotification({
        id: `hub:op:uninstall-${++this.notificationSeq}`, ownerPluginId: 'hub', ownerLabel: '插件中心',
        title: `卸载插件：${pkg.name}`, status: 'succeeded', stage: '已完成', progressMode: 'determinate', percent: 100,
      });
      this.updateIgnores.delete(`plugin:${pkg.id}`);
      this.serviceStatusByPlugin.delete(pkg.id);
      this.cacheClearedByPlugin.delete(pkg.id);
      Object.assign(pkg, {
        status: 'not_installed',
        statusLabel: '未安装',
        managed: false,
        installedVersion: null,
        entryUrl: null,
        installedAt: null,
        nativeProjected: false,
      });
      return okResponse({});
    },

    'POST /api/plugin/clean-data': (req) => {
      const body = req.bodyJson<{ id?: string; cleanMode?: 'config' | 'all'; confirmClean?: boolean }>();
      const pkg = this.packages.find((x) => x.id === body.id);
      if (!pkg) return errorResponse('未找到目标插件', 404);
      if (pkg.status === 'external') return errorResponse('插件由外部渠道安装，无法清理', 409);
      if (pkg.managed || !pkg.residualData || !body.confirmClean) return errorResponse('请确认清理已卸载插件的残留数据', 409);
      const mode = body.cleanMode ?? 'config';
      this.applyCleanup(pkg, mode);
      return okResponse({ id: pkg.id, cleanMode: mode, residualData: pkg.residualData });
    },

    'POST /api/install/cancel': () => okResponse({}),

    'POST /api/native-projection': (req) => {
      const body = req.bodyJson<{ id?: string; enabled?: boolean }>();
      const pkg = this.packages.find((x) => x.id === body.id);
      if (pkg) pkg.nativeProjected = Boolean(body.enabled);
      return okResponse({ package: pkg ?? null });
    },

    'GET /api/plugin/info': (req) => {
      const pkg = this.packages.find((x) => x.id === req.searchParams.get('id'));
      return pkg ? okResponse({ plugin: this.buildPluginInfo(pkg) }) : errorResponse('未找到插件', 404);
    },

    'POST /api/plugin/start': (req) => this.handleServiceControl(req, 'active'),
    'POST /api/plugin/stop': (req) => this.handleServiceControl(req, 'inactive'),
    'POST /api/plugin/restart': (req) => this.handleServiceControl(req, 'active'),

    'POST /api/plugin/clear-cache': (req) => {
      const body = req.bodyJson<{ id?: string }>();
      const pkg = this.packages.find((x) => x.id === body.id);
      if (!pkg) return errorResponse('未找到目标插件', 404);
      if (!pkg.managed) return errorResponse('无法清理未托管插件的缓存');
      const freedBytes = this.buildPluginInfo(pkg).storage?.cacheBytes ?? 0;
      this.cacheClearedByPlugin.add(pkg.id);
      return okResponse({ freedBytes, plugin: this.buildPluginInfo(pkg) });
    },

    'GET /api/log-settings': () =>
      okResponse({ settings: this.logSettings, defaults: { level: 'INFO', maxFileMiB: 1 }, limits: { minFileMiB: 1, maxFileMiB: 8 } }),

    'POST /api/log-settings': (req) => {
      const settings = req.bodyJson<LogSettings>();
      if (!['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'].includes(settings.level) || !Number.isInteger(settings.maxFileMiB) || settings.maxFileMiB < 1 || settings.maxFileMiB > 8) {
        return errorResponse('日志设置无效', 400, { errorCode: 'INVALID_REQUEST' });
      }
      this.logSettings = settings;
      return okResponse({ settings: this.logSettings, defaults: { level: 'INFO', maxFileMiB: 1 }, limits: { minFileMiB: 1, maxFileMiB: 8 } });
    },

    'GET /api/diagnostics': (req) => this.handleDiagnostics(req, false),
    'GET /api/diagnostics/download': (req) => this.handleDiagnostics(req, false),
    'POST /api/diagnostics/prepare-download': (req) => this.handleDiagnostics(req, true),

    'GET /api/updates': () => {
      // Keep the first UI poll cancellable, then complete without a background timer.
      if (isBatchActive(this.batch) && ++this.batchPolls >= 2) this.finishBatch(false);
      return jsonResponse(this.buildUpdatesSnapshot());
    },
    'POST /api/updates/check': (req) => {
      const { target, clearPermanentIgnore } = req.bodyJson<{ target?: string; clearPermanentIgnore?: boolean }>();
      this.lastUpdateCheckAt = Math.floor(Date.now() / 1000);
      if (!target) return jsonResponse(this.buildUpdatesSnapshot());
      if (this.updateIgnores.get(target)?.mode === 'all') {
        if (!clearPermanentIgnore) return errorResponse('请先确认取消永久忽略', 409, { errorCode: 'PERMANENT_IGNORE_ACTIVE' });
        this.updateIgnores.delete(target);
      }
      const snap = this.buildUpdatesSnapshot();
      const item = [snap.hub, ...snap.plugins].find((x) => x.targetKey === target);
      if (!item) return errorResponse('未找到更新目标', 404);
      const { name, latestVersion, ignored, hasUpdate } = item;
      return jsonResponse({ ...snap, checkOutcome: {
        targetKey: target, targetName: name, latestVersion, ignoredVersion: ignored ? latestVersion : null,
        kind: ignored ? 'ignored_version' : hasUpdate ? 'update_available' : 'up_to_date',
        message: ignored ? `最新版本为 ${latestVersion}，已配置为忽略该版本`
          : hasUpdate ? `${name} 发现新版本 ${latestVersion}` : `${name} 已是最新版本`,
      } });
    },
    'POST /api/updates/ignore': (req) => {
      const { target, mode, version } = req.bodyJson<{ target: string; mode: UpdateIgnoreMode; version?: string }>();
      if (!target || !['none', 'version', 'all'].includes(mode)) return errorResponse('忽略参数无效');
      if (mode === 'none') this.updateIgnores.delete(target);
      else this.updateIgnores.set(target, { mode, version, ignoredAt: Math.floor(Date.now() / 1000) });
      return jsonResponse(this.buildUpdatesSnapshot());
    },
    'POST /api/updates/batch/start': (req) => this.startBatch(req.bodyJson<{ targets?: string[] }>().targets ?? []),
    'POST /api/updates/batch/cancel': () => {
      this.finishBatch(true);
      return jsonResponse(this.buildUpdatesSnapshot());
    },
    'GET /api/hub-update': () => okResponse({ currentVersion: this.hubVersion, status: 'idle' }),
    'POST /api/hub-update/auto': (req) => {
      Object.assign(this.autoUpdateConfig, req.bodyJson<Partial<typeof this.autoUpdateConfig>>());
      return okResponse(this.buildUpdatesSnapshot().auto);
    },

    'GET /api/sources': () => okResponse({ sources: this.sources }),
    'POST /api/sources/preview': (req) => {
      const body = req.bodyJson<{ url?: string }>();
      return okResponse({
        source: { id: `src-${Date.now()}`, name: '第三方签名社区源 (Demo)', url: String(body.url || ''), fingerprint: 'SHA256:demo', enabled: true },
      });
    },
    'POST /api/sources/add': (req) => {
      const body = req.bodyJson<{ url?: string; fingerprint?: string }>();
      const url = String(body.url || 'https://example.com/catalog.json');
      if (!this.sources.some((s) => s.url === url)) {
        this.sources.push({ id: `src-${Date.now()}`, name: '第三方软件源', url, fingerprint: String(body.fingerprint || 'SHA256:demo'), enabled: true });
      }
      return okResponse({ sources: this.sources });
    },
    'POST /api/sources/enable': (req) => this.toggleSource(req, true),
    'POST /api/sources/disable': (req) => this.toggleSource(req, false),
    'POST /api/sources/remove': (req) => {
      const body = req.bodyJson<{ id?: string }>();
      this.sources = this.sources.filter((s) => s.id !== body.id || s.id === 'official');
      return okResponse({ sources: this.sources });
    },
    'POST /api/sources/refresh': () => okResponse({ sources: this.sources }),

    'GET /api/developer-mode': () => okResponse({ developerMode: { ...this.developerMode } }),
    'POST /api/developer-mode/request/init': () => this.initDevChallenge('request'),
    'POST /api/developer-mode/revoke/init': () => this.initDevChallenge('revoke'),
    'POST /api/developer-mode/request/confirm': () => okResponse({ confirmed: true }),
    'POST /api/developer-mode/request': () => {
      this.setDeveloperMode(makeDeveloperMode('PENDING', Date.now()));
      return okResponse({ developerMode: { ...this.developerMode } });
    },
    'POST /api/developer-mode/revoke': () => {
      this.setDeveloperMode(makeDeveloperMode('DISABLED', Date.now()));
      return okResponse({ developerMode: { ...this.developerMode } });
    },
    'POST /api/developer-mode/pending/cancel': () => {
      if (this.developerMode.state === 'ENABLED') {
        return errorResponse('开发者模式已开启，请使用关闭确认弹窗', 409, { errorCode: 'DEVELOPER_MODE_ENABLED_REQUIRES_REVOKE' });
      }
      this.setDeveloperMode(makeDeveloperMode('DISABLED', Date.now()));
      return okResponse({ developerMode: { ...this.developerMode } });
    },
    'POST /api/developer-mode/request/cancel': () => okResponse({ developerMode: { ...this.developerMode } }),
    'POST /api/developer-mode/revoke/cancel': () => okResponse({ developerMode: { ...this.developerMode } }),

    'POST /api/install/preview': () => {
      this.manualUploadPreviewId = 'aliyundrivesync';
      return okResponse({
        preview: {
          token: `prev-${Date.now()}`,
          id: 'aliyundrivesync',
          name: '阿里云盘备份',
          version: '0.1.14',
          dataVersion: 2,
          minDataVersion: 1,
          installedVersion: null,
          description: '通过手动上传预览的 .mihub 安装包。',
          iconUrl: '/demo/aliyundrivesync/icon.png',
          signatureStatus: 'official',
          signerFingerprint: OFFICIAL_SIGNER,
        },
      });
    },
    'POST /api/install/manual': () => {
      const pkg = this.packages.find((x) => x.id === (this.manualUploadPreviewId ?? 'aliyundrivesync'));
      if (pkg && pkg.status !== 'external') {
        Object.assign(pkg, { status: 'installed', statusLabel: '已安装', managed: true, installedVersion: pkg.version, entryUrl: `/demo/${pkg.id}/` });
      }
      this.manualUploadPreviewId = null;
      return okResponse({});
    },
    'POST /api/install/discard': () => {
      this.manualUploadPreviewId = null;
      return okResponse({});
    },

    'GET /api/web-apps': () => okResponse({ apps: this.webApps, reservedPorts: RESERVED_PORTS }),
    'GET /api/web-apps/docker-candidates': () => {
      const byPort = new Map(this.webApps.map((app) => [app.target.port, app.key]));
      const candidates: DockerWebCandidate[] = [
        {
          containerId: 'demo-portainer-1',
          name: '/portainer',
          image: 'portainer/portainer-ce:2.21.0',
          state: 'running',
          status: 'Up 5 days',
          networkMode: 'bridge',
          composeProject: 'infra',
          composeService: 'portainer',
          ports: [9443, 9000],
          suggestedPort: 9443,
          suggestedScheme: 'https',
          suggestedEntryPath: '/',
          suggestedOpenMode: 'proxy_direct',
          suggestedTlsInsecure: true,
          suggestedSendForwardedPrefix: false,
          presetId: 'portainer',
          presetLabel: 'Portainer',
          presetNote: DEMO_WEB_APP_PRESETS[0].note,
          alreadyLinkedKey: byPort.get(9443) ?? null,
        },
        {
          containerId: 'demo-homebridge-1', name: '/homebridge', image: 'homebridge/homebridge:latest',
          state: 'running', status: 'Up 3 days', networkMode: 'host', composeProject: 'smarthome', composeService: 'homebridge',
          ports: [8581], suggestedPort: 8581, suggestedScheme: 'http', suggestedEntryPath: '/',
          suggestedOpenMode: 'proxy_rewrite_base', suggestedTlsInsecure: false, suggestedSendForwardedPrefix: true,
          presetId: 'homebridge', presetLabel: 'Homebridge',
          presetNote: DEMO_WEB_APP_PRESETS.find(p => p.id === 'homebridge')?.note ?? '',
          alreadyLinkedKey: byPort.get(8581) ?? null,
        },
      ];
      return okResponse({ available: true, reason: null, candidates, presets: DEMO_WEB_APP_PRESETS, reservedPorts: RESERVED_PORTS });
    },
    'POST /api/web-apps/probe': (req) => {
      const body = req.bodyJson<{ port?: number; entryPath?: string }>();
      const port = Number(body.port || 0);
      if (RESERVED_PORTS.includes(port)) return errorResponse(`端口 ${port} 已被系统或托管插件保留占用`, 409);
      return okResponse({
        probe: {
          reachable: true,
          statusCode: 200,
          finalPath: String(body.entryPath || '/'),
          latencyMs: 9,
          contentType: 'text/html',
          truncated: false,
          redirectBlocked: false,
          title: '演示 Web 应用',
          baseHref: null,
          heuristicSignals: [],
          recommendedMode: port === 8581 ? 'proxy_rewrite_base' : 'proxy_direct',
          reason: '回环服务响应正常。',
          favicon: { mimeType: 'image/png', dataBase64: DEMO_FAVICON_B64 },
        },
      });
    },
    'POST /api/web-apps/create': (req) => {
      const body = req.bodyJson<WebAppMutation>();
      const port = Number(body.target?.port || 0);
      const scheme: WebAppScheme = body.target?.scheme === 'https' ? 'https' : 'http';
      const entryPath = String(body.target?.entryPath || '/');
      if (RESERVED_PORTS.includes(port)) return errorResponse(`端口 ${port} 已被保留占用`, 409);
      if (this.webApps.some((a) => a.target.scheme === scheme && a.target.port === port && a.target.entryPath === entryPath)) {
        return errorResponse(`已存在指向 ${scheme}://127.0.0.1:${port}${entryPath} 的卡片`, 409);
      }
      const id = this.nextWebAppId++;
      const key = `xmhubweb${id}`;
      if (body.iconPngBase64?.trim()) this.webAppIcons.set(key, body.iconPngBase64.trim());
      const openMode: WebAppOpenMode = body.openMode ?? 'proxy_direct';
      const pinned = body.pinned !== false;
      const nowSec = Math.floor(Date.now() / 1000);
      const app: WebAppCardItem = {
        id,
        key,
        name: String(body.name || 'Web 应用').trim(),
        summary: String(body.summary || '').trim(),
        target: { host: '127.0.0.1', scheme, port, entryPath, tlsInsecure: scheme === 'https' && Boolean(body.target?.tlsInsecure) },
        openMode,
        sendForwardedPrefix: Boolean(body.sendForwardedPrefix),
        autoRedirectOnLan: body.autoRedirectOnLan !== false,
        container: body.container ?? null,
        iconVersion: 1,
        pinned,
        iconUrl: `catalog/webapp-icons/${key}.png?v=1`,
        nativeProjectionUrl: pinned ? `/plugin/10001/${key}/index.html#/` : null,
        lanProxyPreviewUrl: openMode !== 'redirect' ? `web-apps/${key}/app${entryPath}` : null,
        createdAt: nowSec,
        updatedAt: nowSec,
      };
      this.webApps = [...this.webApps, app];
      return okResponse({ app, apps: this.webApps });
    },
    'POST /api/web-apps/update': (req) => {
      const body = req.bodyJson<WebAppMutation>();
      const idx = this.webApps.findIndex((a) => a.key === body.key);
      if (idx < 0) return errorResponse('未找到目标 Web 应用卡片', 404);
      const prev = this.webApps[idx];
      if (body.iconPngBase64?.trim()) this.webAppIcons.set(prev.key, body.iconPngBase64.trim());
      else if (body.resetIcon) this.webAppIcons.delete(prev.key);
      const pinned = body.pinned ?? prev.pinned;
      const target = { ...prev.target, ...body.target, host: prev.target.host };
      if (target.scheme !== 'https') target.tlsInsecure = false;
      const openMode = body.openMode ?? prev.openMode;
      const iconVersion = prev.iconVersion + (body.iconPngBase64?.trim() || body.resetIcon ? 1 : 0);
      const next: WebAppCardItem = {
        ...prev,
        name: body.name !== undefined ? String(body.name).trim() : prev.name,
        summary: body.summary !== undefined ? String(body.summary).trim() : prev.summary,
        target, openMode, iconVersion,
        iconUrl: `catalog/webapp-icons/${prev.key}.png?v=${iconVersion}`,
        lanProxyPreviewUrl: openMode === 'redirect' ? null : `web-apps/${prev.key}/app${target.entryPath}`,
        sendForwardedPrefix: body.sendForwardedPrefix ?? prev.sendForwardedPrefix,
        autoRedirectOnLan: body.autoRedirectOnLan ?? prev.autoRedirectOnLan,
        container: body.container === undefined ? prev.container : body.container,
        pinned,
        nativeProjectionUrl: pinned ? `/plugin/10001/${prev.key}/index.html#/` : null,
        updatedAt: Math.floor(Date.now() / 1000),
      };
      this.webApps = this.webApps.map((a, i) => (i === idx ? next : a));
      return okResponse({ app: next, apps: this.webApps });
    },
    'POST /api/web-apps/pin': (req) => {
      const body = req.bodyJson<{ key?: string; pinned?: boolean }>();
      const target = this.webApps.find((a) => a.key === body.key);
      if (!target) return errorResponse('未找到目标 Web 应用卡片', 404);
      const pinned = Boolean(body.pinned);
      const app: WebAppCardItem = { ...target, pinned, nativeProjectionUrl: pinned ? `/plugin/10001/${target.key}/index.html#/` : null };
      this.webApps = this.webApps.map((a) => (a.key === target.key ? app : a));
      return okResponse({ app, apps: this.webApps });
    },
    'POST /api/web-apps/delete': (req) => {
      const body = req.bodyJson<{ key?: string }>();
      if (!this.webApps.some((a) => a.key === body.key)) return errorResponse('未找到目标 Web 应用卡片', 404);
      this.webAppIcons.delete(body.key!);
      this.webApps = this.webApps.filter((a) => a.key !== body.key);
      return okResponse({ deletedKey: body.key, apps: this.webApps });
    },
  };

  private handleServiceControl(req: DemoRequestContext, status: string): Response {
    const body = req.bodyJson<{ id?: string }>();
    const pkg = this.packages.find((x) => x.id === body.id);
    if (!pkg) return errorResponse('未找到目标插件', 404);
    if (!pkg.managed) return errorResponse('无法控制未托管插件的服务');
    this.serviceStatusByPlugin.set(pkg.id, status);
    return okResponse({ id: pkg.id, serviceStatus: status });
  }

  private toggleSource(req: DemoRequestContext, enabled: boolean): Response {
    const body = req.bodyJson<{ id?: string }>();
    this.sources = this.sources.map((s) => (s.id === body.id ? { ...s, enabled } : s));
    return okResponse({ sources: this.sources });
  }

  private initDevChallenge(kind: 'request' | 'revoke'): Response {
    const now = Date.now();
    const triplet = buildHostPrivilegeChallengeTriplet({
      challengeId: `dev-${now}`,
      kind,
      nonce: `dev-nonce-${now}`,
      issuedAtMs: now,
      expiresAtMs: now + 300_000,
      ttlSec: 300,
      minDelaySec: kind === 'request' ? 3 : 1,
    });
    return okResponse({ challenge: { ...triplet, kind, expiresAtMs: now + 300_000, ttlSec: 300, minDelaySec: kind === 'request' ? 3 : 1 } });
  }

  handle(req: DemoRequestContext): Response | Promise<Response> {
    if (req.path === '/api/auth/session' && req.method === 'GET') {
      return okResponse({ authenticated: this.authenticated, userId: this.authenticated ? this.authUserId : null });
    }
    if (req.path === '/api/auth/login' && req.method === 'POST') {
      const body = req.bodyJson<{ userId?: string; password?: string }>();
      const userId = String(body.userId || '').trim();
      if (!userId || !String(body.password || '').trim()) {
        return errorResponse('请输入 NAS 机主账号 ID 和管理密码', 400);
      }
      this.authenticated = true;
      this.authUserId = userId;
      this.authTokenSeq += 1;
      return okResponse({ userId, sessionToken: `demo-hub-session-${this.authTokenSeq}`, csrfToken: `demo-hub-csrf-${this.authTokenSeq}` });
    }
    if (req.path === '/api/auth/logout' && req.method === 'POST') {
      if (!this.authenticated) return errorResponse('当前局域网管理会话已失效，请重新登录', 401);
      this.authenticated = false;
      return okResponse({ loggedOut: true });
    }
    if (!this.authenticated) {
      return errorResponse('登录会话已失效，请重新验证管理员身份', 401);
    }
    if (req.path.startsWith('/api/developer-mode')) {
      const state = this.getDeveloperModeState();
      if (['/api/developer-mode/request', '/api/developer-mode/request/init'].includes(req.path) && state !== 'DISABLED') {
        return errorResponse('开发者模式已开启或正在等待批准', 409, { errorCode: `DEVELOPER_MODE_ALREADY_${state}` });
      }
      if (['/api/developer-mode/revoke', '/api/developer-mode/revoke/init'].includes(req.path) && state !== 'ENABLED') {
        return errorResponse('开发者模式未开启', 409, { errorCode: 'DEVELOPER_MODE_NOT_ENABLED' });
      }
    }
    return dispatchRoutes(req, this.routes, 'hub');
  }
}
