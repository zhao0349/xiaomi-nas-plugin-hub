import React, { useEffect, useRef, useState } from 'react';
import {
  derivePluginCardModel,
  type CatalogPackage,
} from '../lib/pluginCardState';
import { HyperGlassIcon, type HyperGlassIconName } from './HyperGlassIcon';
import { PluginInstallButton } from './PluginInstallButton';
import type { OperationSnapshot } from '../lib/operationState';

export type PluginCardBusyAction = 'install' | 'uninstall' | 'clean_data' | 'projection' | 'cache' | null;

export interface PluginCardProps {
  pkg: CatalogPackage;
  iconUrl: string;
  busyAction: PluginCardBusyAction;
  hostLifecycleBusy?: boolean;
  installOperation?: OperationSnapshot;
  onCancelDownload: (operationId: string) => Promise<void>;
  onInstallOrUpdate: (pkg: CatalogPackage) => void;
  onRequestUninstall: (pkg: CatalogPackage, triggerId: string) => void;
  onRequestCleanData?: (pkg: CatalogPackage, triggerId: string) => void;
  onToggleProjection: (pkg: CatalogPackage, nextEnabled: boolean) => void;
  onCheckUpdate?: (pkg: CatalogPackage, triggerId: string) => void;
  onSetUpdateIgnore?: (pkg: CatalogPackage, mode: 'none' | 'version' | 'all') => void;
  onOpenDiagnostics?: (pkg: CatalogPackage, triggerId: string) => void;
  onOpenInfo: (pkg: CatalogPackage, triggerId: string) => void;
  onOpenPlugin: (pkg: CatalogPackage) => void;
  onShowSignature: (message: string) => void;
}

const signatureLabels = {
  official: '已验签·来自原作者一方分发',
  thirdParty: '三方签名·来自其他作者，原作者不对其做任何担保',
  unsigned: '无签名·无法验证其来源与完整性，仅建议临时测试使用',
};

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
  installOperation,
  onCancelDownload,
  onInstallOrUpdate,
  onRequestUninstall,
  onRequestCleanData,
  onToggleProjection,
  onCheckUpdate,
  onSetUpdateIgnore,
  onOpenDiagnostics,
  onOpenInfo,
  onOpenPlugin,
  onShowSignature,
}) => {
  const [imgFailed, setImgFailed] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const menuWrapRef = useRef<HTMLDivElement | null>(null);
  const vm = derivePluginCardModel(pkg);
  const signature = pkg.managed && pkg.installedVersion ? pkg.signatureStatus : undefined;
  const isInstalling = busyAction === 'install';
  const isUninstalling = busyAction === 'uninstall';
  const isCleaningData = busyAction === 'clean_data';
  const isMenuBusy = busyAction === 'projection' || busyAction === 'cache';
  const isAnyBusy = busyAction !== null;
  const lifecycleLocked = isAnyBusy || hostLifecycleBusy;
  const menuTriggerId = `hg-card-menu-trigger-${pkg.id}`;
  const infoBtnId = `hg-plugin-info-trigger-${pkg.id}`;
  const uninstallBtnId = `hg-uninstall-trigger-${pkg.id}`;
  const cleanDataBtnId = `hg-clean-data-trigger-${pkg.id}`;

  const renderMoreMenu = (opts: {
    showPin: boolean;
    dangerAction?: { id: string; label: string; onClick: () => void };
  }) => (
    <div className="hg-card-menu-wrap" ref={menuWrapRef}>
      <button
        id={menuTriggerId}
        type="button"
        className="hg-btn hg-btn-glass hg-btn-card-more"
        disabled={isAnyBusy}
        aria-haspopup="menu"
        aria-expanded={menuOpen}
        aria-label={`${pkg.name} 更多操作`}
        onClick={() => setMenuOpen((prev) => !prev)}
      >
        {isUninstalling || isCleaningData || isMenuBusy ? (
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
          {opts.showPin && (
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
          )}

          {pkg.managed && pkg.installedVersion && vm.footer.layout === 'managed-active' && onOpenDiagnostics && (
            <button type="button" role="menuitem" className="hg-card-menu-item" onClick={() => {
              setMenuOpen(false);
              onOpenDiagnostics(pkg, menuTriggerId);
            }}>
              <HyperGlassIcon name="diagnostics" size={15} />
              <span>导出本插件诊断</span>
            </button>
          )}

          {opts.showPin && onCheckUpdate && (
            <button
              id={`hg-check-update-${pkg.id}`}
              type="button"
              role="menuitem"
              className="hg-card-menu-item"
              disabled={isAnyBusy}
              onClick={() => {
                setMenuOpen(false);
                onCheckUpdate(pkg, menuTriggerId);
              }}
            >
              <HyperGlassIcon name="refresh" size={15} />
              <span>检查更新</span>
            </button>
          )}

          {opts.showPin && onSetUpdateIgnore && (
            pkg.ignoreRule ? (
              <button
                id={`hg-unignore-update-${pkg.id}`}
                type="button"
                role="menuitem"
                className="hg-card-menu-item"
                disabled={isAnyBusy}
                onClick={() => {
                  setMenuOpen(false);
                  onSetUpdateIgnore(pkg, 'none');
                }}
              >
                <HyperGlassIcon name="check-circle" size={15} />
                <span>取消忽略更新</span>
              </button>
            ) : (
              <>
                {pkg.status === 'update_available' && (
                  <button
                    id={`hg-ignore-version-${pkg.id}`}
                    type="button"
                    role="menuitem"
                    className="hg-card-menu-item"
                    disabled={isAnyBusy}
                    onClick={() => {
                      setMenuOpen(false);
                      onSetUpdateIgnore(pkg, 'version');
                    }}
                  >
                    <HyperGlassIcon name="eye-off" size={15} />
                    <span>忽略此版本</span>
                  </button>
                )}
                <button
                  id={`hg-ignore-all-${pkg.id}`}
                  type="button"
                  role="menuitem"
                  className="hg-card-menu-item"
                  disabled={isAnyBusy}
                  onClick={() => {
                    setMenuOpen(false);
                    onSetUpdateIgnore(pkg, 'all');
                  }}
                >
                  <HyperGlassIcon name="eye-off" size={15} />
                  <span>永久忽略更新</span>
                </button>
              </>
            )
          )}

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

          {opts.dangerAction && (
            <>
              <div className="hg-card-menu-divider" role="separator" />
              <button
                id={opts.dangerAction.id}
                type="button"
                role="menuitem"
                className="hg-card-menu-item hg-card-menu-item-danger"
                disabled={lifecycleLocked}
                onClick={() => {
                  setMenuOpen(false);
                  opts.dangerAction?.onClick();
                }}
              >
                <HyperGlassIcon name="trash-uninstall" size={15} />
                <span>{opts.dangerAction.label}</span>
              </button>
            </>
          )}
        </div>
      )}
    </div>
  );

  useEffect(() => {
    if (!menuOpen) {
      return;
    }
    const handlePointerDown = (event: PointerEvent) => {
      const path = typeof event.composedPath === 'function' ? event.composedPath() : [];
      if (
        menuWrapRef.current &&
        !path.includes(menuWrapRef.current) &&
        !menuWrapRef.current.contains(event.target as Node)
      ) {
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
          {(signature || pkg.nativeProjected) && <div className="hg-plugin-icon-badges">
            {signature && (
              <button type="button" className="hg-signature-badge" data-signature={signature}
                title={signatureLabels[signature]} aria-label={signatureLabels[signature]}
                onClick={() => onShowSignature(signatureLabels[signature])}>
                {signature === 'official' ? <HyperGlassIcon name="shield-check" size={20} /> : (
                  <svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true" fill="none"
                    stroke="currentColor" strokeWidth="1.75" strokeLinejoin="round" strokeLinecap="round">
                    <path d="M12 3L4.5 6.2v5.3c0 5 3.2 8.8 7.5 10 4.3-1.2 7.5-5 7.5-10V6.2L12 3z"
                      fill="currentColor" fillOpacity="var(--svg-duotone-opacity, 0.16)" />
                    <path d="M12 7.8v5.1m0 3.15h.01" />
                  </svg>
                )}
              </button>
            )}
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
          </div>}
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
            {pkg.sourceName && <span>{pkg.sourceName}</span>}
          </div>

          <p className="hg-plugin-summary">{pkg.summary}</p>
          {pkg.sourceIssue && <p className="hg-source-issue">{pkg.sourceIssue}</p>}
        </div>
      </div>

      {/* Middle Divider + Version Row (with inline Upgrade/Rollback button when applicable) */}
      <div className="hg-card-version-row">
        <span className="hg-version-text tabular-nums">{vm.versionLineText}</span>

        {vm.versionInlineAction.kind !== 'none' && (
          <PluginInstallButton
            inline
            pluginName={pkg.name}
            label={vm.versionInlineAction.label}
            icon={vm.versionInlineAction.kind === 'upgrade' ? 'upgrade-arrow' : 'refresh'}
            busy={isInstalling}
            locked={lifecycleLocked}
            operation={installOperation}
            onInstall={() => onInstallOrUpdate(pkg)}
            onCancel={onCancelDownload}
          />
        )}
      </div>

      {/* Bottom Action Bar: Strictly max 2 buttons on narrow screens */}
      <div className="hg-card-footer">
        {vm.footer.layout === 'not-installed' && (
          <div className="hg-card-btn-pair">
            {vm.footer.canInstall ? (
              <PluginInstallButton
                pluginName={pkg.name}
                label={vm.footer.primaryLabel}
                icon="download-install"
                busy={isInstalling}
                locked={lifecycleLocked || Boolean(pkg.sourceIssue)}
                operation={installOperation}
                onInstall={() => onInstallOrUpdate(pkg)}
                onCancel={onCancelDownload}
              />
            ) : (
              <span className="hg-retained-notice">仅保留本地数据</span>
            )}
            {renderMoreMenu({
              showPin: false,
              dangerAction: vm.footer.canCleanData
                ? {
                    id: cleanDataBtnId,
                    label: '清理数据',
                    onClick: () => onRequestCleanData?.(pkg, menuTriggerId),
                  }
                : undefined,
            })}
          </div>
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

            {renderMoreMenu({
              showPin: true,
              dangerAction: {
                id: uninstallBtnId,
                label: vm.footer.uninstallLabel,
                onClick: () => onRequestUninstall(pkg, menuTriggerId),
              },
            })}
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
