import React from 'react';
import { CountBadge } from '../components/CountBadge';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import type { LanPasswordView } from '../components/LanPasswordPage';
import { NotificationBell } from '../components/NotificationBell';
import { SrOnly } from '../components/SrOnly';
import { ThemeSwitch } from '../components/ThemeProvider';
import type { RuntimeCapabilities } from '../lib/navigation';
import type { useMenuKeyboard } from '../lib/useMenuKeyboard';
import { isBatchActive, type UpdateCenterSnapshot } from '../lib/updateCenterState';

export interface HubTopbarProps {
  hubUrl: (path: string) => string;
  marketVisible: boolean;
  view: 'checking' | 'market' | LanPasswordView;
  loading: boolean;
  refreshing: boolean;
  onRefresh: () => void;
  updateSnapshot: UpdateCenterSnapshot | null;
  reconnectingHub: boolean;
  updateCenterOpen: boolean;
  onOpenUpdateCenter: () => void;
  onOpenUpdateCenterFromNotification: (batchId?: string) => void;
  hubMenuOpen: boolean;
  hubMenuWrapRef: React.RefObject<HTMLDivElement | null>;
  hubMenuKeys: ReturnType<typeof useMenuKeyboard>;
  onOpenAddWebApp: (triggerId: string) => void;
  onOpenCustomInstall: () => void;
  onOpenDiagnostics: (triggerId: string) => void;
  onOpenAbout: () => void;
  capabilities: RuntimeCapabilities;
  sessionToken: string;
  onOpenResetPassword: () => void;
  onLanLogout: () => void;
}

export const HubTopbar: React.FC<HubTopbarProps> = ({
  hubUrl,
  marketVisible,
  view,
  loading,
  refreshing,
  onRefresh,
  updateSnapshot,
  reconnectingHub,
  updateCenterOpen,
  onOpenUpdateCenter,
  onOpenUpdateCenterFromNotification,
  hubMenuOpen,
  hubMenuWrapRef,
  hubMenuKeys,
  onOpenAddWebApp,
  onOpenCustomInstall,
  onOpenDiagnostics,
  onOpenAbout,
  capabilities,
  sessionToken,
  onOpenResetPassword,
  onLanLogout,
}) => {
  const ucBadgeCount = updateSnapshot?.badgeCount ?? 0;
  const ucBadgeText = ucBadgeCount > 99 ? '99+' : ucBadgeCount > 0 ? String(ucBadgeCount) : '';
  const ucActive = isBatchActive(updateSnapshot?.batch) || reconnectingHub;

  return (
    <header className="hg-topbar">
      <div className="hg-topbar-inner">
        {/* Zone 1: Brand Wordmark */}
        <div className="hg-brand-zone">
          <img className="hg-brand-logo" src={hubUrl('icon.png')} alt="" />
          <h1 className="hg-brand-title">小米 NAS 社区插件中心</h1>
        </div>

        {/* Zone 2: Refresh Action + Compact ··· Overflow Menu (ThemeSwitch, Diagnostics, LAN Logout) */}
        {(marketVisible || view === 'login') && (
          <div className="hg-topbar-actions">
            {marketVisible && (
              <button
                id="refreshBtn"
                type="button"
                className="hg-btn hg-btn-glass hg-btn-refresh"
                aria-label={refreshing ? '正在刷新状态' : '刷新状态'}
                disabled={loading || refreshing}
                onClick={onRefresh}
              >
                <HyperGlassIcon
                  name={refreshing ? 'spinner' : 'refresh'}
                  size={15}
                  className={refreshing ? 'hg-spin' : ''}
                />
                <span className="hg-refresh-text">{refreshing ? '正在刷新…' : '刷新状态'}</span>
              </button>
            )}

            {marketVisible && (
              <button
                id="updateCenterBtn"
                data-testid="hg-update-center-btn"
                type="button"
                className={`hg-btn hg-btn-glass hg-btn-topbar-compact hg-notif-bell-btn hg-update-center-btn${
                  ucActive ? ' is-active' : ''
                }`}
                aria-haspopup="dialog"
                aria-expanded={updateCenterOpen}
                onClick={onOpenUpdateCenter}
              >
                {ucActive ? (
                  <span className="hg-notif-active-fx" aria-hidden="true">
                    <span className="hg-notif-active-glow">
                      <span className="hg-notif-active-glow-ring" />
                    </span>
                    <span className="hg-notif-active-ring" />
                  </span>
                ) : null}
                <HyperGlassIcon
                  name={ucActive ? 'spinner' : 'upgrade-arrow'}
                  size={18}
                  className={ucActive ? 'hg-spin' : undefined}
                />
                <SrOnly>
                  {ucBadgeCount > 0 ? `更新中心（${ucBadgeCount} 项可用更新）` : '更新中心'}
                </SrOnly>
                <CountBadge
                  text={ucBadgeText}
                  tone="primary"
                  testId="hg-update-center-badge"
                />
              </button>
            )}

            {marketVisible && (
              <NotificationBell
                onOpenUpdateCenter={onOpenUpdateCenterFromNotification}
              />
            )}

            <div className="hg-topbar-menu-wrap" ref={hubMenuWrapRef} onBlur={hubMenuKeys.onBlur}>
              <button
                id="hubMoreMenuBtn"
                data-testid="hg-hub-more-btn"
                type="button"
                className="hg-btn hg-btn-glass hg-btn-topbar-compact"
                aria-haspopup="menu"
                aria-expanded={hubMenuOpen}
                aria-label="更多操作"
                onClick={hubMenuKeys.toggle}
                onKeyDown={hubMenuKeys.onTriggerKeyDown}
                aria-controls={hubMenuOpen ? 'hubMoreMenuBtn-menu' : undefined}
              >
                <HyperGlassIcon name="menu-lines" size={18} />
              </button>

              {hubMenuOpen && (
                <div
                  className="hg-topbar-menu-popover"
                  role="menu"
                  id="hubMoreMenuBtn-menu"
                  onKeyDown={hubMenuKeys.onMenuKeyDown}
                  aria-label="插件中心更多操作"
                  data-testid="hg-hub-more-menu"
                >
                  <div className="hg-menu-theme-section">
                    <div className="hg-menu-section-label">主题切换</div>
                    <ThemeSwitch className="hg-menu-theme-switch" menu />
                  </div>

                  {marketVisible && (
                    <>
                      <div className="hg-card-menu-divider" role="separator" />
                      <button
                        id="addWebAppBtn"
                        type="button"
                        role="menuitem"
                        tabIndex={-1}
                        className="hg-card-menu-item"
                        onClick={() => {
                          hubMenuKeys.close();
                          onOpenAddWebApp('hubMoreMenuBtn');
                        }}
                      >
                        <HyperGlassIcon name="docker-box" size={15} />
                        <span>添加 Web 应用卡片</span>
                      </button>
                      <button
                        type="button"
                        role="menuitem"
                        tabIndex={-1}
                        className="hg-card-menu-item"
                        onClick={() => {
                          hubMenuKeys.close();
                          onOpenCustomInstall();
                        }}
                      >
                        <HyperGlassIcon name="download-install" size={15} />
                        <span>自定义安装</span>
                      </button>
                      <button
                        id="diagnosticsBtn"
                        type="button"
                        role="menuitem"
                        tabIndex={-1}
                        className="hg-card-menu-item"
                        onClick={() => {
                          hubMenuKeys.close();
                          onOpenDiagnostics('hubMoreMenuBtn');
                        }}
                      >
                        <HyperGlassIcon name="diagnostics" size={15} />
                        <span>导出诊断信息</span>
                      </button>
                      <button
                        type="button"
                        role="menuitem"
                        tabIndex={-1}
                        className="hg-card-menu-item"
                        onClick={() => {
                          hubMenuKeys.close();
                          onOpenAbout();
                        }}
                      >
                        <HyperGlassIcon name="info-circle" size={15} />
                        <span>关于</span>
                      </button>
                    </>
                  )}

                  {marketVisible && capabilities.entryMode === 'lan-direct' && sessionToken && (
                    <button
                      id="changeLanPasswordBtn"
                      type="button"
                      role="menuitem"
                      tabIndex={-1}
                      className="hg-card-menu-item"
                      onClick={() => {
                        hubMenuKeys.close();
                        onOpenResetPassword();
                      }}
                    >
                      <HyperGlassIcon name="external-lock" size={15} />
                      <span>重置密码</span>
                    </button>
                  )}

                  {capabilities.entryMode === 'lan-direct' &&
                    marketVisible &&
                    Boolean(sessionToken) && (
                      <>
                        <div className="hg-card-menu-divider" role="separator" />
                        <button
                          id="lanLogoutBtn"
                          type="button"
                          role="menuitem"
                          tabIndex={-1}
                          className="hg-card-menu-item hg-card-menu-item-danger"
                          onClick={() => {
                            hubMenuKeys.close();
                            onLanLogout();
                          }}
                        >
                          <HyperGlassIcon name="logout" size={15} />
                          <span>退出登录</span>
                        </button>
                      </>
                    )}
                </div>
              )}
            </div>
          </div>
        )}
      </div>
    </header>
  );
};
