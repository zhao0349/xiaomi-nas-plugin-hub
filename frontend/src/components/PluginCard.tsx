import React, { useState } from 'react';
import {
  derivePluginCardModel,
  type CatalogPackage,
} from '../lib/pluginCardState';
import { HyperGlassIcon, type HyperGlassIconName } from './HyperGlassIcon';

export interface PluginCardProps {
  pkg: CatalogPackage;
  iconUrl: string;
  busyAction: 'install' | 'uninstall' | null;
  onInstallOrUpdate: (pkg: CatalogPackage) => void;
  onRequestUninstall: (pkg: CatalogPackage, triggerId: string) => void;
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
    default:
      return 'hub-prism';
  }
}

export const PluginCard: React.FC<PluginCardProps> = ({
  pkg,
  iconUrl,
  busyAction,
  onInstallOrUpdate,
  onRequestUninstall,
  onOpenPlugin,
}) => {
  const [imgFailed, setImgFailed] = useState(false);
  const vm = derivePluginCardModel(pkg);
  const isInstalling = busyAction === 'install';
  const isUninstalling = busyAction === 'uninstall';
  const isAnyBusy = busyAction !== null;
  const uninstallBtnId = `hg-uninstall-trigger-${pkg.id}`;

  return (
    <article
      className={`hg-plugin-card hg-card-state-${pkg.status}`}
      data-plugin-id={pkg.id}
      data-plugin-status={pkg.status}
    >
      {/* Top section: Icon + Title + Category/Status metadata + Summary */}
      <div className="hg-card-top">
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
            disabled={isAnyBusy}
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
            disabled={isAnyBusy}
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
            disabled={isAnyBusy}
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
            disabled={isAnyBusy}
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

            <button
              id={uninstallBtnId}
              type="button"
              className="hg-btn hg-btn-danger-subtle"
              disabled={isAnyBusy}
              aria-label={`卸载 ${pkg.name}`}
              onClick={() => onRequestUninstall(pkg, uninstallBtnId)}
            >
              {isUninstalling ? (
                <>
                  <HyperGlassIcon name="spinner" size={15} className="hg-spin" />
                  <span>正在卸载…</span>
                </>
              ) : (
                <>
                  <HyperGlassIcon name="trash-uninstall" size={15} />
                  <span>{vm.footer.uninstallLabel}</span>
                </>
              )}
            </button>
          </div>
        )}

        {vm.footer.layout === 'external-readonly' && (
          <div className="hg-external-footer">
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
