export type PluginLifecycleStatus =
  | 'not_installed'
  | 'installed'
  | 'update_available'
  | 'rollback_available'
  | 'external'
  | 'entry_missing';

export type PluginCategoryId =
  | 'monitoring'
  | 'container'
  | 'backup'
  | 'download'
  | 'files';

export interface CatalogCategory {
  id: PluginCategoryId | string;
  label: string;
}

export interface OfficialAppItem {
  id: string;
  name: string;
  status: string;
  healthy?: boolean;
  installed?: boolean;
  version?: string | null;
  pluginId?: number | string | null;
  port?: string | number;
}

const UNINSTALLED_OFFICIAL_STATUSES = new Set([
  'not_installed',
  'uninstalled',
  'uninstall',
  'uninstall_offline',
  'removed',
  'available',
]);

export function formatOfficialAppStatus(status: string): string {
  switch (String(status || '').trim().toLowerCase()) {
    case 'running':
      return '运行中';
    case 'stopped':
    case 'exited':
    case 'inactive':
    case 'dead':
      return '已停止';
    case 'disabled':
      return '已停用';
    case 'error':
    case 'failed':
    case 'degraded':
      return '运行异常';
    case 'unknown':
    case '':
      return '状态未知';
    default:
      return String(status).trim() || '状态未知';
  }
}

export function partitionOfficialApps(apps: ReadonlyArray<OfficialAppItem>): {
  normalApps: OfficialAppItem[];
  abnormalApps: OfficialAppItem[];
} {
  const normalApps: OfficialAppItem[] = [];
  const abnormalApps: OfficialAppItem[] = [];

  for (const app of apps) {
    if (!app || app.installed === false) {
      continue;
    }
    const normalized = String(app.status || '').trim().toLowerCase();
    if (UNINSTALLED_OFFICIAL_STATUSES.has(normalized)) {
      continue;
    }
    const isHealthy =
      app.healthy === true || (app.healthy !== false && normalized === 'running');
    if (isHealthy) {
      normalApps.push(app);
    } else {
      abnormalApps.push(app);
    }
  }

  return { normalApps, abnormalApps };
}

export interface PluginManagedContainerInfo {
  present: boolean;
  name: string;
  state?: string;
  status?: string;
  sizeText?: string;
  note?: string;
  unavailable?: boolean;
}

export interface PluginStorageInfo {
  totalBytes: number;
  appBytes: number;
  dataBytes: number;
  cacheBytes: number;
  truncated: boolean;
  appPaths: string[];
  dataPaths: string[];
  cachePaths: string[];
  externalUserDataExcluded: boolean;
  externalUserDataNote: string;
  managedContainer: PluginManagedContainerInfo | null;
}

export interface PluginInfoDetail {
  id: string;
  name: string;
  version: string;
  installedVersion: string | null;
  category: PluginCategoryId | string;
  categoryLabel: string;
  summary: string;
  icon: string;
  status: PluginLifecycleStatus;
  statusLabel: string;
  managed: boolean;
  channel?: string;
  installedAt: number | null;
  installSource: string;
  signatureVerified: boolean;
  port: number | string;
  service: string | null;
  serviceStatus: string;
  unixSocket: string | null;
  nativeProjected: boolean;
  nativeProjectionAvailable: boolean;
  nativeProjectionKey: string | null;
  nativeProjectionUrl: string | null;
  installDir: string | null;
  dataDirs: string[];
  externalUserDataNote: string;
  canClearCache: boolean;
  storage: PluginStorageInfo | null;
}

export interface CatalogPackage {
  id: string;
  name: string;
  version: string;
  installedVersion: string | null;
  category: PluginCategoryId | string;
  categoryLabel: string;
  status: PluginLifecycleStatus;
  statusLabel: string;
  managed: boolean;
  port: number | string;
  summary: string;
  icon: string;
  channel?: string;
  entryUrl: string | null;
  installedAt?: number | null;
  nativeProjected?: boolean;
  nativeProjectionKey?: string | null;
  nativeProjectionAvailable?: boolean;
}

export interface CatalogPayload {
  categories: CatalogCategory[];
  packages: CatalogPackage[];
  officialApps: OfficialAppItem[];
}

export type BadgeTone = 'ok' | 'warn' | 'standby' | 'danger' | 'neutral';

export type VersionInlineAction =
  | { kind: 'none' }
  | { kind: 'upgrade'; label: string; targetVersion: string }
  | { kind: 'rollback'; label: string; targetVersion: string }
  | { kind: 'redeploy'; label: string; targetVersion: string };

export type FooterActionConfig =
  | {
      layout: 'install-only';
      primaryLabel: string;
    }
  | {
      layout: 'managed-active';
      openLabel: string;
      canOpen: boolean;
      moreMenuLabel: string;
      uninstallLabel: string;
    }
  | {
      layout: 'external-readonly';
      openLabel: string | null;
      readonlyNotice: string;
    };

export interface PluginCardViewModel {
  id: string;
  badgeLabel: string;
  badgeTone: BadgeTone;
  versionLineText: string;
  versionInlineAction: VersionInlineAction;
  footer: FooterActionConfig;
}

export function assertNever(value: never): never {
  throw new Error(`Unhandled discriminated union member: ${JSON.stringify(value)}`);
}

/**
 * Exhaustively maps a CatalogPackage into its UI_UX_DESIGN.md §7.1 5-state (+ entry_missing) card representation.
 * Guarantees that:
 * - `update_available` binds the `[↑ 升级]` button inline with the version row while keeping `[打开插件]` and `[卸载]` in the bottom bar.
 * - `rollback_available` binds `[↺ 回退至仓库版]` inline with the version row while keeping `[打开插件]` and `[卸载]` in the bottom bar.
 * - `external` displays a `--status-standby` badge and read-only external attribution notice without install/upgrade/uninstall buttons.
 */
export function derivePluginCardModel(pkg: CatalogPackage): PluginCardViewModel {
  const status = pkg.status;
  switch (status) {
    case 'not_installed':
      return {
        id: pkg.id,
        badgeLabel: pkg.statusLabel || '未安装',
        badgeTone: 'neutral',
        versionLineText: `仓库版本 ${pkg.version} · 端口 ${pkg.port}`,
        versionInlineAction: { kind: 'none' },
        footer: {
          layout: 'install-only',
          primaryLabel: '安装插件',
        },
      };

    case 'installed':
      return {
        id: pkg.id,
        badgeLabel: pkg.statusLabel || '已安装',
        badgeTone: 'ok',
        versionLineText: `当前 ${pkg.installedVersion ?? pkg.version} · 端口 ${pkg.port}`,
        versionInlineAction: { kind: 'none' },
        footer: {
          layout: 'managed-active',
          openLabel: '打开插件',
          canOpen: Boolean(pkg.entryUrl),
          moreMenuLabel: '更多操作',
          uninstallLabel: '卸载',
        },
      };

    case 'update_available':
      return {
        id: pkg.id,
        badgeLabel: pkg.statusLabel || '有新版可升级',
        badgeTone: 'warn',
        versionLineText: `当前 ${pkg.installedVersion ?? '旧版'} → ${pkg.version} · 端口 ${pkg.port}`,
        versionInlineAction: {
          kind: 'upgrade',
          label: '升级',
          targetVersion: pkg.version,
        },
        footer: {
          layout: 'managed-active',
          openLabel: '打开插件',
          canOpen: Boolean(pkg.entryUrl),
          moreMenuLabel: '更多操作',
          uninstallLabel: '卸载',
        },
      };

    case 'rollback_available':
      return {
        id: pkg.id,
        badgeLabel: pkg.statusLabel || '可回退',
        badgeTone: 'standby',
        versionLineText: `当前 ${pkg.installedVersion ?? ''} → 仓库 ${pkg.version} · 端口 ${pkg.port}`,
        versionInlineAction: {
          kind: 'rollback',
          label: '回退至仓库版',
          targetVersion: pkg.version,
        },
        footer: {
          layout: 'managed-active',
          openLabel: '打开插件',
          canOpen: Boolean(pkg.entryUrl),
          moreMenuLabel: '更多操作',
          uninstallLabel: '卸载',
        },
      };

    case 'external':
      return {
        id: pkg.id,
        badgeLabel: pkg.statusLabel || '外部安装',
        badgeTone: 'standby',
        versionLineText: `检测到版本 ${pkg.installedVersion ?? pkg.version} · 端口 ${pkg.port}`,
        versionInlineAction: { kind: 'none' },
        footer: {
          layout: 'external-readonly',
          openLabel: pkg.entryUrl ? '打开插件' : null,
          readonlyNotice: '由外部渠道安装 · 请通过原安装渠道升级或卸载',
        },
      };

    case 'entry_missing':
      return {
        id: pkg.id,
        badgeLabel: pkg.statusLabel || '入口已移除',
        badgeTone: 'warn',
        versionLineText: `当前 ${pkg.installedVersion ?? pkg.version} · 客户端入口已移除`,
        versionInlineAction: {
          kind: 'redeploy',
          label: '修复部署',
          targetVersion: pkg.version,
        },
        footer: {
          layout: 'managed-active',
          openLabel: '入口不可用',
          canOpen: false,
          moreMenuLabel: '更多操作',
          uninstallLabel: '卸载',
        },
      };

    default:
      return assertNever(status);
  }
}

export function filterCatalogPackages(
  packages: ReadonlyArray<CatalogPackage>,
  category: string,
  searchQuery: string,
): CatalogPackage[] {
  const normalizedQuery = searchQuery.trim().toLowerCase();
  return packages.filter((pkg) => {
    const matchesCategory = category === 'all' || pkg.category === category;
    if (!matchesCategory) {
      return false;
    }
    if (!normalizedQuery) {
      return true;
    }
    return (
      pkg.name.toLowerCase().includes(normalizedQuery) ||
      pkg.id.toLowerCase().includes(normalizedQuery) ||
      pkg.summary.toLowerCase().includes(normalizedQuery) ||
      String(pkg.port).includes(normalizedQuery)
    );
  });
}

export type PluginCleanMode = 'none' | 'config' | 'all';

export interface UninstallCleanOption {
  mode: PluginCleanMode;
  label: string;
  description: string;
  destructive: boolean;
}

export interface PluginMutationPayload {
  id: string;
  cleanMode?: Exclude<PluginCleanMode, 'none'>;
  confirmClean?: true;
}

export function getUninstallCleanOptions(pluginId: string): UninstallCleanOption[] {
  const options: UninstallCleanOption[] = [
    {
      mode: 'none',
      label: '仅卸载程序（保留全部配置与状态）',
      description: '仅停止服务并移除程序目录、systemd 单元与反代配置；保留插件配置与数据。',
      destructive: false,
    },
    {
      mode: 'config',
      label:
        pluginId === 'motrix' || pluginId === 'qbittorrent'
          ? '同时清理配置、状态与引擎配置'
          : '同时清理配置与运行状态',
      description:
        pluginId === 'devicemanager'
          ? '额外清除 /data/plugin/xiaomi-device-manager/state；不修改硬盘休眠、UPS 或官方应用。'
          : pluginId === 'motrix' || pluginId === 'qbittorrent'
            ? `额外清除持久状态与 /data/plugin/${pluginId}/engine-config；不删除 /nas/pool0 用户文件。`
            : pluginId === 'dockerctl'
              ? '额外清除 /data/backup/plugins/dockerctl/state；保留 Compose 工程目录与现有容器/卷。'
              : `额外清除 /data/backup/plugins/${pluginId}/state；不删除 /nas/pool0 中的用户文件。`,
      destructive: true,
    },
  ];

  if (pluginId === 'dockerctl') {
    options.push({
      mode: 'all',
      label: '彻底清理插件可控目录（含 Compose 工程与受管二进制）',
      description:
        '额外清除 /data/backup/plugins/dockerctl/compose 与 /data/plugin/dockerctl/bin；仍保留现有 Docker 容器、镜像与存储卷。',
      destructive: true,
    });
  }

  return options;
}

export function buildPluginMutationPayload(
  pluginId: string,
  cleanMode: PluginCleanMode = 'none',
): PluginMutationPayload {
  if (cleanMode === 'none') {
    return { id: pluginId };
  }
  return {
    id: pluginId,
    cleanMode,
    confirmClean: true,
  };
}

export function formatUninstallSuccessToast(
  pluginName: string,
  cleanMode: PluginCleanMode = 'none',
): string {
  switch (cleanMode) {
    case 'none':
      return `${pluginName} 已卸载（用户数据与持久状态已保留）`;
    case 'config':
      return `${pluginName} 已卸载并清理配置与运行状态（/nas/pool0 用户数据已保留）`;
    case 'all':
      return `${pluginName} 已彻底卸载并清理受管目录（容器与 /nas/pool0 数据未删除）`;
    default:
      return assertNever(cleanMode);
  }
}

export const WINDOWS_PROJECTION_HINT = 'Windows 桌面图标若打不开，请先从小米「应用市场」打开一次「社区插件市场」。';

export function formatProjectionSuccessToast(pluginName: string, enabled: boolean): string {
  return enabled
    ? `已固定「${pluginName}」。${WINDOWS_PROJECTION_HINT}`
    : `已取消「${pluginName}」的原生入口固定`;
}

export function formatHubOperationSuccessToast(
  op: { kind: string; target: string; title: string; detail?: string },
  opts?: { pluginName?: string; cleanMode?: PluginCleanMode; projectionEnabled?: boolean },
): string {
  if (op.kind === 'plugin_projection' && opts?.projectionEnabled !== undefined) {
    return formatProjectionSuccessToast(opts.pluginName || op.target, opts.projectionEnabled);
  }
  if (op.kind === 'plugin_uninstall') {
    const name = opts?.pluginName?.trim() || op.target;
    const detail = op.detail ?? '';
    const inferredMode: PluginCleanMode | undefined =
      opts?.cleanMode ??
      (detail.includes('彻底清理受管目录')
        ? 'all'
        : detail.includes('清理配置与运行状态')
          ? 'config'
          : detail.includes('保留用户数据')
            ? 'none'
            : undefined);
    if (inferredMode !== undefined) {
      return formatUninstallSuccessToast(name, inferredMode);
    }
    return `${op.title} 已完成`;
  }
  if (op.kind === 'plugin_install' && opts?.pluginName?.trim()) {
    return `${opts.pluginName.trim()} 已部署完成`;
  }
  return `${op.title} 已完成`;
}

export function formatStorageBytes(bytes: number | null | undefined): string {
  if (typeof bytes !== 'number' || !Number.isFinite(bytes) || bytes <= 0) {
    return '0 B';
  }
  if (bytes < 1024) {
    return `${Math.round(bytes)} B`;
  }
  const units = ['KB', 'MB', 'GB', 'TB'];
  let val = bytes / 1024;
  let unitIdx = 0;
  while (val >= 1024 && unitIdx < units.length - 1) {
    val /= 1024;
    unitIdx += 1;
  }
  return `${val >= 100 ? val.toFixed(0) : val.toFixed(1)} ${units[unitIdx]}`;
}

export function formatInstalledTime(epochSec?: number | null): string {
  if (typeof epochSec !== 'number' || !Number.isFinite(epochSec) || epochSec <= 0) {
    return '未记录';
  }
  try {
    return new Date(epochSec * 1000).toLocaleString('zh-CN', { hour12: false });
  } catch {
    return '未记录';
  }
}
