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
  port?: string | number;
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
