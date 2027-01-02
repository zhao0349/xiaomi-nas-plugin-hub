import { useMenuKeyboard } from '../lib/useMenuKeyboard';
import React, { useEffect, useRef, useState } from 'react';
import {
  derivePluginCardModel,
  normalizeServiceStatus,
  type CatalogPackage,
  type PluginServiceAction,
} from '../lib/pluginCardState';
import { AnimatedPopover } from './AnimatedPopover';
import { HyperGlassIcon, type HyperGlassIconName } from './HyperGlassIcon';
import { PluginInstallButton } from './PluginInstallButton';
import { SrOnly } from './SrOnly';
import type { OperationSnapshot } from '../lib/operationState';
import type { ToastOptions, ToastTone } from '../lib/notificationCenter';

export type PluginCardBusyAction =
  | 'install'
  | 'uninstall'
  | 'clean_data'
  | 'projection'
  | 'cache'
  | PluginServiceAction
  | null;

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
  onControlService?: (pkg: CatalogPackage, action: PluginServiceAction) => void;
  onToggleProjection: (pkg: CatalogPackage, nextEnabled: boolean) => void;
  onCheckUpdate?: (pkg: CatalogPackage, triggerId: string) => void;
  onSetUpdateIgnore?: (pkg: CatalogPackage, mode: 'none' | 'version' | 'all') => void;
  onOpenDiagnostics?: (pkg: CatalogPackage, triggerId: string) => void;
  onOpenInfo: (pkg: CatalogPackage, triggerId: string) => void;
  onOpenPlugin: (pkg: CatalogPackage) => void;
  onShowSignature: (message: string, options?: ToastOptions) => void;
}

const signatureLabels = {
  official: '已验签·来自原作者一方分发',
  thirdParty: '三方签名·来自其他作者，原作者不对其做任何担保',
  unsigned: '无签名·无法验证其来源与完整性，仅建议临时测试使用',
};

export const signatureToastTones: Record<keyof typeof signatureLabels, ToastTone> = {
  official: 'success',
  thirdParty: 'warn',
  unsigned: 'error',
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
  onControlService,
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
  const menuKeys = useMenuKeyboard(menuOpen, setMenuOpen, menuWrapRef);
  const vm = derivePluginCardModel(pkg);
  const signature = pkg.managed && pkg.installedVersion ? pkg.signatureStatus : undefined;
  const isInstalling = busyAction === 'install';
  const isUninstalling = busyAction === 'uninstall';
  const isCleaningData = busyAction === 'clean_data';
  const isServiceBusy = busyAction === 'start' || busyAction === 'stop' || busyAction === 'restart';
  const isMenuBusy = busyAction === 'projection' || busyAction === 'cache' || isServiceBusy;
  const isAnyBusy = busyAction !== null;
  const lifecycleLocked = isAnyBusy || hostLifecycleBusy;
  const normalizedSvcStatus = normalizeServiceStatus(pkg.serviceStatus);
  const canControlService = Boolean(
    pkg.managed && pkg.installedVersion && vm.footer.layout === 'managed-active' && onControlService,
  );
  const showStartMenuItem =
    canControlService &&
    normalizedSvcStatus !== 'active' &&
    normalizedSvcStatus !== 'reloading' &&
    normalizedSvcStatus !== 'activating';
  const showStopMenuItem =
    canControlService &&
    normalizedSvcStatus !== 'inactive' &&
    normalizedSvcStatus !== 'failed' &&
    normalizedSvcStatus !== 'deactivating';
  const showRestartMenuItem = canControlService;
  const menuTriggerId = `hg-card-menu-trigger-${pkg.id}`;
  const infoBtnId = `hg-plugin-info-trigger-${pkg.id}`;
  const uninstallBtnId = `hg-uninstall-trigger-${pkg.id}`;
  const cleanDataBtnId = `hg-clean-data-trigger-${pkg.id}`;

  const renderMoreMenu = (opts: {
    showPin: boolean;
    dangerAction?: { id: string; label: string; onClick: () => void };
  }) => (
    <div className="hg-card-menu-wrap" ref={menuWrapRef} onBlur={menuKeys.onBlur}>
      <button
        id={menuTriggerId}
        type="button"
        className="hg-btn hg-btn-glass hg-btn-card-more"
        disabled={isAnyBusy}
        aria-haspopup="menu"
        aria-expanded={menuOpen}
        aria-label={`${pkg.name} 更多操作`}
        onClick={menuKeys.toggle}
        onKeyDown={menuKeys.onTriggerKeyDown}
        aria-controls={menuOpen ? menuTriggerId + "-menu" : undefined}
      >
        {isUninstalling || isCleaningData || isMenuBusy ? (
          <HyperGlassIcon name="spinner" size={16} className="hg-spin" />
        ) : (
          <HyperGlassIcon name="more-horizontal" size={18} />
        )}
      </button>

      <AnimatedPopover
        isOpen={menuOpen}
        className="hg-card-menu-popover"
        role="menu"
        id={menuTriggerId + '-menu'}
        onKeyDown={menuKeys.onMenuKeyDown}
        ariaLabel={`${pkg.name} 操作菜单`}
      >
          {canControlService && (
            <>
              {showStartMenuItem && (
                <button
                  id={`hg-service-start-${pkg.id}`}
                  type="button"
                  role="menuitem"
                  tabIndex={-1}
                  className="hg-card-menu-item"
                  disabled={lifecycleLocked}
                  onClick={() => {
                    menuKeys.close();
                    onControlService?.(pkg, 'start');
                  }}
                >
                  <HyperGlassIcon name="play" size={15} />
                  <span>启动服务</span>
                </button>
              )}
              {showRestartMenuItem && (
                <button
                  id={`hg-service-restart-${pkg.id}`}
                  type="button"
                  role="menuitem"
                  tabIndex={-1}
                  className="hg-card-menu-item"
                  disabled={lifecycleLocked}
                  onClick={() => {
                    menuKeys.close();
                    onControlService?.(pkg, 'restart');
                  }}
                >
                  <HyperGlassIcon name="refresh" size={15} />
                  <span>重启服务</span>
                </button>
              )}
              {showStopMenuItem && (
                <button
                  id={`hg-service-stop-${pkg.id}`}
                  type="button"
                  role="menuitem"
                  tabIndex={-1}
                  className="hg-card-menu-item"
                  disabled={lifecycleLocked}
                  onClick={() => {
                    menuKeys.close();
                    onControlService?.(pkg, 'stop');
                  }}
                >
                  <HyperGlassIcon name="stop-square" size={15} />
                  <span>停止服务</span>
                </button>
              )}
              <div className="hg-card-menu-divider" role="separator" />
            </>
          )}

          {opts.showPin && (
            <button
              id={`hg-projection-toggle-${pkg.id}`}
              type="button"
              role="menuitem"
              tabIndex={-1}
              className="hg-card-menu-item"
              disabled={!pkg.nativeProjectionAvailable || lifecycleLocked}
              onClick={() => {
                menuKeys.close();
                onToggleProjection(pkg, !pkg.nativeProjected);
              }}
            >
              <HyperGlassIcon name="pin" size={15} />
              <span>{pkg.nativeProjected ? '取消固定原生入口' : '固定到原生入口'}</span>
            </button>
          )}

          {pkg.managed && pkg.installedVersion && vm.footer.layout === 'managed-active' && onOpenDiagnostics && (
            <button type="button" role="menuitem" tabIndex={-1} className="hg-card-menu-item" onClick={() => {
              menuKeys.close();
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
              tabIndex={-1}
              className="hg-card-menu-item"
              disabled={isAnyBusy}
              onClick={() => {
                menuKeys.close();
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
                tabIndex={-1}
                className="hg-card-menu-item"
                disabled={isAnyBusy}
                onClick={() => {
                  menuKeys.close();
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
                    tabIndex={-1}
                    className="hg-card-menu-item"
                    disabled={isAnyBusy}
                    onClick={() => {
                      menuKeys.close();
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
                  tabIndex={-1}
                  className="hg-card-menu-item"
                  disabled={isAnyBusy}
                  onClick={() => {
                    menuKeys.close();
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
            tabIndex={-1}
            className="hg-card-menu-item"
            disabled={isAnyBusy}
            onClick={() => {
              menuKeys.close();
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
                tabIndex={-1}
                className="hg-card-menu-item hg-card-menu-item-danger"
                disabled={lifecycleLocked}
                onClick={() => {
                  menuKeys.close();
                  opts.dangerAction?.onClick();
                }}
              >
                <HyperGlassIcon name="trash-uninstall" size={15} />
                <span>{opts.dangerAction.label}</span>
              </button>
            </>
          )}
      </AnimatedPopover>
    </div>
  );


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
                onClick={() => onShowSignature(signatureLabels[signature], { tone: signatureToastTones[signature] })}>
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
            <h2 className="hg-plugin-title">{pkg.name}</h2>
            <div className="hg-status-badges">
              {vm.serviceBadge && (
                <span
                  className={`hg-status-label hg-tone-${vm.serviceBadge.tone}`}
                  data-service-status={vm.serviceBadge.state}
                >
                  {vm.serviceBadge.label}
                </span>
              )}
              <span
                className={`hg-status-label hg-tone-${vm.badgeTone}`}
                data-service-status={!vm.serviceBadge && pkg.managed ? normalizedSvcStatus || undefined : undefined}
              >
                {vm.badgeLabel}
              </span>
            </div>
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
              onClick={() => onOpenPlugin(pkg)}
            >
              <span>{vm.footer.openLabel}</span>
              <SrOnly>{`：${pkg.name}`}</SrOnly>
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
                  onClick={() => onOpenPlugin(pkg)}
                >
                  <span>{vm.footer.openLabel}</span>
                  <SrOnly>{`：外部已安装插件 ${pkg.name}`}</SrOnly>
                  <HyperGlassIcon name="open-external" size={15} />
                </button>
              )}
              <button
                id={infoBtnId}
                type="button"
                className="hg-btn hg-btn-glass hg-btn-sm"
                disabled={isAnyBusy}
                onClick={() => onOpenInfo(pkg, infoBtnId)}
              >
                <HyperGlassIcon name="info-circle" size={14} />
                <span>插件信息</span>
                <SrOnly>{`：${pkg.name}`}</SrOnly>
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
