import React, { useEffect, useRef, useState } from 'react';
import {
  derivePluginCardModel,
  type CatalogPackage,
} from '../lib/pluginCardState';
import { HyperGlassIcon, type HyperGlassIconName } from './HyperGlassIcon';

export type PluginCardBusyAction = 'install' | 'uninstall' | 'projection' | 'cache' | null;

export interface PluginCardProps {
  pkg: CatalogPackage;
  iconUrl: string;
  busyAction: PluginCardBusyAction;
  hostLifecycleBusy?: boolean;
  onInstallOrUpdate: (pkg: CatalogPackage) => void;
  onRequestUninstall: (pkg: CatalogPackage, triggerId: string) => void;
  onToggleProjection: (pkg: CatalogPackage, nextEnabled: boolean) => void;
  onOpenInfo: (pkg: CatalogPackage, triggerId: string) => void;
  onOpenPlugin: (pkg: CatalogPackage) => void;
}

function categoryFallbackIcon(category: string): HyperGlassIconName {
  switch (category) {
    case 'monitoring':
      return 'plugin-monitoring';
    case 'container':
      return 'plugin-container';
    case 'backup':
      return 'plugin-backup';
    case 'download':
      return 'plugin-download';
    case 'files':
      return 'plugin-files';
    case 'media':
      return 'plugin-media';
    default:
      return 'hub-prism';
  }
}

export const PluginCard: React.FC<PluginCardProps> = ({
  pkg,
  iconUrl,
  busyAction,
  hostLifecycleBusy = false,
  onInstallOrUpdate,
  onRequestUninstall,
  onToggleProjection,
  onOpenInfo,
  onOpenPlugin,
}) => {
  const [imgFailed, setImgFailed] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const menuWrapRef = useRef<HTMLDivElement | null>(null);
  const vm = derivePluginCardModel(pkg);
  const isInstalling = busyAction === 'install';
  const isUninstalling = busyAction === 'uninstall';
  const isMenuBusy = busyAction === 'projection' || busyAction === 'cache';
  const isAnyBusy = busyAction !== null;
  const lifecycleLocked = isAnyBusy || hostLifecycleBusy;
  const menuTriggerId = `hg-card-menu-trigger-${pkg.id}`;
  const infoBtnId = `hg-plugin-info-trigger-${pkg.id}`;
  const uninstallBtnId = `hg-uninstall-trigger-${pkg.id}`;

  useEffect(() => {
    if (!menuOpen) {
      return;
    }
    const handlePointerDown = (event: PointerEvent) => {
      if (menuWrapRef.current && !menuWrapRef.current.contains(event.target as Node)) {
        setMenuOpen(false);
      }
    };
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setMenuOpen(false);
        const ownerDoc = menuWrapRef.current?.ownerDocument ?? document;
        (ownerDoc.getElementById(menuTriggerId) as HTMLElement | null)?.focus?.();
      }
    };
    const ownerDoc = menuWrapRef.current?.ownerDocument ?? document;
    ownerDoc.addEventListener('pointerdown', handlePointerDown, true);
    ownerDoc.addEventListener('keydown', handleKeyDown, true);
    return () => {
      ownerDoc.removeEventListener('pointerdown', handlePointerDown, true);
      ownerDoc.removeEventListener('keydown', handleKeyDown, true);
    };
  }, [menuOpen, menuTriggerId]);

  useEffect(() => {
    if (isAnyBusy && menuOpen) {
      setMenuOpen(false);
    }
  }, [isAnyBusy, menuOpen]);

  return (
    <article
      className={`hg-plugin-card hg-card-state-${pkg.status}${menuOpen ? ' is-menu-open' : ''}`}
      data-plugin-id={pkg.id}
      data-plugin-status={pkg.status}
    >
      {/* Top section: Icon + Title + Category/Status metadata + Summary */}
      <div className="hg-card-top">
        <div className="hg-plugin-icon-col">
          <div className="hg-plugin-icon-wrap" aria-hidden="true">
            {!imgFailed && iconUrl ? (
              <img
                src={iconUrl}
                alt={pkg.name}
                referrerPolicy="no-referrer"
                className="hg-plugin-icon-img"
                onError={() => setImgFailed(true)}
              />
            ) : (
              <div className="hg-plugin-icon-fallback">
                <HyperGlassIcon name={categoryFallbackIcon(pkg.category)} size={24} />
              </div>
            )}
          </div>
          {pkg.nativeProjected && (
            <span
              className="hg-pinned-indicator"
              data-testid={`hg-pinned-badge-${pkg.id}`}
              role="img"
              aria-label="已固定到官方市场"
              title="已固定到官方市场"
            >
              <HyperGlassIcon name="pin" size={13} />
            </span>
          )}
        </div>

        <div className="hg-plugin-head-meta">
          <div className="hg-plugin-title-row">
            <h3 className="hg-plugin-title">{pkg.name}</h3>
            <span className={`hg-status-label hg-tone-${vm.badgeTone}`}>
              {vm.badgeLabel}
            </span>
          </div>

          <div className="hg-plugin-kicker">
            <span>{pkg.categoryLabel || pkg.category}</span>
            <span aria-hidden="true">·</span>
            <span className="tabular-nums">ID {pkg.id}</span>
            {pkg.channel === 'candidate' && (
              <>
                <span aria-hidden="true">·</span>
                <span className="hg-candidate-text">候选通道</span>
              </>
            )}
          </div>

          <p className="hg-plugin-summary">{pkg.summary}</p>
        </div>
      </div>

      {/* Middle Divider + Version Row (with inline Upgrade/Rollback button when applicable) */}
      <div className="hg-card-version-row">
        <span className="hg-version-text tabular-nums">{vm.versionLineText}</span>

        {vm.versionInlineAction.kind === 'upgrade' && (
          <button
            type="button"
            className="hg-btn hg-btn-accent hg-btn-inline-version"
            disabled={lifecycleLocked}
            aria-label={`升级 ${pkg.name} 至 ${vm.versionInlineAction.targetVersion}`}
            onClick={() => onInstallOrUpdate(pkg)}
          >
            {isInstalling ? (
              <>
                <HyperGlassIcon name="spinner" size={14} className="hg-spin" />
                <span>正在升级…</span>
              </>
            ) : (
              <>
                <HyperGlassIcon name="upgrade-arrow" size={14} />
                <span>{vm.versionInlineAction.label}</span>
              </>
            )}
          </button>
        )}

        {vm.versionInlineAction.kind === 'rollback' && (
          <button
            type="button"
            className="hg-btn hg-btn-glass hg-btn-inline-version"
            disabled={lifecycleLocked}
            aria-label={`回退 ${pkg.name} 至仓库版本 ${vm.versionInlineAction.targetVersion}`}
            onClick={() => onInstallOrUpdate(pkg)}
          >
            {isInstalling ? (
              <>
                <HyperGlassIcon name="spinner" size={14} className="hg-spin" />
                <span>正在回退…</span>
              </>
            ) : (
              <>
                <HyperGlassIcon name="rollback" size={14} />
                <span>{vm.versionInlineAction.label}</span>
              </>
            )}
          </button>
        )}

        {vm.versionInlineAction.kind === 'redeploy' && (
          <button
            type="button"
            className="hg-btn hg-btn-accent hg-btn-inline-version"
            disabled={lifecycleLocked}
            aria-label={`重新部署 ${pkg.name}`}
            onClick={() => onInstallOrUpdate(pkg)}
          >
            {isInstalling ? (
              <>
                <HyperGlassIcon name="spinner" size={14} className="hg-spin" />
                <span>正在修复…</span>
              </>
            ) : (
              <>
                <HyperGlassIcon name="refresh" size={14} />
                <span>{vm.versionInlineAction.label}</span>
              </>
            )}
          </button>
        )}
      </div>

      {/* Bottom Action Bar: Strictly max 2 buttons on narrow screens */}
      <div className="hg-card-footer">
        {vm.footer.layout === 'install-only' && (
          <button
            type="button"
            className="hg-btn hg-btn-primary hg-btn-full"
            disabled={lifecycleLocked}
            aria-label={`安装 ${pkg.name}`}
            onClick={() => onInstallOrUpdate(pkg)}
          >
            {isInstalling ? (
              <>
                <HyperGlassIcon name="spinner" size={16} className="hg-spin" />
                <span>正在安装…</span>
              </>
            ) : (
              <>
                <HyperGlassIcon name="download-install" size={16} />
                <span>{vm.footer.primaryLabel}</span>
              </>
            )}
          </button>
        )}

        {vm.footer.layout === 'managed-active' && (
          <div className="hg-card-btn-pair">
            <button
              type="button"
              className="hg-btn hg-btn-primary hg-btn-open-main"
              disabled={!vm.footer.canOpen || isAnyBusy}
              aria-label={
                vm.footer.canOpen
                  ? `打开 ${pkg.name}`
                  : `${pkg.name} 入口不可用`
              }
              onClick={() => onOpenPlugin(pkg)}
            >
              <span>{vm.footer.openLabel}</span>
              {vm.footer.canOpen && (
                <HyperGlassIcon name="open-external" size={15} />
              )}
            </button>

            <div className="hg-card-menu-wrap" ref={menuWrapRef}>
              <button
                id={menuTriggerId}
                type="button"
                className="hg-btn hg-btn-glass hg-btn-card-more"
                disabled={isAnyBusy}
                aria-haspopup="menu"
                aria-expanded={menuOpen}
                aria-label={`${pkg.name} ${vm.footer.moreMenuLabel}`}
                onClick={() => setMenuOpen((prev) => !prev)}
              >
                {isUninstalling || isMenuBusy ? (
                  <HyperGlassIcon name="spinner" size={16} className="hg-spin" />
                ) : (
                  <HyperGlassIcon name="more-horizontal" size={18} />
                )}
              </button>

              {menuOpen && (
                <div
                  className="hg-card-menu-popover"
                  role="menu"
                  aria-label={`${pkg.name} 操作菜单`}
                >
                  <button
                    id={`hg-projection-toggle-${pkg.id}`}
                    type="button"
                    role="menuitem"
                    className="hg-card-menu-item"
                    disabled={!pkg.nativeProjectionAvailable || lifecycleLocked}
                    onClick={() => {
                      setMenuOpen(false);
                      onToggleProjection(pkg, !pkg.nativeProjected);
                    }}
                  >
                    <HyperGlassIcon name="pin" size={15} />
                    <span>{pkg.nativeProjected ? '取消固定原生入口' : '固定到原生入口'}</span>
                  </button>

                  <button
                    id={infoBtnId}
                    type="button"
                    role="menuitem"
                    className="hg-card-menu-item"
                    disabled={isAnyBusy}
                    onClick={() => {
                      setMenuOpen(false);
                      onOpenInfo(pkg, menuTriggerId);
                    }}
                  >
                    <HyperGlassIcon name="info-circle" size={15} />
                    <span>插件信息</span>
                  </button>

                  <div className="hg-card-menu-divider" role="separator" />

                  <button
                    id={uninstallBtnId}
                    type="button"
                    role="menuitem"
                    className="hg-card-menu-item hg-card-menu-item-danger"
                    disabled={lifecycleLocked}
                    onClick={() => {
                      setMenuOpen(false);
                      onRequestUninstall(pkg, menuTriggerId);
                    }}
                  >
                    <HyperGlassIcon name="trash-uninstall" size={15} />
                    <span>{vm.footer.uninstallLabel}</span>
                  </button>
                </div>
              )}
            </div>
          </div>
        )}

        {vm.footer.layout === 'external-readonly' && (
          <div className="hg-external-footer">
            <div className="hg-external-actions">
              {vm.footer.openLabel && (
                <button
                  type="button"
                  className="hg-btn hg-btn-glass"
                  disabled={isAnyBusy}
                  aria-label={`打开外部已安装插件 ${pkg.name}`}
                  onClick={() => onOpenPlugin(pkg)}
                >
                  <span>{vm.footer.openLabel}</span>
                  <HyperGlassIcon name="open-external" size={15} />
                </button>
              )}
              <button
                id={infoBtnId}
                type="button"
                className="hg-btn hg-btn-glass hg-btn-sm"
                disabled={isAnyBusy}
                aria-label={`查看 ${pkg.name} 插件信息`}
                onClick={() => onOpenInfo(pkg, infoBtnId)}
              >
                <HyperGlassIcon name="info-circle" size={14} />
                <span>插件信息</span>
              </button>
            </div>
            <span className="hg-external-notice">
              <HyperGlassIcon name="external-lock" size={14} />
              <span>{vm.footer.readonlyNotice}</span>
            </span>
          </div>
        )}
      </div>
    </article>
  );
};
