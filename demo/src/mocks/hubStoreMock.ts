import { diagnosticZip } from './diagnosticZip';
import { buildScopedDiagnosticsEndpoint, DEFAULT_VIEW_FILTERS, type DiagnosticsScope, type DiagnosticsQuery, type LogSettings, buildDiagnosticsDownloadEndpoint } from '../../../frontend/src/lib/diagnosticsClient';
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
  PluginInfoDetail,
} from '../../../frontend/src/lib/pluginCardState';
import type {
  DockerWebCandidate,
  WebAppCardItem,
  WebAppContainerRef,
  WebAppOpenMode,
  WebAppPreset,
  WebAppScheme,
} from '../../../frontend/src/lib/webApps';
import { errorResponse, jsonResponse, type DemoEndpointHandler, type DemoRequestContext } from './types';
import {
  isNotificationActive,
  normalizeNotificationItem,
  sortNotifications,
  type NotificationItem,
} from '../../../frontend/src/lib/notificationCenter';

const NOTIF_ID_REGEX = /^[A-Za-z0-9:._-]{1,96}$/;
const NOTIF_OWNER_REGEX = /^(?:hub|[a-z0-9][a-z0-9-]{0,63})$/;
const NOTIF_TERMINAL_RETENTION_MS = 24 * 60 * 60 * 1000;

type DemoStoredNotification = NotificationItem & {
  dismissed: boolean;
  lastHeartbeatAtMs: number;
};

interface DemoSourceItem {
  id: string;
  name: string;
  url: string;
  fingerprint: string;
  enabled: boolean;
  error?: string;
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
const FIRST_PARTY_BRIDGE_IDS = new Set([
  'nvr',
  'devicemanager',
  'dockerctl',
  'pcbackup',
  'motrix',
  'webdav',
  'qbittorrent',
  '115sync',
  'aliyundrivesync',
]);
const DEMO_SAMPLE_FAVICON_PNG_B64 =
  'iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAAGUlEQVR4nGNQKvr2nxLMMGrAqAGjBgwXAwALu4kfBhqRzQAAAABJRU5ErkJggg==';

function buildInitialPackages(nowMs: number): CatalogPackage[] {
  const mkExt = (license = 'GPL-3.0-only') => ({
    author: 'zhao0349',
    source: 'https://github.com/zhao0349/xiaomi-nas-plugin-hub',
    license,
    minHubVersion: '1.3.4',
    architecture: 'aarch64',
  });
  return [
    {
      id: 'devicemanager',
      name: '设备管家',
      version: '1.0.4',
      installedVersion: '1.0.4',
      dataVersion: 1,
      minDataVersion: 1,
      storedDataVersion: 1,
      storedDataVersionExplicit: true,
      residualData: null,
      category: 'monitoring',
      categoryLabel: '监控运维',
      status: 'installed',
      statusLabel: '已安装',
      managed: true,
      port: 18080,
      summary: '实时监测 CPU、内存、存储池、温度风扇与 24 小时历史趋势；支持 SMART 休眠保护与外接 UPS 联动关机。',
      icon: 'icons/devicemanager.png',
      signatureStatus: 'official',
      marketPackageAvailable: true,
      sourceId: 'official',
      sourceName: '内置第一方源',
      entryUrl: '/demo/devicemanager/',
      installedAt: nowMs - 86400_000 * 14,
      nativeProjected: true,
      nativeProjectionKey: 'xmhubdevicemanager',
      nativeProjectionAvailable: true,
      extension: mkExt(),
    },
    {
      id: 'dockerctl',
      name: 'Docker 控制台',
      version: '1.0.4',
      installedVersion: '1.0.3',
      dataVersion: 1,
      minDataVersion: 1,
      storedDataVersion: 1,
      storedDataVersionExplicit: true,
      residualData: null,
      category: 'container',
      categoryLabel: '容器服务',
      status: 'update_available',
      statusLabel: '有新版本可用',
      managed: true,
      port: 9302,
      summary: '容器启停、重启策略、镜像仓库管理、Docker Compose YAML 编排、受管卷网络与核心系统容器保护。',
      icon: 'icons/dockerctl.png',
      signatureStatus: 'official',
      marketPackageAvailable: true,
      sourceId: 'official',
      sourceName: '内置第一方源',
      entryUrl: '/demo/dockerctl/',
      installedAt: nowMs - 86400_000 * 12,
      nativeProjected: true,
      nativeProjectionKey: 'xmhubdockerctl',
      nativeProjectionAvailable: true,
      extension: mkExt(),
    },
    {
      id: 'nvr',
      name: '摄像头录像',
      version: '0.1.6',
      installedVersion: '0.1.6',
      dataVersion: 1,
      minDataVersion: 1,
      storedDataVersion: 1,
      storedDataVersionExplicit: true,
      residualData: null,
      category: 'media',
      categoryLabel: '影音录像',
      status: 'installed',
      statusLabel: '已安装',
      managed: true,
      port: 18124,
      summary: '支持标准 RTSP/RTSPS 监控拉流、移动侦测与定时录像规则、时间轴连续回放及 MP4 片段导出。',
      icon: 'icons/nvr.png',
      signatureStatus: 'official',
      marketPackageAvailable: true,
      sourceId: 'official',
      sourceName: '内置第一方源',
      entryUrl: '/demo/nvr/',
      installedAt: nowMs - 86400_000 * 9,
      nativeProjected: false,
      nativeProjectionKey: 'xmhubnvr',
      nativeProjectionAvailable: true,
      extension: mkExt(),
    },
    {
      id: 'songloft',
      name: '小爱点歌台',
      version: '0.1.13',
      installedVersion: '0.1.13',
      dataVersion: 1,
      minDataVersion: 1,
      storedDataVersion: 1,
      storedDataVersionExplicit: true,
      residualData: null,
      category: 'media',
      categoryLabel: '影音录像',
      status: 'installed',
      statusLabel: '已安装',
      managed: true,
      port: 18127,
      summary: '将 NAS 无损音乐库直接推送到小米小爱音箱与局域网 DLNA 设备，支持歌单编排与实时进度同步。',
      icon: 'icons/songloft.png',
      signatureStatus: 'official',
      marketPackageAvailable: true,
      sourceId: 'official',
      sourceName: '内置第一方源',
      entryUrl: '/demo/songloft/',
      installedAt: nowMs - 86400_000 * 7,
      nativeProjected: false,
      nativeProjectionKey: 'xmhubsongloft',
      nativeProjectionAvailable: true,
      extension: mkExt(),
    },
    {
      id: 'pcbackup',
      name: 'PC 备份',
      version: '1.7.5',
      installedVersion: '1.7.5',
      dataVersion: 1,
      minDataVersion: 1,
      storedDataVersion: 1,
      storedDataVersionExplicit: true,
      residualData: null,
      category: 'backup',
      categoryLabel: '备份同步',
      status: 'installed',
      statusLabel: '已安装',
      managed: true,
      port: 9303,
      summary: '搭配 Windows 伴侣客户端，基于局域网 HTTPS TLS 配对自动同步工作区与照片目录到 NAS。',
      icon: 'icons/pcbackup.png',
      signatureStatus: 'official',
      marketPackageAvailable: true,
      sourceId: 'official',
      sourceName: '内置第一方源',
      entryUrl: '/demo/pcbackup/',
      installedAt: nowMs - 86400_000 * 6,
      nativeProjected: false,
      nativeProjectionKey: 'xmhubpcbackup',
      nativeProjectionAvailable: true,
      extension: mkExt(),
    },
    {
      id: 'webdav',
      name: 'WebDAV 文件桥',
      version: '0.2.8',
      installedVersion: '0.2.8',
      dataVersion: 1,
      minDataVersion: 1,
      storedDataVersion: 1,
      storedDataVersionExplicit: true,
      residualData: null,
      category: 'files',
      categoryLabel: '文件共享',
      status: 'installed',
      statusLabel: '已安装',
      managed: true,
      port: 18120,
      summary: '支持 OpenList/WebDAV 双向定时同步、NAS 沙箱 HTTPS 共享发布以及 DDNS / frp 远程访问配置。',
      icon: 'icons/webdav.png',
      signatureStatus: 'official',
      marketPackageAvailable: true,
      sourceId: 'official',
      sourceName: '内置第一方源',
      entryUrl: '/demo/webdav/',
      installedAt: nowMs - 86400_000 * 5,
      nativeProjected: false,
      nativeProjectionKey: 'xmhubwebdav',
      nativeProjectionAvailable: true,
      extension: mkExt(),
    },
    {
      id: 'motrix',
      name: 'Motrix 下载',
      version: '0.3.34',
      installedVersion: '0.3.34',
      dataVersion: 1,
      minDataVersion: 1,
      storedDataVersion: 1,
      storedDataVersionExplicit: true,
      residualData: null,
      category: 'download',
      categoryLabel: '离线下载',
      status: 'installed',
      statusLabel: '已安装',
      managed: true,
      port: 18123,
      summary: '基于受管容器运行高性能 aria2/Motrix 下载引擎，隔离网络与目录权限并提供全局限速调度。',
      icon: 'icons/motrix.png',
      signatureStatus: 'official',
      marketPackageAvailable: true,
      sourceId: 'official',
      sourceName: '内置第一方源',
      entryUrl: '/demo/motrix/',
      installedAt: nowMs - 86400_000 * 4,
      nativeProjected: false,
      nativeProjectionKey: 'xmhubmotrix',
      nativeProjectionAvailable: true,
      extension: mkExt(),
    },
    {
      id: 'aliyundrivesync',
      name: '阿里云盘备份',
      version: '0.1.14',
      installedVersion: null,
      dataVersion: 2,
      minDataVersion: 1,
      storedDataVersion: null,
      storedDataVersionExplicit: false,
      residualData: null,
      category: 'backup',
      categoryLabel: '备份同步',
      status: 'not_installed',
      statusLabel: '未安装',
      managed: false,
      port: 18117,
      summary: '通过阿里云盘开放平台扫码授权，实现 NAS 相册/文档与云端目录的增量同步及双级安全退出。',
      icon: 'icons/aliyundrivesync.png',
      signatureStatus: 'official',
      marketPackageAvailable: true,
      sourceId: 'official',
      sourceName: '内置第一方源',
      entryUrl: null,
      installedAt: null,
      nativeProjected: false,
      nativeProjectionKey: 'xmhubaliyundrivesync',
      nativeProjectionAvailable: true,
      extension: mkExt(),
    },
    {
      id: '115sync',
      name: '115 云备份',
      version: '0.1.14',
      installedVersion: '0.1.14',
      dataVersion: 2,
      minDataVersion: 1,
      storedDataVersion: 2,
      storedDataVersionExplicit: true,
      residualData: null,
      category: 'backup',
      categoryLabel: '备份同步',
      status: 'entry_missing',
      statusLabel: '部署文件缺失',
      managed: true,
      port: 18115,
      summary: '支持 115 开放平台设备扫码授权、多账号任务数据隔离与断点续传，演示一键“修复部署”恢复缺失部署文件。',
      icon: 'icons/115sync.png',
      signatureStatus: 'official',
      marketPackageAvailable: true,
      sourceId: 'official',
      sourceName: '内置第一方源',
      entryUrl: null,
      installedAt: nowMs - 86400_000 * 3,
      nativeProjected: false,
      nativeProjectionKey: 'xmhub115sync',
      nativeProjectionAvailable: true,
      extension: mkExt(),
    },
    {
      id: 'micloudbackup',
      name: '小米云备份',
      version: '1.0.0',
      installedVersion: '1.0.0',
      dataVersion: 1,
      minDataVersion: 1,
      storedDataVersion: 1,
      storedDataVersionExplicit: true,
      residualData: null,
      category: 'backup',
      categoryLabel: '备份同步',
      status: 'installed',
      statusLabel: '已安装',
      managed: true,
      port: 18128,
      summary: '将小米云相册、云录音、云盘、云笔记、通讯录、短信和通话记录备份到 NAS，支持多账号、端到端加密解锁与私密内容隔离。',
      icon: 'icons/micloudbackup.png',
      signatureStatus: 'official',
      marketPackageAvailable: true,
      sourceId: 'official',
      sourceName: '内置第一方源',
      entryUrl: '/demo/micloudbackup/',
      installedAt: nowMs - 86400_000 * 2,
      nativeProjected: false,
      nativeProjectionKey: 'xmhubapp11007',
      nativeProjectionAvailable: true,
      extension: mkExt(),
    },
    {
      id: 'qbittorrent',
      name: 'qB 下载',
      version: '0.1.4',
      installedVersion: '0.1.4',
      category: 'download',
      categoryLabel: '离线下载',
      status: 'external',
      statusLabel: '外部安装',
      managed: false,
      port: 18122,
      summary: '面向 PT/BT 场景的 qBittorrent 控制台，提供受管容器管理、出网 NAT 引导、做种统计与限速控制。',
      icon: 'icons/qbittorrent.png',
      signatureStatus: 'thirdParty',
      marketPackageAvailable: true,
      sourceId: 'community',
      sourceName: '外部渠道',
      entryUrl: '/demo/qbittorrent/',
      installedAt: nowMs - 86400_000 * 8,
      nativeProjected: false,
      nativeProjectionKey: null,
      nativeProjectionAvailable: false,
      extension: mkExt(),
    },
  ];
}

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
    id: 'emby',
    label: 'Emby',
    scheme: 'http',
    defaultPort: 8096,
    entryPath: '/web/index.html',
    tlsInsecure: false,
    recommendedMode: 'proxy_direct',
    sendForwardedPrefix: false,
    summary: '家庭影音媒体库与硬件转码服务器',
    note: 'Emby 原生适配相对 /web/ 路径，通常可直接反代。',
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
    id: 'alist',
    label: 'Alist / OpenList',
    scheme: 'http',
    defaultPort: 5244,
    entryPath: '/',
    tlsInsecure: false,
    recommendedMode: 'proxy_direct',
    sendForwardedPrefix: false,
    summary: '多网盘挂载与 Web 文件列表服务',
    note: '若在根路径反代遇到静态资源 404，可尝试开启「重写 HTML <base>」。',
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
    note: 'Homebridge Config UI X 默认使用 <base href="/">，建议启用「重写 HTML <base>」。',
  },
  {
    id: 'homeassistant',
    label: 'Home Assistant',
    scheme: 'http',
    defaultPort: 8123,
    entryPath: '/',
    tlsInsecure: false,
    recommendedMode: 'redirect',
    sendForwardedPrefix: false,
    summary: '开源全屋智能家居自动化中枢',
    note: 'Home Assistant 前端与 WebSocket 强制假定根路径，建议使用「局域网引导」。',
  },
  {
    id: 'navidrome',
    label: 'Navidrome',
    scheme: 'http',
    defaultPort: 4533,
    entryPath: '/',
    tlsInsecure: false,
    recommendedMode: 'proxy_direct',
    sendForwardedPrefix: false,
    summary: '自托管无损音乐服务器与 Subsonic 服务',
    note: '如未设置 ND_BASEURL 且页面空白，可切换「重写 HTML <base>」或局域网引导。',
  },
  {
    id: 'immich',
    label: 'Immich',
    scheme: 'http',
    defaultPort: 2283,
    entryPath: '/',
    tlsInsecure: false,
    recommendedMode: 'redirect',
    sendForwardedPrefix: false,
    summary: '自托管手机照片与视频自动备份相册',
    note: 'Immich 使用根路径前端路由，建议使用「局域网引导」模式。',
  },
  {
    id: 'memos',
    label: 'Memos',
    scheme: 'http',
    defaultPort: 5230,
    entryPath: '/',
    tlsInsecure: false,
    recommendedMode: 'proxy_rewrite_base',
    sendForwardedPrefix: false,
    summary: '轻量级开源卡片式笔记与知识碎片库',
    note: 'Memos 前端为单页应用，支持尝试「重写 HTML <base>」或直接反代。',
  },
  {
    id: 'vaultwarden',
    label: 'Vaultwarden',
    scheme: 'http',
    defaultPort: 8080,
    entryPath: '/',
    tlsInsecure: false,
    recommendedMode: 'proxy_direct',
    sendForwardedPrefix: false,
    summary: '自托管 Bitwarden 兼容密码管理器',
    note: 'Vaultwarden 需要 HTTPS 安全上下文，经 NAS :443 反代访问即可获得安全上下文。',
  },
];

function buildInitialWebApps(nowMs: number): WebAppCardItem[] {
  const sec = Math.floor(nowMs / 1000);
  return [
    {
      id: 12001,
      key: 'xmhubweb12001',
      name: 'Portainer',
      summary: 'Docker 容器与堆栈可视化管理面板',
      target: {
        host: '127.0.0.1',
        scheme: 'https',
        port: 9443,
        entryPath: '/',
        tlsInsecure: true,
      },
      openMode: 'proxy_direct',
      sendForwardedPrefix: false,
      autoRedirectOnLan: true,
      container: {
        name: '/portainer',
        image: 'portainer/portainer-ce:2.21.0',
        composeProject: 'infra',
      },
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
      target: {
        host: '127.0.0.1',
        scheme: 'http',
        port: 8096,
        entryPath: '/web/',
        tlsInsecure: false,
      },
      openMode: 'redirect',
      sendForwardedPrefix: false,
      autoRedirectOnLan: true,
      container: {
        name: '/jellyfin',
        image: 'jellyfin/jellyfin:10.9.11',
        composeProject: 'media',
      },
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
  private batchUpdate: {
    batchId: string;
    status: 'running' | 'waiting_hub_restart' | 'completed' | 'cancelled' | 'failed';
    createdAt: number;
    updatedAt: number;
    finishedAt: number | null;
    cancelRequested: boolean;
    currentTarget: string | null;
    hubFromVersion: string | null;
    hubTargetVersion: string | null;
    items: Array<{
      targetKey: string;
      targetType: 'hub' | 'plugin';
      targetId: string;
      name: string;
      sourceId: string;
      sourceName: string;
      fromVersion: string;
      toVersion: string;
      status: 'queued' | 'running' | 'waiting_restart' | 'succeeded' | 'failed' | 'skipped' | 'cancelled' | 'interrupted';
      stage: string;
      detail: string;
      percent: number | null;
      progressMode: 'determinate' | 'indeterminate';
      errorCode?: string | null;
      error?: string | null;
      operationId?: string | null;
    }>;
  } | null = null;
  private batchTimer: ReturnType<typeof setTimeout> | null = null;
  private autoUpdateConfig = {
    autoUpdateHub: false,
    autoUpdatePlugins: false,
    includeThirdPartySources: false,
  };
  private autoUpdateHistory = [
    {
      timestamp: Math.floor(Date.now() / 1000) - 86400 * 2,
      targetType: 'plugin' as const,
      targetId: 'webdav',
      targetName: 'WebDAV 文件桥',
      fromVersion: '0.2.1',
      toVersion: '0.2.2',
      status: 'succeeded' as const,
      reason: '空闲时段自动更新成功',
    },
    {
      timestamp: Math.floor(Date.now() / 1000) - 86400,
      targetType: 'plugin' as const,
      targetId: 'songloft',
      targetName: '小爱点歌台',
      fromVersion: '0.1.7',
      toVersion: '0.1.8',
      status: 'deferred' as const,
      reason: '小爱音箱正在播放音乐',
    },
  ];
  private developerMode: DeveloperModeStatus = {
    state: 'DISABLED',
    enabled: false,
    pendingCode: '',
    pendingExpiresAtMs: null,
    pendingRemainingSec: 0,
    enabledAtMs: null,
    expiresAtMs: null,
    enabledVia: null,
    updatedAtMs: 0,
    sshApproveCommand: `${DEVELOPER_MODE_CLI_BASE} approve --code <CODE>`,
    sshRequestCommand: `${DEVELOPER_MODE_CLI_BASE} request`,
    sshRevokeCommand: `${DEVELOPER_MODE_CLI_BASE} revoke`,
  };
  private developerModeListeners = new Set<(state: DeveloperModeState) => void>();
  private sources: DemoSourceItem[] = [];
  private pendingPreviewCandidate: DemoSourceItem | null = null;
  private manualUploadPreview: {
    token: string;
    id: string;
    name: string;
    version: string;
  } | null = null;
  private webApps: WebAppCardItem[] = [];
  private webAppIcons = new Map<string, string>();
  private nextWebAppId = 12003;
  private readonly webAppReservedPorts = [18119, 18443, 18080, 9302, 18124, 18127, 9303, 18120, 18123];
  private notifications = new Map<string, DemoStoredNotification>();
  private notificationSeq = 0;
  private alertChannels: Array<Record<string, unknown>> = [];
  private alertRules: Array<Record<string, unknown>> = [];
  private alertSeq = 0;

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
    if (this.batchTimer !== null) {
      clearTimeout(this.batchTimer);
      this.batchTimer = null;
    }
    this.logSettings = { level: 'INFO', maxFileMiB: 1 };
    this.alertSeq = 0;
    this.alertChannels = [
      {
        id: 'ch_demo_bark',
        name: '机主手机 Bark',
        kind: 'bark',
        enabled: true,
        createdAtMs: nowMs - 3600_000,
        updatedAtMs: nowMs - 3600_000,
        lastDeliveryStatus: 'succeeded',
        lastDeliveryAtMs: nowMs - 600_000,
        lastDeliveryError: null,
        lastDeliveryKind: 'test',
        maskedUrl: 'https://api.day.app/***',
        hasUrl: true,
        group: 'Xiaomi NAS Hub',
      },
    ];
    this.alertRules = [
      {
        id: 'rule_demo_fail',
        name: '失败与中断立即告警',
        enabled: true,
        statuses: ['failed', 'interrupted'],
        sources: ['all'],
        channelIds: ['ch_demo_bark'],
        createdAtMs: nowMs - 3600_000,
        updatedAtMs: nowMs - 3600_000,
      },
    ];
    this.hubVersion = '1.6.1';
    this.hubLatestVersion = '1.6.2';
    this.lastUpdateCheckAt = Math.floor(Date.now() / 1000) - 600;
    this.updateIgnores.clear();
    this.batchUpdate = null;
    this.autoUpdateConfig = {
      autoUpdateHub: false,
      autoUpdatePlugins: false,
      includeThirdPartySources: false,
    };
    this.setDeveloperMode(this.createDisabledDeveloperMode(nowMs));
    this.sources = [
      {
        id: 'official',
        name: '内置第一方源 (GitHub Releases)',
        url: 'https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases',
        fingerprint: OFFICIAL_SIGNER,
        enabled: true,
      },
    ];
    this.pendingPreviewCandidate = null;
    this.manualUploadPreview = null;
    this.webApps = buildInitialWebApps(nowMs);
    this.webAppIcons.clear();
    this.nextWebAppId = 12003;
    this.notifications.clear();
    this.notificationSeq = 0;
  }

  private pruneExpiredNotifications(nowMs = Date.now()): void {
    for (const [id, rec] of this.notifications.entries()) {
      if (isNotificationActive(rec) || rec.status === 'interrupted' || rec.status === 'notice') {
        continue;
      }
      if (rec.finishedAtMs !== null && nowMs - rec.finishedAtMs > NOTIF_TERMINAL_RETENTION_MS) {
        this.notifications.delete(id);
      }
    }
  }

  private listVisibleNotifications(nowMs = Date.now()): NotificationItem[] {
    this.pruneExpiredNotifications(nowMs);
    const visible: NotificationItem[] = [];
    for (const rec of this.notifications.values()) {
      if (rec.dismissed) {
        continue;
      }
      const { dismissed: _dismissed, lastHeartbeatAtMs: _hb, ...pub } = rec;
      visible.push(pub);
    }
    return sortNotifications(visible);
  }

  private evictNotificationsByOwner(ownerPluginId: string): void {
    for (const [id, rec] of this.notifications.entries()) {
      if (rec.ownerPluginId === ownerPluginId) {
        this.notifications.delete(id);
      }
    }
  }

  private upsertDemoNotification(
    raw: Record<string, unknown>,
    nowMs = Date.now(),
  ): { ok: true; item: NotificationItem } | { ok: false; error: string; status: number } {
    const id = typeof raw.id === 'string' ? raw.id.trim() : '';
    if (!NOTIF_ID_REGEX.test(id)) {
      return { ok: false, error: '通知 id 格式无效', status: 400 };
    }
    const ownerPluginId = typeof raw.ownerPluginId === 'string' ? raw.ownerPluginId.trim() : '';
    if (!NOTIF_OWNER_REGEX.test(ownerPluginId)) {
      return { ok: false, error: 'ownerPluginId 格式无效', status: 400 };
    }
    const existing = this.notifications.get(id);
    if (existing && existing.ownerPluginId !== ownerPluginId) {
      return { ok: false, error: '通知归属发布者不匹配', status: 400 };
    }
    const rawStatus = typeof raw.status === 'string' ? raw.status.trim() : '';
    const isActive = rawStatus === 'queued' || rawStatus === 'running';
    const isNotice = rawStatus === 'notice';
    const createdAtMs = existing?.createdAtMs ?? nowMs;
    const finishedAtMs =
      isActive || isNotice
        ? null
        : existing && existing.finishedAtMs !== null && existing.status === rawStatus
          ? existing.finishedAtMs
          : nowMs;
    const normalized = normalizeNotificationItem({
      ...raw,
      id,
      ownerPluginId,
      ownerLabel:
        typeof raw.ownerLabel === 'string' && raw.ownerLabel.trim()
          ? raw.ownerLabel.trim()
          : ownerPluginId === 'hub'
            ? '插件中心'
            : ownerPluginId,
      createdAtMs,
      updatedAtMs: nowMs,
      finishedAtMs,
    });
    if (!normalized) {
      return { ok: false, error: '通知内容格式无效', status: 400 };
    }
    const dismissed = Boolean(existing?.dismissed && !isNotificationActive(normalized));
    const stored: DemoStoredNotification = {
      ...normalized,
      dismissed,
      lastHeartbeatAtMs: nowMs,
    };
    this.notifications.set(id, stored);
    this.pruneExpiredNotifications(nowMs);
    return { ok: true, item: normalized };
  }

  publishPluginNotification(payload: Record<string, unknown>): void {
    this.upsertDemoNotification(payload, Date.now());
  }

  removePluginNotification(id: string, owner: string): boolean {
    return this.notifications.get(id)?.ownerPluginId === owner && this.notifications.delete(id);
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

  private compareSemver(a: string, b: string): number {
    const pa = a.split('.').map((n) => parseInt(n, 10) || 0);
    const pb = b.split('.').map((n) => parseInt(n, 10) || 0);
    const len = Math.max(pa.length, pb.length);
    for (let i = 0; i < len; i += 1) {
      const da = pa[i] ?? 0;
      const db = pb[i] ?? 0;
      if (da !== db) return da < db ? -1 : 1;
    }
    return 0;
  }

  private applyIgnoreToPackage(pkg: CatalogPackage): CatalogPackage {
    if (!pkg.managed || !pkg.installedVersion) {
      return pkg;
    }
    const rawHasUpdate = this.compareSemver(pkg.version, pkg.installedVersion) > 0;
    const rule = this.updateIgnores.get(`plugin:${pkg.id}`) ?? null;
    let effectiveRule: { mode: 'version' | 'all'; version?: string; ignoredAt?: number } | null = null;
    let updateIgnored = false;
    if (rule) {
      if (rule.mode === 'all') {
        effectiveRule = { ...rule };
        updateIgnored = rawHasUpdate;
      } else if (rule.mode === 'version' && rule.version) {
        if (rawHasUpdate && this.compareSemver(pkg.version, rule.version) <= 0) {
          effectiveRule = { ...rule };
          updateIgnored = true;
        } else if (!rawHasUpdate && this.compareSemver(pkg.installedVersion, rule.version) < 0) {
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

  private buildUpdatesSnapshot() {
    const hubHasUpdate = this.compareSemver(this.hubLatestVersion, this.hubVersion) > 0;
    const hubRule = this.updateIgnores.get('hub') ?? null;
    let hubEffectiveRule: { mode: 'version' | 'all'; version?: string; ignoredAt?: number } | null = null;
    let hubIgnored = false;
    if (hubRule) {
      if (hubRule.mode === 'all') {
        hubEffectiveRule = { ...hubRule };
        hubIgnored = true;
      } else if (hubRule.mode === 'version' && hubRule.version) {
        if (hubHasUpdate && this.compareSemver(this.hubLatestVersion, hubRule.version) <= 0) {
          hubEffectiveRule = { ...hubRule };
          hubIgnored = true;
        } else if (!hubHasUpdate && this.compareSemver(this.hubVersion, hubRule.version) < 0) {
          hubEffectiveRule = { ...hubRule };
        }
      }
    }

    const plugins = this.packages
      .filter((pkg) => pkg.managed && Boolean(pkg.installedVersion))
      .map((pkg) => {
        const installedVersion = String(pkg.installedVersion);
        const hasUpdate = this.compareSemver(pkg.version, installedVersion) > 0;
        const rule = this.updateIgnores.get(`plugin:${pkg.id}`) ?? null;
        let effectiveRule: { mode: 'version' | 'all'; version?: string; ignoredAt?: number } | null = null;
        let ignored = false;
        if (rule) {
          if (rule.mode === 'all') {
            effectiveRule = { ...rule };
            ignored = hasUpdate ? true : true;
          } else if (rule.mode === 'version' && rule.version) {
            if (hasUpdate && this.compareSemver(pkg.version, rule.version) <= 0) {
              effectiveRule = { ...rule };
              ignored = true;
            } else if (!hasUpdate && this.compareSemver(installedVersion, rule.version) < 0) {
              effectiveRule = { ...rule };
            }
          }
        }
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
          sourceIssue: pkg.sourceIssue ?? null,
          signatureStatus: pkg.signatureStatus ?? 'official',
          hasUpdate,
          ignored: hasUpdate ? ignored : effectiveRule?.mode === 'all',
          ignoreRule: effectiveRule,
          suppressed: false,
          eligible: hasUpdate,
          ineligibleReason: '',
          requiresHubUpgrade: false,
          canCheck: true,
        };
      });

    const badgeCount =
      (hubHasUpdate && !hubIgnored ? 1 : 0) +
      plugins.filter((p) => p.hasUpdate && !p.ignored && p.eligible).length;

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
        latestVersion: hubHasUpdate ? this.hubLatestVersion : this.hubVersion,
        status: hubHasUpdate ? ('available' as const) : ('up_to_date' as const),
        message: '',
        error: null,
        checkedAt: this.lastUpdateCheckAt,
        refreshing: false,
        hasUpdate: hubHasUpdate,
        ignored: hubHasUpdate ? hubIgnored : hubEffectiveRule?.mode === 'all',
        ignoreRule: hubEffectiveRule,
        suppressed: false,
        autoUpdateAllowed: true,
        eligible: hubHasUpdate,
        ineligibleReason: '',
        canCheck: true,
      },
      plugins,
      batch: this.batchUpdate ? structuredClone(this.batchUpdate) : null,
      auto: this.autoUpdateStatus(),
    };
  }

  private pushBatchAggregateNotification(): void {
    const batch = this.batchUpdate;
    if (!batch) return;
    const total = batch.items.length;
    const done = batch.items.filter((it) => it.status === 'succeeded').length;
    const cancelled = batch.items.filter((it) => it.status === 'cancelled').length;
    const active = batch.status === 'running' || batch.status === 'waiting_hub_restart';
    if (active) {
      const cur = batch.items.find((it) => it.status === 'running') ?? batch.items[0];
      this.upsertDemoNotification({
        id: `hub:batch-update:${batch.batchId}`,
        ownerPluginId: 'hub',
        ownerLabel: '插件中心',
        title: `批量更新（${done + 1}/${total}）：${cur?.name || '更新中'}`,
        status: 'running',
        stage: cur?.stage || '正在更新',
        progressMode: batch.status === 'waiting_hub_restart' ? 'indeterminate' : 'determinate',
        percent: batch.status === 'waiting_hub_restart' ? null : Math.round(((done + 0.4) / Math.max(1, total)) * 100),
        detail: batch.status === 'waiting_hub_restart' ? '升级期间面板会短暂重连，重启后自动续跑。' : cur?.detail || '',
        actionKind: batch.cancelRequested ? null : 'hub_cancel_batch_update',
        actionTarget: batch.cancelRequested ? null : batch.batchId,
        testId: 'hub-batch-update-notification',
      });
    } else if (batch.status === 'cancelled') {
      this.upsertDemoNotification({
        id: `hub:batch-update:${batch.batchId}`,
        ownerPluginId: 'hub',
        ownerLabel: '插件中心',
        title: `批量更新已取消（成功 ${done}，已取消 ${cancelled}）`,
        status: 'succeeded',
        stage: '已取消剩余更新',
        progressMode: 'indeterminate',
        percent: null,
        detail: `已完成 ${done} 项，已取消 ${cancelled} 项。`,
        testId: 'hub-batch-update-notification',
      });
    } else {
      this.upsertDemoNotification({
        id: `hub:batch-update:${batch.batchId}`,
        ownerPluginId: 'hub',
        ownerLabel: '插件中心',
        title: `批量更新已完成（共 ${done} 项）`,
        status: 'succeeded',
        stage: '已完成',
        progressMode: 'indeterminate',
        percent: null,
        detail: `全部 ${done} 项组件已更新至目标版本。`,
        testId: 'hub-batch-update-notification',
      });
    }
  }

  private autoUpdateStatus() {
    const enabled = this.autoUpdateConfig.autoUpdateHub || this.autoUpdateConfig.autoUpdatePlugins;
    const nowSec = Math.floor(Date.now() / 1000);
    return {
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
      nextCheckAt: enabled ? nowSec + 3600 * 10 : null,
      summary: {
        text: enabled ? '已识别偏好空闲时段 03:00 - 06:00' : '自动更新未开启',
        lastOutcome: this.autoUpdateHistory[0] ?? null,
      },
      pausedTargets: [],
      history: this.autoUpdateHistory,
    };
  }

  private autoUpdatePayload() {
    return {
      ok: true,
      ...this.autoUpdateStatus(),
    };
  }

  private createDisabledDeveloperMode(nowMs = Date.now()): DeveloperModeStatus {
    return {
      state: 'DISABLED',
      enabled: false,
      pendingCode: '',
      pendingExpiresAtMs: null,
      pendingRemainingSec: 0,
      enabledAtMs: null,
      expiresAtMs: null,
      enabledVia: null,
      updatedAtMs: nowMs,
      sshApproveCommand: `${DEVELOPER_MODE_CLI_BASE} approve --code <CODE>`,
      sshRequestCommand: `${DEVELOPER_MODE_CLI_BASE} request`,
      sshRevokeCommand: `${DEVELOPER_MODE_CLI_BASE} revoke`,
    };
  }

  private emitDeveloperModeState(): void {
    const current = this.developerMode.state;
    for (const listener of this.developerModeListeners) {
      listener(current);
    }
  }

  private setDeveloperMode(next: DeveloperModeStatus): void {
    const prevState = this.developerMode.state;
    this.developerMode = next;
    if (prevState !== next.state) {
      this.emitDeveloperModeState();
    }
  }

  private liveDeveloperMode(): DeveloperModeStatus {
    if (this.developerMode.state === 'PENDING') {
      const expMs = this.developerMode.pendingExpiresAtMs;
      const nowMs = Date.now();
      if (expMs !== null && nowMs < expMs) {
        return {
          ...this.developerMode,
          pendingRemainingSec: Math.max(1, Math.ceil((expMs - nowMs) / 1000)),
        };
      }
      this.setDeveloperMode(this.createDisabledDeveloperMode(nowMs));
    }
    return { ...this.developerMode };
  }

  getDeveloperModeState(): DeveloperModeState {
    return this.liveDeveloperMode().state;
  }

  subscribeDeveloperMode(listener: (state: DeveloperModeState) => void): () => void {
    this.developerModeListeners.add(listener);
    return () => {
      this.developerModeListeners.delete(listener);
    };
  }

  approveDeveloperModeForDemo(): DeveloperModeStatus {
    const current = this.liveDeveloperMode();
    if (current.state !== 'PENDING') {
      return current;
    }
    const nowMs = Date.now();
    this.setDeveloperMode({
      state: 'ENABLED',
      enabled: true,
      pendingCode: '',
      pendingExpiresAtMs: null,
      pendingRemainingSec: 0,
      enabledAtMs: nowMs,
      expiresAtMs: null,
      enabledVia: 'ssh_approve',
      updatedAtMs: nowMs,
      sshApproveCommand: `${DEVELOPER_MODE_CLI_BASE} approve --code <CODE>`,
      sshRequestCommand: `${DEVELOPER_MODE_CLI_BASE} request`,
      sshRevokeCommand: `${DEVELOPER_MODE_CLI_BASE} revoke`,
    });
    return { ...this.developerMode };
  }

  private developerModePayload(): DeveloperModeStatus {
    return this.liveDeveloperMode();
  }

  private developerModeConflictResponse(kind: 'request' | 'revoke'): Response | null {
    const state = this.liveDeveloperMode().state;
    if (kind === 'request' && state === 'ENABLED') {
      return errorResponse('开发者模式已开启', 409, {
        errorCode: 'DEVELOPER_MODE_ALREADY_ENABLED',
      });
    }
    if (kind === 'request' && state === 'PENDING') {
      return errorResponse('已有开发者模式申请等待批准', 409, {
        errorCode: 'DEVELOPER_MODE_ALREADY_PENDING',
      });
    }
    if (kind === 'revoke' && state !== 'ENABLED') {
      return errorResponse('开发者模式尚未开启', 409, {
        errorCode: 'DEVELOPER_MODE_NOT_ENABLED',
      });
    }
    return null;
  }

  private buildDiagnosticsReport(includeLogs: boolean, windowMinutes: number, fullLogs: boolean, pluginId?: string) {
    const mkSvc = (unit: string, activeState = 'active', subState = 'running') => ({
      unit,
      loadState: 'loaded',
      activeState,
      subState,
      result: 'success',
      execMainStatus: 0,
      nRestarts: 0,
      memoryCurrentBytes: 24 * 1024 * 1024,
    });
    if (pluginId !== undefined) {
      const pkg = this.packages.find((x) => x.id === pluginId && x.managed && x.installedVersion);
      if (!pkg) return null;
      const unit = `xmhub-${pkg.id}.service`;
      const generatedAt = new Date().toISOString();
      return {
        schemaVersion: 2, generatedAt, scope: { pluginId }, reviewNotice: '本插件的合成诊断示例。',
        options: { includeLogs, windowMinutes, fullLogs, maxBytes: (fullLogs ? 16384 : 512) * 1024 },
        truncated: false, truncationReasons: [], sectionStatus: { plugins: 'ok', logs: includeLogs ? 'ok' : 'skipped' },
        hub: { version: this.hubVersion },
        plugins: { packages: [{ id: pkg.id, installedVersion: pkg.installedVersion, managed: true, status: 'installed',
          service: unit, serviceStatus: mkSvc(unit) }] },
        logs: { enabled: includeLogs, windowMinutes, unitsQueried: includeLogs ? [unit] : [],
          entries: includeLogs ? [{ timestamp: generatedAt, unit, priority: '6', message: 'event=service_started' }] : [],
          persistentEntries: [], omittedUnits: [], droppedUnsafeCount: 0 },
      };
    }
    const installedPkgs = this.packages.filter((x) => x.managed && x.status !== 'not_installed');
    return {
      schemaVersion: 2,
      generatedAt: new Date().toISOString(),
      reviewNotice: '浏览器离线/在线交互演示生成的脱敏诊断快照，不包含任何真实设备凭据或 /nas/pool0 用户文件路径。',
      options: {
        includeLogs,
        windowMinutes,
        fullLogs,
        maxBytes: fullLogs ? 16 * 1024 * 1024 : 512 * 1024,
      },
      truncated: false,
      truncationReasons: [],
      sectionStatus: {
        host: 'ok',
        preflight: 'ok',
        hub: 'ok',
        plugins: 'ok',
        logs: includeLogs ? 'ok' : 'skipped',
      },
      host: {
        architecture: 'aarch64',
        kernel: '6.6.35-yocto-standard',
        pythonVersion: '3.12.4',
        isolatedRoot: false,
        uptimeSec: 186420,
        loadAvg: { '1m': 0.34, '5m': 0.28, '15m': 0.25 },
        memory: { totalBytes: 3911 * 1024 * 1024, availableBytes: 1820 * 1024 * 1024 },
        dataDisk: { totalBytes: 4294967296, freeBytes: 2415919104 },
        tmpDisk: { totalBytes: 1955 * 1024 * 1024, freeBytes: 1890 * 1024 * 1024 },
        runDisk: { totalBytes: 1955 * 1024 * 1024, freeBytes: 1930 * 1024 * 1024 },
        pool0Mounted: true,
        pool0FsType: 'fuse.cfs',
      },
      preflight: {
        ok: true,
        summary: { pass: 9, warn: 0, fail: 0, info: 0 },
        checks: [
          { id: 'root_privilege', status: 'pass', summary: 'Running as root (uid=0)' },
          { id: 'trust_anchor', status: 'pass', summary: 'Pinned trust anchor verified' },
        ],
      },
      hub: {
        version: this.hubVersion,
        trustAnchor: {
          present: true,
          valid: true,
          sha256: OFFICIAL_SIGNER.replace(/^SHA256:/, ''),
          error: null,
        },
        nativeProjectionsStatus: 'ok',
        nativeProjectionKeys: [
          ...this.packages
            .filter((x) => x.managed && Boolean(x.installedVersion) && Boolean(x.nativeProjected) && x.nativeProjectionKey)
            .map((x) => String(x.nativeProjectionKey)),
          ...this.webApps.filter((w) => w.pinned).map((w) => w.key),
        ],
        filesPresence: {
          nativeEntryJson: true,
          nativeProjectionsJson: true,
          nativeAccessJson: true,
          webAppsJson: true,
        },
        webApps: {
          count: this.webApps.length,
          pinnedCount: this.webApps.filter((w) => w.pinned).length,
          proxyCount: this.webApps.filter((w) => w.openMode !== 'redirect').length,
          redirectCount: this.webApps.filter((w) => w.openMode === 'redirect').length,
          proxyRunning: true,
        },
        developerMode: (() => {
          const liveDev = this.liveDeveloperMode();
          return {
            state: liveDev.state,
            enabled: liveDev.enabled,
            enabledAtMs: liveDev.enabledAtMs,
            expiresAtMs: liveDev.expiresAtMs,
          };
        })(),
        update: { status: 'idle', latestVersion: null, message: null },
        autoUpdate: {
          ...this.autoUpdatePayload().config,
          learning: false,
          sampleHours: 72,
          lastCheckAt: Math.floor(Date.now() / 1000) - 3600,
          nextCheckAt: Math.floor(Date.now() / 1000) + 39600,
          pausedCount: 0,
          pausedTargets: [],
          historyCount: this.autoUpdateHistory.length,
          recentHistory: this.autoUpdateHistory.slice(0, 5),
        },
        marketSources: this.sources.map((s) => ({
          id: s.id,
          name: s.name,
          url: s.url,
          fingerprint: s.fingerprint,
          enabled: s.enabled,
          cachePresent: true,
          cacheVerified: true,
          cachedGeneratedAt: Math.floor(Date.now() / 1000) - 1800,
          cachedPackageCount: this.packages.length,
        })),
        recentOperations: [
          {
            operationId: 'demo-op-1',
            kind: 'plugin_install',
            target: 'songloft',
            operationStatus: 'succeeded',
            stage: 'completed',
            errorCode: null,
            error: null,
            errorStatus: null,
            startedAtMs: Date.now() - 86400_000,
            updatedAtMs: Date.now() - 86390_000,
            finishedAtMs: Date.now() - 86390_000,
          },
        ],
        unixSocket: {
          path: '/run/xiaomi-plugin-hub/http.sock',
          present: true,
          mode: '0660',
          group: 'www-data',
          proxyUser: 'www-data',
          proxyAccessible: true,
        },
        healthz: {
          status: 'ok',
          reachable: true,
          httpStatus: 200,
          latencyMs: 2,
          deferUpdate: false,
          deferReason: null,
          error: null,
        },
        services: {
          hub: mkSvc('xiaomi-plugin-hub.service'),
          restore: mkSvc('xiaomi-plugin-hub-restore.service', 'active', 'exited'),
          update: mkSvc('xiaomi-plugin-hub-update.service', 'inactive', 'dead'),
        },
        dependencyServices: {
          nginx: mkSvc('nginx.service'),
          docker: mkSvc('docker.service'),
          crond: mkSvc('crond.service'),
        },
      },
      plugins: {
        catalogAvailable: true,
        officialAppCount: this.officialApps.length,
        installedCount: installedPkgs.length,
        unhealthyCount: 0,
        packages: this.packages.map((pkg) => {
          const isBridge = FIRST_PARTY_BRIDGE_IDS.has(pkg.id);
          const isManagedInstalled = pkg.managed && Boolean(pkg.installedVersion);
          return {
            id: pkg.id,
            name: pkg.name,
            status: pkg.status === 'external' ? 'external' : isManagedInstalled ? 'installed' : 'not_installed',
            managed: isManagedInstalled,
            catalogVersion: pkg.version,
            installedVersion: pkg.installedVersion,
            sourceId: pkg.sourceId ?? 'official',
            sourceName: pkg.sourceName ?? '内置第一方源',
            signatureStatus: isManagedInstalled ? pkg.signatureStatus ?? 'official' : null,
            signerFingerprint: null,
            installedAt: pkg.installedAt ? Math.floor(pkg.installedAt / 1000) : null,
            nativeProjected: Boolean(pkg.nativeProjected),
            nativeProjectionKey: pkg.nativeProjectionKey ?? null,
            service: isManagedInstalled ? `xmhub-${pkg.id}.service` : null,
            serviceStatus: isManagedInstalled ? mkSvc(`xmhub-${pkg.id}.service`) : null,
            unixSocket: isManagedInstalled
              ? {
                  path: `/run/xmhub-${pkg.id}/http.sock`,
                  present: true,
                  mode: isBridge ? '0660' : '0600',
                  group: isBridge ? 'www-data' : 'root',
                  proxyUser: isBridge ? 'www-data' : 'root',
                  proxyAccessible: true,
                }
              : null,
            healthz: isManagedInstalled
              ? {
                  status: 'ok',
                  reachable: true,
                  httpStatus: 200,
                  latencyMs: 3,
                  deferUpdate: false,
                  deferReason: null,
                  error: null,
                }
              : null,
          };
        }),
      },
      logs: {
        enabled: includeLogs,
        windowMinutes,
        unitsQueried: includeLogs
          ? ['xiaomi-plugin-hub.service', 'xiaomi-plugin-hub-restore.service', 'syslog:xiaomi-plugin-hub-restore']
          : [],
        entries: includeLogs
          ? [
              {
                timestamp: new Date().toISOString(),
                unit: 'xiaomi-plugin-hub.service',
                priority: '6',
                message: 'Hub catalog reconciled in demo runtime.',
              },
            ]
          : [],
        persistentFilesRead: includeLogs ? ['hub.log'] : [],
        persistentEntries: includeLogs
          ? [
              {
                timestamp: new Date().toISOString(),
                service: 'hub',
                level: 'INFO',
                priority: '6',
                file: 'hub.log',
                message: 'event=service_started',
              },
            ]
          : [],
        persistentOmittedFiles: [],
        droppedUnsafeCount: 0,
        omittedUnits: [],
      },
    };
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
            const next = this.applyIgnoreToPackage(pkg);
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
    if (p === '/api/notifications' && req.method === 'GET') {
      const nowMs = Date.now();
      return jsonResponse({
        ok: true,
        notifications: this.listVisibleNotifications(nowMs),
        serverNowMs: nowMs,
        csrfToken: 'demo-hub-csrf',
      });
    }
    if (p === '/api/notifications/settings' && req.method === 'GET') {
      return jsonResponse({
        ok: true,
        channels: this.alertChannels.map((c) => ({ ...c })),
        rules: this.alertRules.map((r) => ({ ...r })),
        availableSources: [
          { id: 'all', label: '全部来源' },
          { id: 'hub', label: '插件中心' },
          ...this.packages.map((pkg) => ({ id: pkg.id, label: pkg.name })),
        ],
        csrfToken: 'demo-hub-csrf',
      });
    }
    if (p === '/api/notifications/channels/create' && req.method === 'POST') {
      const body = req.bodyJson<Record<string, unknown>>();
      const nowMs = Date.now();
      const id = `ch_demo_${++this.alertSeq}`;
      const kind = String(body.kind || 'webhook');
      const channel: Record<string, unknown> = {
        id,
        name: String(body.name || '未命名通道').trim() || '未命名通道',
        kind,
        enabled: body.enabled !== false,
        createdAtMs: nowMs,
        updatedAtMs: nowMs,
        lastDeliveryStatus: 'never',
        lastDeliveryAtMs: null,
        lastDeliveryError: null,
        lastDeliveryKind: null,
      };
      if (kind === 'smtp') {
        channel.host = String(body.host || '');
        channel.port = Number(body.port || 587);
        channel.security = String(body.security || 'starttls');
        channel.username = String(body.username || '');
        channel.hasPassword = Boolean(body.password);
        channel.fromAddress = String(body.fromAddress || '');
        channel.toAddresses = Array.isArray(body.toAddresses) ? body.toAddresses : [];
      } else if (kind === 'telegram') {
        channel.chatId = String(body.chatId || '');
        channel.apiBaseUrl = String(body.apiBaseUrl || 'https://api.telegram.org');
        channel.hasBotToken = Boolean(body.botToken);
      } else {
        const rawUrl = String(body.url || '');
        channel.maskedUrl = rawUrl ? `${rawUrl.split('?')[0]}?***` : '***';
        channel.hasUrl = Boolean(rawUrl);
        channel.hasSecret = Boolean(body.secret);
        channel.group = String(body.group || '');
      }
      this.alertChannels.push(channel);
      return jsonResponse({ ok: true, channel, channels: this.alertChannels, rules: this.alertRules });
    }
    if (p === '/api/notifications/channels/update' && req.method === 'POST') {
      const body = req.bodyJson<Record<string, unknown>>();
      const idx = this.alertChannels.findIndex((c) => c.id === body.id);
      if (idx < 0) return errorResponse('未找到指定的推送通道', 404);
      const existing = this.alertChannels[idx];
      const updated = {
        ...existing,
        name: typeof body.name === 'string' && body.name.trim() ? body.name.trim() : existing.name,
        enabled: typeof body.enabled === 'boolean' ? body.enabled : existing.enabled,
        updatedAtMs: Date.now(),
      };
      this.alertChannels[idx] = updated;
      return jsonResponse({ ok: true, channel: updated, channels: this.alertChannels, rules: this.alertRules });
    }
    if (p === '/api/notifications/channels/delete' && req.method === 'POST') {
      const body = req.bodyJson<{ id?: string }>();
      this.alertChannels = this.alertChannels.filter((c) => c.id !== body.id);
      this.alertRules = this.alertRules.map((r) => {
        const nextIds = (Array.isArray(r.channelIds) ? r.channelIds : []).filter((id) => id !== body.id);
        return { ...r, channelIds: nextIds, enabled: nextIds.length > 0 ? r.enabled : false };
      });
      return jsonResponse({ ok: true, deleted: true, channels: this.alertChannels, rules: this.alertRules });
    }
    if (p === '/api/notifications/channels/test' && req.method === 'POST') {
      const body = req.bodyJson<{ channelId?: string; id?: string }>();
      const cid = body.channelId || body.id;
      const ch = this.alertChannels.find((c) => c.id === cid);
      if (!ch) return errorResponse('未找到指定的推送通道', 404);
      const nowMs = Date.now();
      ch.lastDeliveryStatus = 'succeeded';
      ch.lastDeliveryAtMs = nowMs;
      ch.lastDeliveryError = null;
      ch.lastDeliveryKind = 'test';
      return jsonResponse({
        ok: true,
        result: { ok: true, message: '测试告警发送成功（演示模式）', deliveredAtMs: nowMs, channel: ch },
        channels: this.alertChannels,
        rules: this.alertRules,
      });
    }
    if (p === '/api/notifications/rules/create' && req.method === 'POST') {
      const body = req.bodyJson<Record<string, unknown>>();
      const nowMs = Date.now();
      const rule = {
        id: `rule_demo_${++this.alertSeq}`,
        name: String(body.name || '未命名规则').trim() || '未命名规则',
        enabled: body.enabled !== false,
        statuses: Array.isArray(body.statuses) ? body.statuses : ['failed'],
        sources: Array.isArray(body.sources) ? body.sources : ['all'],
        channelIds: Array.isArray(body.channelIds) ? body.channelIds : [],
        createdAtMs: nowMs,
        updatedAtMs: nowMs,
      };
      this.alertRules.push(rule);
      return jsonResponse({ ok: true, rule, rules: this.alertRules });
    }
    if (p === '/api/notifications/rules/update' && req.method === 'POST') {
      const body = req.bodyJson<Record<string, unknown>>();
      const idx = this.alertRules.findIndex((r) => r.id === body.id);
      if (idx < 0) return errorResponse('未找到指定的路由规则', 404);
      const updated = {
        ...this.alertRules[idx],
        ...body,
        updatedAtMs: Date.now(),
      };
      this.alertRules[idx] = updated;
      return jsonResponse({ ok: true, rule: updated, rules: this.alertRules });
    }
    if (p === '/api/notifications/rules/delete' && req.method === 'POST') {
      const body = req.bodyJson<{ id?: string }>();
      this.alertRules = this.alertRules.filter((r) => r.id !== body.id);
      return jsonResponse({ ok: true, deleted: true, rules: this.alertRules });
    }
    if (p === '/api/notifications/upsert' && req.method === 'POST') {
      const nowMs = Date.now();
      const body = req.bodyJson<Record<string, unknown>>();
      const result = this.upsertDemoNotification(body, nowMs);
      if (!result.ok) {
        return errorResponse(result.error, result.status);
      }
      return jsonResponse({
        ok: true,
        notification: result.item,
        notifications: this.listVisibleNotifications(nowMs),
        serverNowMs: nowMs,
      });
    }
    if (p === '/api/notifications/heartbeat' && req.method === 'POST') {
      const nowMs = Date.now();
      const body = req.bodyJson<{ id?: string; ownerPluginId?: string }>();
      const id = typeof body.id === 'string' ? body.id.trim() : '';
      if (!NOTIF_ID_REGEX.test(id)) {
        return errorResponse('id 格式无效', 400);
      }
      const ownerFilter = typeof body.ownerPluginId === 'string' ? body.ownerPluginId.trim() : null;
      const existing = this.notifications.get(id);
      if (
        !existing ||
        !isNotificationActive(existing) ||
        existing.dismissed ||
        (ownerFilter && existing.ownerPluginId !== ownerFilter)
      ) {
        return jsonResponse({ ok: true, alive: false });
      }
      existing.lastHeartbeatAtMs = nowMs;
      return jsonResponse({ ok: true, alive: true });
    }
    if (p === '/api/notifications/remove' && req.method === 'POST') {
      const nowMs = Date.now();
      const body = req.bodyJson<{ id?: string; ownerPluginId?: string }>();
      const id = typeof body.id === 'string' ? body.id.trim() : '';
      if (!NOTIF_ID_REGEX.test(id)) {
        return errorResponse('id 格式无效', 400);
      }
      const ownerFilter = typeof body.ownerPluginId === 'string' ? body.ownerPluginId.trim() : '';
      if (!NOTIF_OWNER_REGEX.test(ownerFilter)) {
        return errorResponse('ownerPluginId 格式无效', 400);
      }
      const removed = this.removePluginNotification(id, ownerFilter);
      return jsonResponse({
        ok: true,
        removed,
        notifications: this.listVisibleNotifications(nowMs),
        serverNowMs: nowMs,
      });
    }
    if (p === '/api/notifications/dismiss' && req.method === 'POST') {
      const nowMs = Date.now();
      const body = req.bodyJson<{ id?: string; clearFinished?: boolean }>();
      let dismissedCount = 0;
      if (body.clearFinished === true) {
        for (const rec of this.notifications.values()) {
          if (!rec.dismissed && !isNotificationActive(rec)) {
            rec.dismissed = true;
            dismissedCount += 1;
          }
        }
      } else {
        const id = typeof body.id === 'string' ? body.id.trim() : '';
        if (!id) {
          return errorResponse('必须指定 id 或 clearFinished=true', 400);
        }
        if (!NOTIF_ID_REGEX.test(id)) {
          return errorResponse('id 格式无效', 400);
        }
        const rec = this.notifications.get(id);
        if (rec) {
          if (isNotificationActive(rec)) {
            return errorResponse('进行中的通知暂不可清除', 409, {
              errorCode: 'NOTIFICATION_ACTIVE',
            });
          }
          if (!rec.dismissed) {
            rec.dismissed = true;
            dismissedCount = 1;
          }
        }
      }
      return jsonResponse({
        ok: true,
        dismissedCount,
        notifications: this.listVisibleNotifications(nowMs),
        serverNowMs: nowMs,
      });
    }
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
      const rule = this.updateIgnores.get(`plugin:${pkg.id}`);
      if (rule && rule.mode === 'version' && rule.version && this.compareSemver(pkg.version, rule.version) >= 0) {
        this.updateIgnores.delete(`plugin:${pkg.id}`);
      }
      this.upsertDemoNotification({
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
      this.evictNotificationsByOwner(pkg.id);
      this.updateIgnores.delete(`plugin:${pkg.id}`);
      this.upsertDemoNotification({
        id: `hub:op:uninstall-${++this.notificationSeq}`,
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
      this.upsertDemoNotification({
        id: `hub:op:clean-${++this.notificationSeq}`,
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
      this.upsertDemoNotification({
        id: `hub:op:cache-${++this.notificationSeq}`,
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
        plugin: this.buildPluginInfo(pkg),
      });
    }
    if (p === '/api/log-settings' && ['GET', 'POST'].includes(req.method)) {
      if (req.method === 'POST') {
        const settings = req.bodyJson<LogSettings>();
        if (!['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'].includes(settings.level)
          || !Number.isInteger(settings.maxFileMiB) || settings.maxFileMiB < 1 || settings.maxFileMiB > 8) {
          return errorResponse('日志设置无效', 400, { errorCode: 'INVALID_REQUEST' });
        }
        this.logSettings = settings;
      }
      return jsonResponse({ ok: true, settings: this.logSettings,
        defaults: { level: 'INFO', maxFileMiB: 1 }, limits: { minFileMiB: 1, maxFileMiB: 8 } });
    }
    const prepareDiag = p === '/api/diagnostics/prepare-download' && req.method === 'POST';
    if (prepareDiag || (req.method === 'GET' && (p === '/api/diagnostics' || p === '/api/diagnostics/download'))) {
      const body = prepareDiag ? req.bodyJson<{ pluginId?: string; includeLogs?: boolean; windowMinutes?: number }>() : undefined;
      const scoped = prepareDiag ? req.bodyJson<Partial<DiagnosticsQuery>>() : null;
      const scope = scoped?.scope ?? req.searchParams.get('scope');
      if (scope !== null) {
        if (!['overview', 'all', 'plugins'].includes(scope)) return errorResponse('范围无效', 400, { errorCode: 'INVALID_REQUEST' });
        const pluginIds = scope === 'plugins' ? (scoped?.pluginIds ?? (req.searchParams.get('pluginIds') || '').split(',').filter(Boolean)) : [];
        if (!Array.isArray(pluginIds) || (scope === 'plugins' && !pluginIds.length) || pluginIds.some(id => typeof id !== 'string' || !/^[a-z0-9][a-z0-9-]{2,39}$/.test(id))) {
          return errorResponse('插件范围无效', 400, { errorCode: 'INVALID_REQUEST' });
        }
        const active = this.packages.filter(pkg => pkg.managed && pkg.installedVersion);
        if (pluginIds.some(id => !active.some(pkg => pkg.id === id))) return errorResponse('找不到受管插件', 404, { errorCode: 'PLUGIN_NOT_FOUND' });
        const selected = scope === 'plugins' ? active.filter(pkg => pluginIds.includes(pkg.id)) : active;
        const preview = p === '/api/diagnostics';
        const windowMinutes = Number(scoped?.windowMinutes ?? req.searchParams.get('windowMinutes') ?? 60);
        if (!Number.isInteger(windowMinutes) || (windowMinutes !== 0 && (windowMinutes < 5 || windowMinutes > 1440))) return errorResponse('时间窗无效', 400);
        const includeLogs = scope !== 'overview';
        const full = this.buildDiagnosticsReport(false, windowMinutes, !preview)!;
        const generatedAt = full.generatedAt;
        const sources = includeLogs ? [
          ...(scope === 'all' ? [{ id: 'hub', label: 'Hub' }] : []),
          ...selected.map(pkg => ({ id: pkg.id, label: pkg.name })),
        ] : [];
        const logs = sources.flatMap(source => Array.from({ length: 32 }, (_, i) => ({
          source: source.id, timestamp: new Date(Date.parse(generatedAt) - i * 1000).toISOString(),
          level: i % 5 === 0 ? 'warning' : 'info', priority: i % 5 === 0 ? '4' : '6',
          message: i % 5 === 0 ? 'event=retry_scheduled' : 'event=service_started', truncated: false,
        })));
        logs.sort((a, b) => b.timestamp.localeCompare(a.timestamp) || b.source.localeCompare(a.source));
        const filters = req.searchParams;
        const filtered = preview ? logs.filter(log =>
          (!filters.has('source') || filters.get('source') === log.source) &&
          (!filters.has('level') || filters.get('level') === 'all' || filters.get('level') === log.level.toLowerCase()) &&
          (!filters.has('keyword') || log.message.toLowerCase().includes(filters.get('keyword')!.toLowerCase())) &&
          (!filters.has('from') || Date.parse(log.timestamp) >= Date.parse(filters.get('from')!)) &&
          (!filters.has('to') || Date.parse(log.timestamp) <= Date.parse(filters.get('to')!))) : [...logs].reverse();
        const cursor = Number(filters.get('cursor') || '0');
        if (!Number.isInteger(cursor) || cursor < 0) return errorResponse('分页范围无效', 400);
        const page = Math.floor(cursor / 200) + 1;
        const nextCursor = cursor + 200 < filtered.length ? String(cursor + 200) : null;
        const report = {
          ...(scope === 'plugins' ? { hub: { version: this.hubVersion }, plugins: { packages: selected.map(pkg => ({
            id: pkg.id, name: pkg.name, installedVersion: pkg.installedVersion, managed: true, service: `xmhub-${pkg.id}.service`,
            status: 'installed', serviceStatus: { activeState: 'active', allowed: true },
          })) }, schemaVersion: 2, generatedAt, reviewNotice: '本插件范围的合成诊断示例。' } : full),
          schemaVersion: 3, scope: { kind: scope, pluginIds },
          options: { includeLogs, windowMinutes, maxBytes: 256 * 1024, maxRawBytes: 64 * 1024 * 1024 },
          truncated: false, truncationReasons: [], sectionStatus: { plugins: 'ok', logs: includeLogs ? 'ok' : 'skipped' },
          logs: { enabled: includeLogs, entries: preview ? filtered.slice(cursor, cursor + 200) : filtered,
            sources, droppedUnsafeCount: 0, omittedUnits: [], persistentOmittedFiles: [], truncatedRecordCount: 0, unknownTimestampCount: 0 },
          ...(preview ? { pagination: { page, pageSize: 200, totalEntries: filtered.length, hasMore: nextCursor !== null, nextCursor } } : {}),
        };
        const filename = `xiaomi-nas-plugin-hub-demo-diagnostics-${scope}.zip`;
        if (preview) return jsonResponse({ ok: true, filename, diagnostics: report, downloadBridge: {
          androidNormalDownload: false, windowsMicroApp: false, browserHttp: true,
        } });
        const zip = diagnosticZip({
          'diagnostics.json': JSON.stringify(report, null, 2) + '\n',
          'diagnostics.txt': `Generated: ${generatedAt} | Scope: ${scope} | ${pluginIds.join(',')}\n` +
            filtered.map(log => `${log.timestamp} [${log.level}] [${log.source}] ${log.message}`).join('\n') + '\n',
        });
        if (prepareDiag) return jsonResponse({ ok: true, fileServicePath: `/pool0/data/PluginHub-Exports/diagnostics/${filename}`,
          filename, size: zip.byteLength, mtime: Math.floor(Date.now() / 1000), mimeType: 'application/zip',
          browserDownloadUrl: buildScopedDiagnosticsEndpoint({ ...DEFAULT_VIEW_FILTERS, scope: scope as DiagnosticsScope, pluginIds, windowMinutes }, true),
        });
        return new Response(zip, { status: 200, headers: { 'Content-Type': 'application/zip',
          'Content-Disposition': `attachment; filename="${filename}"` } });
      }
      const pluginId = body ? body.pluginId : req.searchParams.get('pluginId') ?? undefined;
      if (pluginId !== undefined && (typeof pluginId !== 'string' || !/^[a-z0-9][a-z0-9-]{2,39}$/.test(pluginId))) {
        return errorResponse('插件 ID 无效', 400, { errorCode: 'INVALID_REQUEST' });
      }
      const includeLogs = body ? body.includeLogs === true : req.searchParams.get('includeLogs') === '1';
      const rawWin = Number(body?.windowMinutes ?? req.searchParams.get('windowMinutes') ?? 60);
      const windowMinutes = Number.isFinite(rawWin) ? Math.max(5, Math.min(180, Math.round(rawWin))) : 60;
      const report = this.buildDiagnosticsReport(includeLogs, windowMinutes, p !== '/api/diagnostics', pluginId);
      if (!report) return errorResponse('找不到已安装的受管插件', 404, { errorCode: 'PLUGIN_NOT_FOUND' });
      const filename = `xiaomi-nas-plugin-hub-demo-diagnostics${pluginId ? '-' + pluginId : ''}.json`;
      if (p === '/api/diagnostics') {
        return jsonResponse({ ok: true, filename, diagnostics: report, downloadBridge: {
          androidNormalDownload: false, windowsMicroApp: false, browserHttp: true,
        } });
      }
      const text = `${JSON.stringify(report, null, 2)}\n`;
      if (prepareDiag) {
        return jsonResponse({
          ok: true, fileServicePath: `/pool0/data/PluginHub-Exports/diagnostics/${filename}`, filename,
          size: new TextEncoder().encode(text).length, mtime: Math.floor(Date.now() / 1000),
          mimeType: 'application/json', browserDownloadUrl: buildDiagnosticsDownloadEndpoint(includeLogs, windowMinutes, pluginId),
        });
      }
      return new Response(text, { status: 200, headers: {
        'Content-Type': 'application/json; charset=utf-8', 'Content-Disposition': `attachment; filename="${filename}"`,
      } });
    }
    if (p === '/api/updates' && req.method === 'GET') {
      return jsonResponse(this.buildUpdatesSnapshot());
    }
    if (p === '/api/updates/check' && req.method === 'POST') {
      const body = req.bodyJson<{ scope?: string; target?: string; clearPermanentIgnore?: boolean }>();
      this.lastUpdateCheckAt = Math.floor(Date.now() / 1000);
      if (body.target) {
        const key = String(body.target).trim();
        let rule = this.updateIgnores.get(key) ?? null;
        if (rule?.mode === 'all') {
          if (!body.clearPermanentIgnore) {
            return jsonResponse(
              {
                ok: false,
                errorCode: 'PERMANENT_IGNORE_ACTIVE',
                error: '当前已配置为永久忽略更新，需确认取消后再检查。',
              },
              409,
            );
          }
          this.updateIgnores.delete(key);
          rule = null;
        }
        if (key === 'hub') {
          const hasUpd = this.compareSemver(this.hubLatestVersion, this.hubVersion) > 0;
          let outcome;
          if (hasUpd && rule?.mode === 'version' && rule.version && this.compareSemver(this.hubLatestVersion, rule.version) <= 0) {
            outcome = {
              kind: 'ignored_version',
              targetKey: 'hub',
              targetName: 'Hub 本体',
              latestVersion: this.hubLatestVersion,
              ignoredVersion: rule.version,
              message: `最新版本为 ${this.hubLatestVersion}，已配置为忽略该版本`,
            };
          } else if (hasUpd) {
            outcome = {
              kind: 'update_available',
              targetKey: 'hub',
              targetName: 'Hub 本体',
              latestVersion: this.hubLatestVersion,
              ignoredVersion: null,
              message: `Hub 发现新版本 ${this.hubLatestVersion}`,
            };
          } else {
            outcome = {
              kind: 'up_to_date',
              targetKey: 'hub',
              targetName: 'Hub 本体',
              latestVersion: this.hubVersion,
              ignoredVersion: null,
              message: 'Hub 已是最新版本',
            };
          }
          return jsonResponse({ ...this.buildUpdatesSnapshot(), checkOutcome: outcome });
        }
        const pid = key.replace(/^plugin:/, '');
        const pkg = this.packages.find((x) => x.id === pid);
        if (!pkg || !pkg.managed || !pkg.installedVersion) {
          return errorResponse('未找到已安装的受管插件。', 404);
        }
        const hasUpd = this.compareSemver(pkg.version, pkg.installedVersion) > 0;
        let outcome;
        if (hasUpd && rule?.mode === 'version' && rule.version && this.compareSemver(pkg.version, rule.version) <= 0) {
          outcome = {
            kind: 'ignored_version',
            targetKey: key,
            targetName: pkg.name,
            latestVersion: pkg.version,
            ignoredVersion: rule.version,
            message: `最新版本为 ${pkg.version}，已配置为忽略该版本`,
          };
        } else if (hasUpd) {
          outcome = {
            kind: 'update_available',
            targetKey: key,
            targetName: pkg.name,
            latestVersion: pkg.version,
            ignoredVersion: null,
            message: `${pkg.name} 发现新版本 ${pkg.version}`,
          };
        } else {
          outcome = {
            kind: 'up_to_date',
            targetKey: key,
            targetName: pkg.name,
            latestVersion: pkg.version,
            ignoredVersion: null,
            message: `${pkg.name} 已是最新版本`,
          };
        }
        return jsonResponse({ ...this.buildUpdatesSnapshot(), checkOutcome: outcome });
      }
      return jsonResponse(this.buildUpdatesSnapshot());
    }
    if (p === '/api/updates/ignore' && req.method === 'POST') {
      const body = req.bodyJson<{ target?: string; mode?: string; version?: string }>();
      const key = String(body.target || '').trim();
      const mode = String(body.mode || '');
      if (!key || !['none', 'version', 'all'].includes(mode)) {
        return errorResponse('忽略参数无效', 400);
      }
      if (mode === 'none') {
        this.updateIgnores.delete(key);
      } else if (mode === 'all') {
        this.updateIgnores.set(key, { mode: 'all', ignoredAt: Math.floor(Date.now() / 1000) });
      } else {
        this.updateIgnores.set(key, {
          mode: 'version',
          version: String(body.version || '').trim(),
          ignoredAt: Math.floor(Date.now() / 1000),
        });
      }
      return jsonResponse(this.buildUpdatesSnapshot());
    }
    if (p === '/api/updates/batch/start' && req.method === 'POST') {
      const body = req.bodyJson<{ targets?: string[] }>();
      const rawTargets = Array.isArray(body.targets) ? body.targets : [];
      if (rawTargets.length === 0) {
        return errorResponse('请至少选择一项要更新的组件。', 400);
      }
      if (this.batchUpdate && (this.batchUpdate.status === 'running' || this.batchUpdate.status === 'waiting_hub_restart')) {
        return errorResponse('已有批量更新任务正在进行中。', 409);
      }
      const unique = Array.from(new Set(rawTargets.map((t) => String(t).trim())));
      const includesHub = unique.includes('hub');
      const items: NonNullable<typeof this.batchUpdate>['items'] = [];
      if (includesHub) {
        items.push({
          targetKey: 'hub',
          targetType: 'hub',
          targetId: 'hub',
          name: 'Hub 本体',
          sourceId: 'official',
          sourceName: '内置第一方源',
          fromVersion: this.hubVersion,
          toVersion: this.hubLatestVersion,
          status: 'running',
          stage: '正在启动 Hub 更新服务',
          detail: '',
          percent: null,
          progressMode: 'indeterminate',
        });
      }
      for (const key of unique) {
        if (key === 'hub') continue;
        const pid = key.replace(/^plugin:/, '');
        const pkg = this.packages.find((x) => x.id === pid);
        if (!pkg || !pkg.installedVersion) continue;
        items.push({
          targetKey: key,
          targetType: 'plugin',
          targetId: pkg.id,
          name: pkg.name,
          sourceId: pkg.sourceId || 'official',
          sourceName: pkg.sourceName || '内置第一方源',
          fromVersion: pkg.installedVersion,
          toVersion: pkg.version,
          status: includesHub ? 'queued' : items.length === 0 ? 'running' : 'queued',
          stage: includesHub ? '排队中' : items.length === 0 ? '正在下载' : '排队中',
          detail: '',
          percent: includesHub ? null : items.length === 0 ? 45 : null,
          progressMode: includesHub ? 'indeterminate' : items.length === 0 ? 'determinate' : 'indeterminate',
        });
      }
      const nowSec = Math.floor(Date.now() / 1000);
      this.batchUpdate = {
        batchId: `demo-batch-${Date.now()}`,
        status: includesHub ? 'waiting_hub_restart' : 'running',
        createdAt: nowSec,
        updatedAt: nowSec,
        finishedAt: null,
        cancelRequested: false,
        currentTarget: items[0]?.targetKey ?? null,
        hubFromVersion: includesHub ? this.hubVersion : null,
        hubTargetVersion: includesHub ? this.hubLatestVersion : null,
        items,
      };
      this.pushBatchAggregateNotification();
      const createdBatchId = this.batchUpdate.batchId;
      const timer = setTimeout(() => {
        if (!this.batchUpdate || this.batchUpdate.batchId !== createdBatchId) return;
        if (this.batchUpdate.cancelRequested) return;
        for (const it of this.batchUpdate.items) {
          if (it.status === 'cancelled') continue;
          it.status = 'succeeded';
          it.stage = '已完成';
          it.percent = 100;
          it.progressMode = 'determinate';
          if (it.targetType === 'hub') {
            this.hubVersion = it.toVersion;
          } else {
            const targetPkg = this.packages.find((x) => x.id === it.targetId);
            if (targetPkg) {
              targetPkg.installedVersion = targetPkg.version;
              targetPkg.status = 'installed';
              targetPkg.statusLabel = '已安装';
            }
          }
        }
        this.batchUpdate.status = 'completed';
        this.batchUpdate.currentTarget = null;
        this.batchUpdate.finishedAt = Math.floor(Date.now() / 1000);
        this.batchTimer = null;
        this.pushBatchAggregateNotification();
      }, 1000);
      if (typeof timer === 'object' && 'unref' in timer && typeof timer.unref === 'function') {
        timer.unref();
      }
      this.batchTimer = timer;
      return jsonResponse(this.buildUpdatesSnapshot(), 202);
    }
    if (p === '/api/updates/batch/cancel' && req.method === 'POST') {
      if (this.batchTimer !== null) {
        clearTimeout(this.batchTimer);
        this.batchTimer = null;
      }
      if (this.batchUpdate && (this.batchUpdate.status === 'running' || this.batchUpdate.status === 'waiting_hub_restart')) {
        this.batchUpdate.cancelRequested = true;
        for (const it of this.batchUpdate.items) {
          if (it.status === 'queued' || it.status === 'running') {
            it.status = 'cancelled';
            it.stage = '已取消';
            it.percent = null;
            it.progressMode = 'indeterminate';
          }
        }
        this.batchUpdate.status = 'cancelled';
        this.batchUpdate.currentTarget = null;
        this.batchUpdate.finishedAt = Math.floor(Date.now() / 1000);
        this.pushBatchAggregateNotification();
      }
      return jsonResponse(this.buildUpdatesSnapshot());
    }
    if (p === '/api/hub-update' && req.method === 'GET') {
      return jsonResponse({ ok: true, currentVersion: this.hubVersion, status: 'idle' });
    }
    if (p === '/api/hub-update/auto' && req.method === 'POST') {
      const body = req.bodyJson<{
        autoUpdateHub?: boolean;
        autoUpdatePlugins?: boolean;
        includeThirdPartySources?: boolean;
      }>();
      if (typeof body.autoUpdateHub === 'boolean') {
        this.autoUpdateConfig.autoUpdateHub = body.autoUpdateHub;
      }
      if (typeof body.autoUpdatePlugins === 'boolean') {
        this.autoUpdateConfig.autoUpdatePlugins = body.autoUpdatePlugins;
      }
      if (typeof body.includeThirdPartySources === 'boolean') {
        this.autoUpdateConfig.includeThirdPartySources = body.includeThirdPartySources;
      }
      return jsonResponse(this.autoUpdatePayload());
    }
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
    if (p === '/api/developer-mode' && req.method === 'GET') {
      return jsonResponse({ ok: true, developerMode: this.developerModePayload() });
    }
    if (
      (p === '/api/developer-mode/request/init' || p === '/api/developer-mode/revoke/init') &&
      req.method === 'POST'
    ) {
      const kind = p.includes('/request/') ? ('request' as const) : ('revoke' as const);
      const conflict = this.developerModeConflictResponse(kind);
      if (conflict) return conflict;
      const triplet = buildHostPrivilegeChallengeTriplet({
        challengeId: `dev-${Date.now()}`,
        kind,
        nonce: `dev-nonce-${Date.now()}`,
        issuedAtMs: Date.now(),
        expiresAtMs: Date.now() + 300_000,
        ttlSec: 300,
        minDelaySec: kind === 'request' ? 3 : 1,
      });
      return jsonResponse({
        ok: true,
        challenge: {
          ...triplet,
          kind,
          expiresAtMs: Date.now() + 300_000,
          ttlSec: 300,
          minDelaySec: kind === 'request' ? 3 : 1,
        },
      });
    }
    if (p === '/api/developer-mode/request/confirm' && req.method === 'POST') {
      return jsonResponse({ ok: true, confirmed: true });
    }
    if (p === '/api/developer-mode/request' && req.method === 'POST') {
      const conflict = this.developerModeConflictResponse('request');
      if (conflict) return conflict;
      const nowMs = Date.now();
      const pendingCode = 'XMHUBDEV9';
      this.setDeveloperMode({
        state: 'PENDING',
        enabled: false,
        pendingCode,
        pendingExpiresAtMs: nowMs + 600_000,
        pendingRemainingSec: 600,
        enabledAtMs: null,
        expiresAtMs: null,
        enabledVia: null,
        updatedAtMs: nowMs,
        sshApproveCommand: `${DEVELOPER_MODE_CLI_BASE} approve --code ${pendingCode}`,
        sshRequestCommand: `${DEVELOPER_MODE_CLI_BASE} request`,
        sshRevokeCommand: `${DEVELOPER_MODE_CLI_BASE} revoke`,
      });
      return jsonResponse({ ok: true, developerMode: this.developerModePayload() });
    }
    if (p === '/api/developer-mode/revoke' && req.method === 'POST') {
      const conflict = this.developerModeConflictResponse('revoke');
      if (conflict) return conflict;
      this.setDeveloperMode(this.createDisabledDeveloperMode(Date.now()));
      return jsonResponse({ ok: true, developerMode: this.developerModePayload() });
    }
    if (p === '/api/developer-mode/pending/cancel' && req.method === 'POST') {
      const current = this.liveDeveloperMode();
      if (current.state === 'ENABLED') {
        return errorResponse('开发者模式已开启，请使用关闭确认弹窗', 409, {
          errorCode: 'DEVELOPER_MODE_ENABLED_REQUIRES_REVOKE',
        });
      }
      if (current.state === 'PENDING') {
        this.setDeveloperMode(this.createDisabledDeveloperMode(Date.now()));
      }
      return jsonResponse({ ok: true, developerMode: this.developerModePayload() });
    }
    if (
      (p === '/api/developer-mode/request/cancel' || p === '/api/developer-mode/revoke/cancel') &&
      req.method === 'POST'
    ) {
      return jsonResponse({ ok: true, developerMode: this.developerModePayload() });
    }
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
        this.upsertDemoNotification({
          id: `hub:op:manual-${++this.notificationSeq}`,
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
      this.manualUploadPreview = null;
      return jsonResponse({ ok: true });
    }
    if (p === '/api/install/discard' && req.method === 'POST') {
      this.manualUploadPreview = null;
      return jsonResponse({ ok: true });
    }
    if (p === '/api/web-apps' && req.method === 'GET') {
      return jsonResponse({
        ok: true,
        apps: this.webApps,
        reservedPorts: this.webAppReservedPorts,
      });
    }
    if (p === '/api/web-apps/docker-candidates' && req.method === 'GET') {
      const byPort = new Map<number, string>();
      for (const app of this.webApps) {
        byPort.set(app.target.port, app.key);
      }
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
          presetNote: DEMO_WEB_APP_PRESETS.find((preset) => preset.id === 'portainer')?.note ?? '',
          alreadyLinkedKey: byPort.get(9443) ?? null,
        },
        {
          containerId: 'demo-homebridge-1',
          name: '/homebridge',
          image: 'homebridge/homebridge:latest',
          state: 'running',
          status: 'Up 3 days',
          networkMode: 'host',
          composeProject: 'smarthome',
          composeService: 'homebridge',
          ports: [8581],
          suggestedPort: 8581,
          suggestedScheme: 'http',
          suggestedEntryPath: '/',
          suggestedOpenMode: 'proxy_rewrite_base',
          suggestedTlsInsecure: false,
          suggestedSendForwardedPrefix: true,
          presetId: 'homebridge',
          presetLabel: 'Homebridge',
          presetNote: DEMO_WEB_APP_PRESETS.find((preset) => preset.id === 'homebridge')?.note ?? '',
          alreadyLinkedKey: byPort.get(8581) ?? null,
        },
      ];
      return jsonResponse({
        ok: true,
        available: true,
        reason: null,
        candidates,
        presets: DEMO_WEB_APP_PRESETS,
        reservedPorts: this.webAppReservedPorts,
      });
    }
    if (p === '/api/web-apps/probe' && req.method === 'POST') {
      const body = req.bodyJson<{ scheme?: WebAppScheme; port?: number; entryPath?: string }>();
      const port = Number(body.port || 0);
      if (this.webAppReservedPorts.includes(port)) {
        return errorResponse(`端口 ${port} 已被系统或托管插件保留占用`, 409);
      }
      const entryPath = String(body.entryPath || '/');
      const recommendedMode: WebAppOpenMode =
        port === 8581 ? 'proxy_rewrite_base' : port === 8123 ? 'redirect' : 'proxy_direct';
      return jsonResponse({
        ok: true,
        probe: {
          reachable: true,
          statusCode: 200,
          finalPath: entryPath,
          latencyMs: 9,
          contentType: 'text/html',
          truncated: false,
          redirectBlocked: false,
          title: port === 8581 ? 'Homebridge UI' : '演示 Web 应用',
          baseHref: port === 8581 ? '/' : null,
          heuristicSignals: port === 8581 ? ['base_href:/'] : [],
          recommendedMode,
          reason:
            recommendedMode === 'proxy_rewrite_base'
              ? '检测到 <base href="/">，建议启用「重写 HTML <base>」。'
              : '回环服务响应正常且未发现根路径强依赖，建议标准反代。',
          favicon: {
            mimeType: 'image/png',
            dataBase64: DEMO_SAMPLE_FAVICON_PNG_B64,
          },
        },
      });
    }
    if (p === '/api/web-apps/create' && req.method === 'POST') {
      const body = req.bodyJson<{
        name?: string;
        summary?: string;
        target?: { scheme?: WebAppScheme; port?: number; entryPath?: string; tlsInsecure?: boolean };
        openMode?: WebAppOpenMode;
        sendForwardedPrefix?: boolean;
        autoRedirectOnLan?: boolean;
        pinned?: boolean;
        container?: WebAppContainerRef | null;
        iconPngBase64?: string;
      }>();
      const port = Number(body.target?.port || 0);
      const scheme: WebAppScheme = body.target?.scheme === 'https' ? 'https' : 'http';
      const entryPath = String(body.target?.entryPath || '/');
      if (this.webAppReservedPorts.includes(port)) {
        return errorResponse(`端口 ${port} 已被保留占用`, 409);
      }
      if (
        this.webApps.some(
          (a) => a.target.scheme === scheme && a.target.port === port && a.target.entryPath === entryPath,
        )
      ) {
        return errorResponse(`已存在指向 ${scheme}://127.0.0.1:${port}${entryPath} 的卡片`, 409);
      }
      const id = this.nextWebAppId++;
      const key = `xmhubweb${id}`;
      if (typeof body.iconPngBase64 === 'string' && body.iconPngBase64.trim()) {
        this.webAppIcons.set(key, body.iconPngBase64.trim());
      } else {
        this.webAppIcons.delete(key);
      }
      const openMode: WebAppOpenMode =
        body.openMode === 'proxy_rewrite_base' || body.openMode === 'redirect'
          ? body.openMode
          : 'proxy_direct';
      const pinned = body.pinned !== false;
      const nowSec = Math.floor(Date.now() / 1000);
      const card: WebAppCardItem = {
        id,
        key,
        name: String(body.name || 'Web 应用').trim(),
        summary: String(body.summary || '').trim(),
        target: {
          host: '127.0.0.1',
          scheme,
          port,
          entryPath,
          tlsInsecure: scheme === 'https' ? Boolean(body.target?.tlsInsecure) : false,
        },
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
      this.webApps = [...this.webApps, card];
      return jsonResponse({ ok: true, app: card, apps: this.webApps });
    }
    if (p === '/api/web-apps/update' && req.method === 'POST') {
      const body = req.bodyJson<{
        key?: string;
        name?: string;
        summary?: string;
        target?: { scheme?: WebAppScheme; port?: number; entryPath?: string; tlsInsecure?: boolean };
        openMode?: WebAppOpenMode;
        sendForwardedPrefix?: boolean;
        autoRedirectOnLan?: boolean;
        pinned?: boolean;
        iconPngBase64?: string;
        resetIcon?: boolean;
      }>();
      const idx = this.webApps.findIndex((a) => a.key === body.key);
      if (idx < 0) return errorResponse('未找到目标 Web 应用卡片', 404);
      const prev = this.webApps[idx];
      const scheme: WebAppScheme = body.target?.scheme ?? prev.target.scheme;
      const port = Number(body.target?.port ?? prev.target.port);
      const entryPath = String(body.target?.entryPath ?? prev.target.entryPath);
      const openMode: WebAppOpenMode = body.openMode ?? prev.openMode;
      const pinned = body.pinned !== undefined ? Boolean(body.pinned) : prev.pinned;
      const iconVer = prev.iconVersion + (body.iconPngBase64 || body.resetIcon ? 1 : 0);
      if (typeof body.iconPngBase64 === 'string' && body.iconPngBase64.trim()) {
        this.webAppIcons.set(prev.key, body.iconPngBase64.trim());
      } else if (body.resetIcon) {
        this.webAppIcons.delete(prev.key);
      }
      const next: WebAppCardItem = {
        ...prev,
        name: body.name !== undefined ? String(body.name).trim() : prev.name,
        summary: body.summary !== undefined ? String(body.summary).trim() : prev.summary,
        target: {
          host: '127.0.0.1',
          scheme,
          port,
          entryPath,
          tlsInsecure: scheme === 'https' ? Boolean(body.target?.tlsInsecure ?? prev.target.tlsInsecure) : false,
        },
        openMode,
        sendForwardedPrefix:
          body.sendForwardedPrefix !== undefined ? Boolean(body.sendForwardedPrefix) : prev.sendForwardedPrefix,
        autoRedirectOnLan:
          body.autoRedirectOnLan !== undefined ? Boolean(body.autoRedirectOnLan) : prev.autoRedirectOnLan,
        pinned,
        iconVersion: iconVer,
        iconUrl: `catalog/webapp-icons/${prev.key}.png?v=${iconVer}`,
        nativeProjectionUrl: pinned ? `/plugin/10001/${prev.key}/index.html#/` : null,
        lanProxyPreviewUrl: openMode !== 'redirect' ? `web-apps/${prev.key}/app${entryPath}` : null,
        updatedAt: Math.floor(Date.now() / 1000),
      };
      this.webApps = this.webApps.map((a, i) => (i === idx ? next : a));
      return jsonResponse({ ok: true, app: next, apps: this.webApps });
    }
    if (p === '/api/web-apps/pin' && req.method === 'POST') {
      const body = req.bodyJson<{ key?: string; pinned?: boolean }>();
      const target = this.webApps.find((a) => a.key === body.key);
      if (!target) return errorResponse('未找到目标 Web 应用卡片', 404);
      const pinned = Boolean(body.pinned);
      const updated: WebAppCardItem = {
        ...target,
        pinned,
        nativeProjectionUrl: pinned ? `/plugin/10001/${target.key}/index.html#/` : null,
      };
      this.webApps = this.webApps.map((a) => (a.key === target.key ? updated : a));
      return jsonResponse({ ok: true, app: updated, apps: this.webApps });
    }
    if (p === '/api/web-apps/delete' && req.method === 'POST') {
      const body = req.bodyJson<{ key?: string }>();
      const exists = this.webApps.some((a) => a.key === body.key);
      if (!exists) return errorResponse('未找到目标 Web 应用卡片', 404);
      this.webAppIcons.delete(body.key!);
      this.webApps = this.webApps.filter((a) => a.key !== body.key);
      return jsonResponse({ ok: true, deletedKey: body.key, apps: this.webApps });
    }
    return errorResponse(`Unsupported hub endpoint: ${req.method} ${p}`, 404);
  }
}
