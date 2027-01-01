export type PluginLifecycleStatus =
  | 'not_installed'
  | 'installed'
  | 'update_available'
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
  system?: boolean;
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
  officialNormalApps: OfficialAppItem[];
  otherNormalApps: OfficialAppItem[];
  abnormalApps: OfficialAppItem[];
} {
  const normalApps: OfficialAppItem[] = [];
  const officialNormalApps: OfficialAppItem[] = [];
  const otherNormalApps: OfficialAppItem[] = [];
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
      if (app.system === true) {
        officialNormalApps.push(app);
      } else {
        otherNormalApps.push(app);
      }
    } else {
      abnormalApps.push(app);
    }
  }

  return { normalApps, officialNormalApps, otherNormalApps, abnormalApps };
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

export interface ExtensionMetadata {
  author: string;
  source: string;
  license: string;
  minHubVersion: string;
  architecture: string;
}

export interface ResidualDataInfo {
  present: boolean;
  hasConfig: boolean;
  hasAllOnly: boolean;
  configPaths: string[];
  extraAllPaths: string[];
  storedDataVersion: number | null;
  dataVersionExplicit: boolean;
  highestVersion: string | null;
  requiredCleanModeForReset: 'config' | 'all';
  isExternal: boolean;
}

export interface PluginInfoDetail {
  extension?: ExtensionMetadata | null;
  id: string;
  name: string;
  version: string;
  installedVersion: string | null;
  dataVersion?: number | null;
  minDataVersion?: number | null;
  storedDataVersion?: number | null;
  storedDataVersionExplicit?: boolean;
  retainedOnly?: boolean;
  residualData?: ResidualDataInfo | null;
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
  signatureStatus?: 'official' | 'thirdParty' | 'unsigned' | null;
  signerFingerprint?: string | null;
  marketPackageAvailable?: boolean;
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

export type PluginServiceAction = 'start' | 'stop' | 'restart';

export interface ServiceStatusDescriptor {
  state: 'active' | 'inactive' | 'failed' | 'activating' | 'deactivating';
  label: string;
  tone: BadgeTone;
}

export function normalizeServiceStatus(raw?: string | null): string {
  return typeof raw === 'string' ? raw.trim().toLowerCase() : '';
}

export function describeServiceStatus(raw?: string | null): ServiceStatusDescriptor | null {
  const status = normalizeServiceStatus(raw);
  switch (status) {
    case 'active':
    case 'reloading':
      return { state: 'active', label: '运行中', tone: 'ok' };
    case 'activating':
      return { state: 'activating', label: '启动中', tone: 'warn' };
    case 'deactivating':
      return { state: 'deactivating', label: '停止中', tone: 'warn' };
    case 'inactive':
      return { state: 'inactive', label: '已停止', tone: 'standby' };
    case 'failed':
      return { state: 'failed', label: '运行异常', tone: 'danger' };
    default:
      return null;
  }
}

export interface CatalogPackage {
  extension?: ExtensionMetadata | null;
  id: string;
  name: string;
  version: string;
  installedVersion: string | null;
  dataVersion?: number | null;
  minDataVersion?: number | null;
  storedDataVersion?: number | null;
  storedDataVersionExplicit?: boolean;
  retainedOnly?: boolean;
  residualData?: ResidualDataInfo | null;
  category: PluginCategoryId | string;
  categoryLabel: string;
  status: PluginLifecycleStatus;
  statusLabel: string;
  managed: boolean;
  serviceStatus?: string | null;
  port: number | string;
  summary: string;
  icon: string;
  channel?: string;
  signatureStatus?: PluginInfoDetail['signatureStatus'];
  signerFingerprint?: string | null;
  marketPackageAvailable?: boolean;
  sourceId?: string;
  sourceName?: string;
  sourceIssue?: string;
  entryUrl: string | null;
  installedAt?: number | null;
  nativeProjected?: boolean;
  nativeProjectionKey?: string | null;
  nativeProjectionAvailable?: boolean;
  updateIgnored?: boolean;
  rawUpdateAvailable?: boolean;
  ignoreRule?: {
    mode: 'version' | 'all';
    version?: string;
    ignoredAt?: number;
  } | null;
}

export interface CatalogPayload {
  categories: CatalogCategory[];
  packages: CatalogPackage[];
  officialApps: OfficialAppItem[];
  sourceError?: string;
  sourcesRefreshing?: boolean;
}

export type BadgeTone = 'ok' | 'warn' | 'standby' | 'danger' | 'neutral';

export type VersionInlineAction =
  | { kind: 'none' }
  | { kind: 'upgrade'; label: string; targetVersion: string }
  | { kind: 'redeploy'; label: string; targetVersion: string };

export type FooterActionConfig =
  | {
      layout: 'not-installed';
      primaryLabel: string;
      canInstall: boolean;
      moreMenuLabel: string;
      canCleanData: boolean;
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
  serviceBadge: ServiceStatusDescriptor | null;
  versionLineText: string;
  versionInlineAction: VersionInlineAction;
  footer: FooterActionConfig;
}

export function assertNever(value: never): never {
  throw new Error(`Unhandled discriminated union member: ${JSON.stringify(value)}`);
}

/**
 * Maps the lifecycle states returned by the Hub to their market cards.
 * Guarantees that:
 * - `update_available` binds the `[↑ 升级]` button inline with the version row while keeping `[打开插件]` and `[卸载]` in the bottom bar.
 * - A newer installed release remains manageable until the owner explicitly uninstalls it.
 * - `external` displays a `--status-standby` badge and read-only external attribution notice without install/upgrade/uninstall buttons.
 */
export function derivePluginCardModel(pkg: CatalogPackage): PluginCardViewModel {
  const status = pkg.status;
  switch (status) {
    case 'not_installed': {
      const retainedOnly = Boolean(pkg.retainedOnly);
      const canInstall = pkg.marketPackageAvailable !== false && !retainedOnly;
      const canCleanData = Boolean(pkg.residualData?.present);
      return {
        id: pkg.id,
        badgeLabel: pkg.statusLabel || (retainedOnly ? '已卸载 · 保留数据' : '未安装'),
        badgeTone: retainedOnly ? 'standby' : 'neutral',
        serviceBadge: null,
        versionLineText: retainedOnly
          ? pkg.residualData?.highestVersion
            ? `留存数据来源 ${pkg.residualData.highestVersion}`
            : '已卸载 · 保留本地数据'
          : `仓库版本 ${pkg.version} · 端口 ${pkg.port}`,
        versionInlineAction: { kind: 'none' },
        footer: {
          layout: 'not-installed',
          primaryLabel: '安装',
          canInstall,
          moreMenuLabel: '更多操作',
          canCleanData,
        },
      };
    }

    case 'installed': {
      const svc = describeServiceStatus(pkg.serviceStatus);
      return {
        id: pkg.id,
        badgeLabel: svc ? svc.label : pkg.statusLabel || '已安装',
        badgeTone: svc ? svc.tone : 'ok',
        serviceBadge: null,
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
    }

    case 'update_available': {
      const svc = describeServiceStatus(pkg.serviceStatus);
      return {
        id: pkg.id,
        badgeLabel: pkg.statusLabel || '有新版可升级',
        badgeTone: 'warn',
        serviceBadge: svc,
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
    }

    case 'external':
      return {
        id: pkg.id,
        badgeLabel: pkg.statusLabel || '外部安装',
        badgeTone: 'standby',
        serviceBadge: null,
        versionLineText: `检测到版本 ${pkg.installedVersion ?? pkg.version} · 端口 ${pkg.port}`,
        versionInlineAction: { kind: 'none' },
        footer: {
          layout: 'external-readonly',
          openLabel: pkg.entryUrl ? '打开插件' : null,
          readonlyNotice: '由外部渠道安装 · 请通过原安装渠道升级或卸载',
        },
      };

    case 'entry_missing': {
      const missingReason = pkg.statusLabel || '入口已移除';
      const svc = describeServiceStatus(pkg.serviceStatus);
      return {
        id: pkg.id,
        badgeLabel: missingReason,
        badgeTone: 'warn',
        serviceBadge: svc,
        versionLineText: `当前 ${pkg.installedVersion ?? pkg.version} · ${missingReason}`,
        versionInlineAction: pkg.marketPackageAvailable === false ? { kind: 'none' } : {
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
    }

    default:
      return assertNever(status);
  }
}

export type CatalogStatusFilter =
  | 'all'
  | 'installed'
  | 'not_installed'
  | 'updatable'
  | 'entry_missing';

export type CatalogSortBy = 'default' | 'name' | 'status' | 'installed_at';

export interface CatalogFilterOptions {
  statusFilter?: CatalogStatusFilter;
  sourceFilter?: string;
  sortBy?: CatalogSortBy;
}

const STATUS_SORT_PRIORITY: Record<PluginLifecycleStatus, number> = {
  update_available: 0,
  entry_missing: 1,
  installed: 2,
  external: 3,
  not_installed: 4,
};

function comparePackagesByName(a: CatalogPackage, b: CatalogPackage): number {
  const nameDiff = a.name.localeCompare(b.name, 'zh-CN');
  if (nameDiff !== 0) {
    return nameDiff;
  }
  return a.id.localeCompare(b.id);
}

export function matchesCatalogStatusFilter(
  status: PluginLifecycleStatus,
  statusFilter: CatalogStatusFilter,
): boolean {
  switch (statusFilter) {
    case 'all':
      return true;
    case 'installed':
      return status !== 'not_installed';
    case 'not_installed':
      return status === 'not_installed';
    case 'updatable':
      return status === 'update_available';
    case 'entry_missing':
      return status === 'entry_missing';
    default:
      return assertNever(statusFilter);
  }
}

export function filterCatalogPackages(
  packages: ReadonlyArray<CatalogPackage>,
  category: string,
  searchQuery: string,
  options?: CatalogFilterOptions,
): CatalogPackage[] {
  const normalizedQuery = searchQuery.trim().toLowerCase();
  const statusFilter: CatalogStatusFilter = options?.statusFilter ?? 'all';
  const sourceFilter = options?.sourceFilter ?? 'all';
  const sortBy: CatalogSortBy = options?.sortBy ?? 'default';

  const filtered = packages.filter((pkg) => {
    const matchesCategory = category === 'all' || pkg.category === category;
    if (!matchesCategory) {
      return false;
    }
    if (!matchesCatalogStatusFilter(pkg.status, statusFilter)) {
      return false;
    }
    if (sourceFilter && sourceFilter !== 'all' && pkg.sourceId !== sourceFilter) {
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

  if (sortBy === 'default') {
    return filtered;
  }

  return filtered.sort((a, b) => {
    switch (sortBy) {
      case 'name':
        return comparePackagesByName(a, b);
      case 'status': {
        const rankDiff = STATUS_SORT_PRIORITY[a.status] - STATUS_SORT_PRIORITY[b.status];
        if (rankDiff !== 0) {
          return rankDiff;
        }
        return comparePackagesByName(a, b);
      }
      case 'installed_at': {
        const aTime =
          typeof a.installedAt === 'number' && Number.isFinite(a.installedAt) ? a.installedAt : null;
        const bTime =
          typeof b.installedAt === 'number' && Number.isFinite(b.installedAt) ? b.installedAt : null;
        if (aTime !== null && bTime !== null) {
          if (bTime !== aTime) {
            return bTime - aTime;
          }
          return comparePackagesByName(a, b);
        }
        if (aTime !== null) {
          return -1;
        }
        if (bTime !== null) {
          return 1;
        }
        return comparePackagesByName(a, b);
      }
      default:
        return assertNever(sortBy);
    }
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

export function getUninstallCleanOptions(pluginId: string, isExternal = false): UninstallCleanOption[] {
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
  } else if (isExternal) {
    options.push({
      mode: 'all',
      label: '彻底清理全部插件目录（含状态与持久化数据）',
      description: `额外清除 /data/backup/plugins/${pluginId}/data；不删除 /nas/pool0 中的用户文件。`,
      destructive: true,
    });
  }

  return options;
}

export function getResidualCleanOptions(
  pluginId: string,
  residual: ResidualDataInfo | null | undefined,
  isExternal = false,
): Array<UninstallCleanOption & { mode: 'config' | 'all' }> {
  const effectiveExternal = Boolean(residual?.isExternal ?? isExternal);
  const onlyTier2Left = Boolean(residual && !residual.hasConfig && residual.hasAllOnly);
  const configDesc =
    pluginId === 'devicemanager'
      ? '清除 /data/plugin/xiaomi-device-manager/state；不修改硬盘休眠、UPS 或官方应用。'
      : pluginId === 'motrix' || pluginId === 'qbittorrent'
        ? `清除持久状态与 /data/plugin/${pluginId}/engine-config；不删除 /nas/pool0 用户文件。`
        : pluginId === 'dockerctl'
          ? '清除 /data/backup/plugins/dockerctl/state；保留 Compose 工程目录与现有容器/卷。'
          : `清除 /data/backup/plugins/${pluginId}/state；不删除 /nas/pool0 中的用户文件。`;
  const options: Array<UninstallCleanOption & { mode: 'config' | 'all' }> = [
    {
      mode: 'config',
      label:
        pluginId === 'motrix' || pluginId === 'qbittorrent'
          ? '清理配置、状态与引擎配置'
          : '清理配置与运行状态',
      description: configDesc,
      destructive: true,
    },
  ];
  if (pluginId === 'dockerctl') {
    options.push({
      mode: 'all',
      label: onlyTier2Left
        ? '清理剩余受管目录（Compose 工程与受管二进制）'
        : '彻底清理全部受管目录（含 Compose 工程与受管二进制）',
      description: onlyTier2Left
        ? '清除 /data/backup/plugins/dockerctl/compose 与 /data/plugin/dockerctl/bin；仍保留现有 Docker 容器、镜像与存储卷。'
        : '同时清除 /data/backup/plugins/dockerctl/state、compose 与 /data/plugin/dockerctl/bin；仍保留现有 Docker 容器、镜像与存储卷。',
      destructive: true,
    });
  } else if (effectiveExternal) {
    options.push({
      mode: 'all',
      label: onlyTier2Left
        ? '清理剩余持久化数据目录'
        : '彻底清理全部插件目录（含状态与持久化数据）',
      description: onlyTier2Left
        ? `清除 /data/backup/plugins/${pluginId}/data；不删除 /nas/pool0 中的用户文件。`
        : `同时清除 /data/backup/plugins/${pluginId}/state 与 /data/backup/plugins/${pluginId}/data；不删除 /nas/pool0 中的用户文件。`,
      destructive: true,
    });
  }
  if (!residual) {
    return options;
  }
  return options.filter((opt) => (opt.mode === 'config' ? residual.hasConfig : residual.hasAllOnly));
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

export function formatCleanDataSuccessToast(
  pluginName: string,
  cleanMode: 'config' | 'all',
): string {
  return cleanMode === 'all'
    ? `已彻底清理「${pluginName}」残留受管目录（容器与 /nas/pool0 数据未删除）`
    : `已清理「${pluginName}」残留配置与运行状态（/nas/pool0 用户数据已保留）`;
}

export function formatProjectionSuccessToast(pluginName: string, enabled: boolean): string {
  return enabled
    ? `已固定「${pluginName}」`
    : `已取消「${pluginName}」的原生入口固定`;
}

export function formatHubOperationSuccessToast(
  op: { kind: string; target: string; title: string; detail?: string },
  opts?: { pluginName?: string; cleanMode?: PluginCleanMode; projectionEnabled?: boolean },
): string {
  if (op.kind === 'plugin_projection' && opts?.projectionEnabled !== undefined) {
    return formatProjectionSuccessToast(opts.pluginName || op.target, opts.projectionEnabled);
  }
  if (op.kind === 'plugin_clean_data') {
    const name = opts?.pluginName?.trim() || op.target;
    const detail = op.detail ?? '';
    const mode: 'config' | 'all' =
      opts?.cleanMode === 'all' || detail.includes('彻底清理') ? 'all' : 'config';
    return formatCleanDataSuccessToast(name, mode);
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
  if (op.kind === 'plugin_start') {
    const name = opts?.pluginName?.trim() || op.target;
    return `已启动「${name}」服务`;
  }
  if (op.kind === 'plugin_stop') {
    const name = opts?.pluginName?.trim() || op.target;
    return `已停止「${name}」服务`;
  }
  if (op.kind === 'plugin_restart') {
    const name = opts?.pluginName?.trim() || op.target;
    return `已重启「${name}」服务`;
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

const OFFICIAL_FIRST_PARTY_METADATA = {
  author: 'Xiaomi NAS Plugin Hub',
  license: 'GPL-3.0-only',
  source: 'https://github.com/zhao0349/xiaomi-nas-plugin-hub',
} as const;

/** Format factual author/license/compatibility/source rows for plugin info and manual install dialogs. */
export function buildPluginMetadataRows(
  extension?: ExtensionMetadata | null,
  official = false,
): { fields: [string, string][]; sourceUrl: string | null } {
  if (extension) {
    const arch = extension.architecture === 'any' ? '架构无关' : extension.architecture;
    return {
      fields: [
        ['作者', extension.author],
        ['许可', extension.license],
        ['运行条件', `Hub ${extension.minHubVersion} 或更高版本 · ${arch}`],
      ],
      sourceUrl: extension.source?.startsWith('https://') ? extension.source : null,
    };
  }
  if (official) {
    return {
      fields: [
        ['作者', OFFICIAL_FIRST_PARTY_METADATA.author],
        ['许可', OFFICIAL_FIRST_PARTY_METADATA.license],
      ],
      sourceUrl: OFFICIAL_FIRST_PARTY_METADATA.source,
    };
  }
  return { fields: [], sourceUrl: null };
}

export interface PluginInfoRefreshResponse {
  status: number;
  ok: boolean;
  body: {
    ok?: boolean;
    plugin?: PluginInfoDetail;
    error?: string;
  } | null;
}

export async function executePluginInfoRefresh(params: {
  pkgId: string;
  showLoading: boolean;
  requestRef: { current: AbortController | null };
  fetchInfo: (pkgId: string, signal: AbortSignal) => Promise<PluginInfoRefreshResponse>;
  setLoading: (loading: boolean) => void;
  setDetail: (detail: PluginInfoDetail) => void;
  setError: (error: string | null) => void;
  onAuthExpired: (msg: string) => void;
}): Promise<void> {
  const { pkgId, showLoading, requestRef, fetchInfo, setLoading, setDetail, setError, onAuthExpired } = params;
  requestRef.current?.abort();
  const request = new AbortController();
  requestRef.current = request;
  if (showLoading) {
    setLoading(true);
  }
  try {
    const { status, ok, body } = await fetchInfo(pkgId, request.signal);
    if (requestRef.current !== request || request.signal.aborted) return;
    if (status === 401) {
      const authMsg = body?.error || '登录会话已失效，请重新验证管理员身份';
      onAuthExpired(authMsg);
      setError(authMsg);
      return;
    }
    if (!ok || !body?.ok || !body.plugin) {
      throw new Error(body?.error || '获取插件详细信息失败');
    }
    setDetail(body.plugin);
    setError(null);
  } catch (err) {
    if (requestRef.current === request && !request.signal.aborted) {
      setError(err instanceof Error ? err.message : '加载插件详细信息失败');
    }
  } finally {
    if (requestRef.current === request && !request.signal.aborted) {
      setLoading(false);
    }
  }
}

export interface PluginServiceControlResponse {
  status: number;
  ok: boolean;
  body:
    | (Record<string, unknown> & {
        ok?: boolean;
        accepted?: boolean;
        serviceStatus?: string;
        error?: string;
      })
    | null;
}

export async function executePluginServiceControl<TOp extends { operationId: string }>(params: {
  pkg: Pick<CatalogPackage, 'id' | 'name'>;
  action: PluginServiceAction;
  sendRequest: (pkgId: string, action: PluginServiceAction) => Promise<PluginServiceControlResponse>;
  extractActiveOperation: (body: Record<string, unknown> | null) => TOp | null;
  clearServiceError: (pkgId: string) => void;
  setBusy: (pkgId: string, action: PluginServiceAction) => void;
  clearBusy: (pkgId: string) => void;
  onAuthExpired: (msg: string) => void;
  recordIncomingOperation: (op: TOp) => void;
  recordPendingOperationMeta: (operationId: string, pluginName: string) => void;
  applyServiceStatusToDetail: (pkgId: string, serviceStatus: string) => void;
  refreshCatalog: (mode: 'refresh' | 'silent') => void;
  refreshOpenPluginInfo: (pkgId: string) => void;
  setServiceError: (pkgId: string, message: string) => void;
  showToast: (msg: string) => void;
}): Promise<void> {
  const {
    pkg,
    action,
    sendRequest,
    extractActiveOperation,
    clearServiceError,
    setBusy,
    clearBusy,
    onAuthExpired,
    recordIncomingOperation,
    recordPendingOperationMeta,
    applyServiceStatusToDetail,
    refreshCatalog,
    refreshOpenPluginInfo,
    setServiceError,
    showToast,
  } = params;
  const actionVerb = action === 'start' ? '启动' : action === 'stop' ? '停止' : '重启';
  clearServiceError(pkg.id);
  setBusy(pkg.id, action);
  try {
    const { status, ok, body } = await sendRequest(pkg.id, action);
    if (status === 401) {
      const authMsg = body?.error || '登录会话已失效，请重新验证管理员身份';
      onAuthExpired(authMsg);
      showToast(authMsg);
      return;
    }
    if (!ok || !body?.ok) {
      const conflictOp = extractActiveOperation(body);
      if (conflictOp) {
        recordIncomingOperation(conflictOp);
      }
      throw new Error(body?.error || `${actionVerb}「${pkg.name}」服务失败`);
    }
    if (status === 202 || body.accepted) {
      const acceptedOp = extractActiveOperation(body);
      if (acceptedOp) {
        recordPendingOperationMeta(acceptedOp.operationId, pkg.name);
        recordIncomingOperation(acceptedOp);
      }
      showToast(`正在${actionVerb}「${pkg.name}」服务…`);
      return;
    }
    if (typeof body.serviceStatus === 'string') {
      applyServiceStatusToDetail(pkg.id, body.serviceStatus);
    }
    refreshCatalog('refresh');
    refreshOpenPluginInfo(pkg.id);
    showToast(`已${actionVerb}「${pkg.name}」服务`);
  } catch (err) {
    const msg = err instanceof Error ? err.message : `${actionVerb}「${pkg.name}」服务失败`;
    setServiceError(pkg.id, msg);
    showToast(msg);
    refreshCatalog('silent');
    refreshOpenPluginInfo(pkg.id);
  } finally {
    clearBusy(pkg.id);
  }
}
