import React from 'react';
import { AdaptivePicker } from '../components/AdaptivePicker';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import { LanPasswordPage, type LanPasswordView } from '../components/LanPasswordPage';
import { LiveStatusRegion } from '../components/LiveStatusRegion';
import { OfficialAppsMonitor } from '../components/OfficialAppsMonitor';
import { PluginCard, type PluginCardBusyAction } from '../components/PluginCard';
import { SegmentedControl, type SegmentedOption } from '../components/SegmentedControl';
import { WebAppSection } from '../components/WebAppSection';
import { resolveAuthSecurityRecoveryHint, type HubAuthSecurityStatus } from '../lib/authSecurityState';
import { DEFAULT_STATUS_DEBOUNCE_MS } from '../lib/liveStatusAnnouncement';
import {
  formatHostChannelLabel,
  type FrontendHostChannel,
  type RuntimeCapabilities,
} from '../lib/navigation';
import type { OperationSnapshot } from '../lib/operationState';
import type { AdaptivePickerOption } from '../lib/pickerState';
import type {
  CatalogPackage,
  CatalogPayload,
  CatalogSortBy,
  CatalogStatusFilter,
  PluginServiceAction,
} from '../lib/pluginCardState';
import type { UpdateIgnoreMode } from '../lib/updateCenterState';
import type { MarketEmptyDisplayState, WebAppCardItem } from '../lib/webApps';

export interface HubStoreMainProps {
  marketVisible: boolean;
  view: 'checking' | 'market' | LanPasswordView;
  marketStatusAnnouncement: string;
  catalog: CatalogPayload;
  installedCount: number;
  hostChannel: FrontendHostChannel;
  capabilities: RuntimeCapabilities;
  authSecurity: HubAuthSecurityStatus | null;
  authSecurityChecking: boolean;
  onResetPasswordView: () => void;
  onRecheckAuthSecurity: () => void;
  authBusy: boolean;
  authError: string | null;
  onLanLogin: (event: React.FormEvent<HTMLFormElement>) => Promise<void>;
  onPasswordReset: (event: React.FormEvent<HTMLFormElement>) => Promise<void>;
  onCancelAuthView: () => void;
  categoryOptions: SegmentedOption[];
  activeCategory: string;
  onSelectCategory: (nextCategory: string) => void;
  searchQuery: string;
  onChangeSearch: (nextQuery: string) => void;
  onClearSearch: () => void;
  activeSecondaryFilterCount: number;
  mobileFiltersOpen: boolean;
  onToggleMobileFilters: () => void;
  statusOptions: SegmentedOption[];
  statusFilter: CatalogStatusFilter;
  onSelectStatusFilter: (nextStatus: CatalogStatusFilter) => void;
  sourcePickerOptions: AdaptivePickerOption<string>[];
  sourceFilter: string;
  onSelectSourceFilter: (nextSource: string) => void;
  sortPickerOptions: readonly AdaptivePickerOption<CatalogSortBy>[];
  sortBy: CatalogSortBy;
  onSelectSortBy: (nextSort: CatalogSortBy) => void;
  loading: boolean;
  errorMessage: string | null;
  onRetryCatalog: () => void;
  filteredPackages: CatalogPackage[];
  marketEmptyDisplayState: MarketEmptyDisplayState;
  hasActiveSearch: boolean;
  hasActiveMarketFilters: boolean;
  onResetMarketFilters: () => void;
  resolveEffectiveBusyAction: (pluginId: string) => PluginCardBusyAction;
  safeHubIconUrl: (rawPath: string) => string;
  activeHubOps: OperationSnapshot[];
  onCancelDownload: (opId: string) => Promise<void>;
  hasActiveHostLifecycleOp: boolean;
  onInstallOrUpdate: (pkg: CatalogPackage) => void;
  onRequestUninstall: (pkg: CatalogPackage, triggerElementId: string) => void;
  onRequestCleanData: (pkg: CatalogPackage, triggerElementId: string) => void;
  onControlService: (pkg: CatalogPackage, action: PluginServiceAction) => void;
  onToggleProjection: (pkg: CatalogPackage, nextEnabled: boolean) => void;
  onCheckUpdate: (pkg: CatalogPackage, triggerId: string) => void;
  onSetUpdateIgnore: (pkg: CatalogPackage, mode: UpdateIgnoreMode | 'none') => void;
  onOpenDiagnostics: (triggerId: string, pkg: CatalogPackage) => void;
  onOpenInfo: (pkg: CatalogPackage, triggerId: string) => void;
  onOpenPlugin: (pkg: CatalogPackage) => void;
  onShowSignature: (msg: string) => void;
  filteredWebApps: WebAppCardItem[];
  totalWebAppsCount: number;
  webAppsLoading: boolean;
  busyWebAppKey: string | null;
  hubUrl: (path: string) => string;
  onAddWebApp: (triggerId: string) => void;
  onEditWebApp: (card: WebAppCardItem, triggerId: string) => void;
  onToggleWebAppPin: (card: WebAppCardItem) => Promise<void>;
  onDeleteWebApp: (card: WebAppCardItem) => Promise<boolean>;
}

export const HubStoreMain: React.FC<HubStoreMainProps> = ({
  marketVisible,
  view,
  marketStatusAnnouncement,
  catalog,
  installedCount,
  hostChannel,
  capabilities,
  authSecurity,
  authSecurityChecking,
  onResetPasswordView,
  onRecheckAuthSecurity,
  authBusy,
  authError,
  onLanLogin,
  onPasswordReset,
  onCancelAuthView,
  categoryOptions,
  activeCategory,
  onSelectCategory,
  searchQuery,
  onChangeSearch,
  onClearSearch,
  activeSecondaryFilterCount,
  mobileFiltersOpen,
  onToggleMobileFilters,
  statusOptions,
  statusFilter,
  onSelectStatusFilter,
  sourcePickerOptions,
  sourceFilter,
  onSelectSourceFilter,
  sortPickerOptions,
  sortBy,
  onSelectSortBy,
  loading,
  errorMessage,
  onRetryCatalog,
  filteredPackages,
  marketEmptyDisplayState,
  hasActiveSearch,
  hasActiveMarketFilters,
  onResetMarketFilters,
  resolveEffectiveBusyAction,
  safeHubIconUrl,
  activeHubOps,
  onCancelDownload,
  hasActiveHostLifecycleOp,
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
  filteredWebApps,
  totalWebAppsCount,
  webAppsLoading,
  busyWebAppKey,
  hubUrl,
  onAddWebApp,
  onEditWebApp,
  onToggleWebAppPin,
  onDeleteWebApp,
}) => {
  return (
    <main id="main-content" tabIndex={-1} className="hg-main">
      <LiveStatusRegion
        message={marketStatusAnnouncement}
        testId="market-live-status"
      />
      {/* Official App Read-Only Status Monitor (§7.1) */}
      {marketVisible && (
        <>
          <OfficialAppsMonitor apps={catalog.officialApps} />

          <section
            className="hg-status-strip"
            aria-label="插件中心运行状态"
            aria-live="polite"
            data-testid="hub-status-strip"
          >
            <span className="hg-status-chip hg-tabular-nums">
              已安装 {installedCount} / {catalog.packages.length} 款插件
            </span>
            <span className="hg-status-chip">当前通道：{formatHostChannelLabel(hostChannel)}</span>
          </section>

          {catalog.sourceError && <p className="hg-source-error" role="status">{catalog.sourceError}</p>}

          {authSecurity?.corrupted ? (
            <div
              className="hg-modal-danger-box"
              role="alert"
              data-testid="hub-auth-security-alert"
              style={{
                marginTop: 0,
                display: 'flex',
                alignItems: 'flex-start',
                justifyContent: 'space-between',
                gap: 12,
                flexWrap: 'wrap',
              }}
            >
              <div style={{ display: 'flex', alignItems: 'flex-start', gap: 10, flex: '1 1 260px', minWidth: 0 }}>
                <span style={{ flexShrink: 0, marginTop: 2 }} aria-hidden="true">
                  <HyperGlassIcon name="alert-triangle" size={18} />
                </span>
                <div style={{ minWidth: 0, lineHeight: 1.55 }}>
                  <div style={{ fontWeight: 600 }}>局域网管理密码记录异常</div>
                  <div style={{ marginTop: 2 }}>{authSecurity.error}</div>
                  <div style={{ marginTop: 4, fontSize: 12.5, opacity: 0.92 }}>
                    {resolveAuthSecurityRecoveryHint(capabilities.entryMode)}
                  </div>
                </div>
              </div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexShrink: 0, flexWrap: 'wrap' }}>
                {capabilities.entryMode === 'lan-direct' ? (
                  <button
                    type="button"
                    className="hg-btn hg-btn-danger"
                    onClick={onResetPasswordView}
                    data-testid="hub-auth-security-reset-btn"
                  >
                    立即重置密码
                  </button>
                ) : null}
                <button
                  type="button"
                  className="hg-btn"
                  disabled={authSecurityChecking}
                  onClick={onRecheckAuthSecurity}
                  data-testid="hub-auth-security-recheck-btn"
                >
                  {authSecurityChecking ? '正在检测…' : '重新检测'}
                </button>
              </div>
            </div>
          ) : null}
        </>
      )}

      {view === 'login' || view === 'reset' || view === 'setup' ? (
        <LanPasswordPage
          key={view}
          view={view}
          busy={authBusy}
          error={authError}
          onSubmit={view === 'login' ? onLanLogin : onPasswordReset}
          onCancel={onCancelAuthView}
        />
      ) : (
        <>
          {/* Filter & Search Toolbar */}
          {marketVisible && (
            <div className="hg-toolbar-row">
              <SegmentedControl
                options={categoryOptions}
                value={activeCategory}
                onChange={onSelectCategory}
                ariaLabel="插件分类筛选"
              />

              <div className="hg-toolbar-search-line">
                <div className="hg-search-wrap">
                  <span className="hg-search-icon" aria-hidden="true">
                    <HyperGlassIcon name="search" size={16} />
                  </span>
                  <input
                    type="search"
                    className="hg-search-input"
                    aria-label="搜索插件或 Web 应用名称、ID、功能或端口"
                    placeholder="搜索插件或 Web 应用名称、ID、功能或端口…"
                    value={searchQuery}
                    onChange={(e) => onChangeSearch(e.target.value)}
                  />
                  {searchQuery && (
                    <button
                      type="button"
                      className="hg-search-clear"
                      aria-label="清除搜索关键词"
                      onClick={onClearSearch}
                    >
                      <HyperGlassIcon name="close" size={14} />
                    </button>
                  )}
                </div>

                <button
                  type="button"
                  className={`hg-btn hg-btn-glass hg-toolbar-filter-toggle${activeSecondaryFilterCount > 0 ? ' is-active' : ''}${mobileFiltersOpen ? ' is-open' : ''}`}
                  aria-expanded={mobileFiltersOpen}
                  aria-controls="marketFilterPanel"
                  data-testid="market-filters-toggle"
                  onClick={onToggleMobileFilters}
                >
                  <span>筛选</span>
                  {activeSecondaryFilterCount > 0 && (
                    <span className="hg-toolbar-filter-badge hg-tabular-nums">
                      {activeSecondaryFilterCount}
                    </span>
                  )}
                  <HyperGlassIcon
                    name="chevron-down"
                    size={14}
                    className="hg-toolbar-filter-chevron"
                  />
                </button>
              </div>

              <div
                id="marketFilterPanel"
                className={`hg-toolbar-filters${mobileFiltersOpen ? ' is-mobile-open' : ''}`}
              >
                <SegmentedControl
                  options={statusOptions}
                  value={statusFilter}
                  onChange={(nextId) => onSelectStatusFilter(nextId as CatalogStatusFilter)}
                  ariaLabel="插件状态筛选"
                  role="radiogroup"
                  dataTestId="market-status-filter"
                />

                <div className="hg-toolbar-pickers">
                  {sourcePickerOptions.length > 0 && (
                    <AdaptivePicker
                      sheetTitle="插件来源"
                      ariaLabel="按插件来源筛选"
                      variant="wheel"
                      options={sourcePickerOptions}
                      value={sourceFilter}
                      onChange={onSelectSourceFilter}
                      className="hg-toolbar-picker"
                      testId="market-source-picker"
                    />
                  )}

                  <AdaptivePicker
                    sheetTitle="排序方式"
                    ariaLabel="插件排序方式"
                    variant="wheel"
                    options={sortPickerOptions}
                    value={sortBy}
                    onChange={onSelectSortBy}
                    className="hg-toolbar-picker"
                    testId="market-sort-picker"
                  />
                </div>
              </div>
            </div>
          )}

          {/* Catalog Content Area */}
          {loading ? (
            <section className="hg-state-panel" aria-live="polite">
              <HyperGlassIcon name="spinner" size={24} className="hg-spin" />
              <p style={{ marginTop: 10 }}>正在加载签名插件目录…</p>
            </section>
          ) : errorMessage ? (
            <section className="hg-state-panel" role="alert">
              <p style={{ color: 'var(--status-danger-text)', fontWeight: 600 }}>
                {errorMessage}
              </p>
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                style={{ marginTop: 12 }}
                onClick={onRetryCatalog}
              >
                重试加载
              </button>
            </section>
          ) : filteredPackages.length === 0 ? (
            marketEmptyDisplayState === 'none' ? null : marketEmptyDisplayState === 'loading' ? (
              <section className="hg-state-panel" data-testid="market-search-loading">
                <HyperGlassIcon name="spinner" size={24} className="hg-spin" />
                <p style={{ marginTop: 10 }}>正在读取自定义 Web 应用列表并匹配搜索结果…</p>
              </section>
            ) : (
              <section className="hg-state-panel" data-testid="market-empty-state">
                <p>
                  {hasActiveSearch
                    ? '没有找到匹配的插件或自定义 Web 应用。'
                    : '没有找到匹配的插件条目。'}
                </p>
                {hasActiveMarketFilters && (
                  <button
                    type="button"
                    className="hg-btn hg-btn-glass"
                    style={{ marginTop: 12 }}
                    data-testid="market-empty-reset-btn"
                    onClick={onResetMarketFilters}
                  >
                    {hasActiveSearch ? '重置搜索与筛选' : '重置筛选条件'}
                  </button>
                )}
              </section>
            )
          ) : (
            <section aria-label="插件列表">
              <div id="pluginGrid" className="hg-plugin-grid">
                {filteredPackages.map((pkg) => {
                  const effectiveBusy = resolveEffectiveBusyAction(pkg.id);
                  return (
                    <PluginCard
                      key={pkg.id}
                      pkg={pkg}
                      iconUrl={safeHubIconUrl(pkg.icon)}
                      busyAction={effectiveBusy}
                      installOperation={activeHubOps.find((op) => op.target === pkg.id && op.kind === 'plugin_install')}
                      onCancelDownload={onCancelDownload}
                      hostLifecycleBusy={hasActiveHostLifecycleOp && effectiveBusy === null}
                      onInstallOrUpdate={onInstallOrUpdate}
                      onRequestUninstall={onRequestUninstall}
                      onRequestCleanData={onRequestCleanData}
                      onControlService={onControlService}
                      onToggleProjection={onToggleProjection}
                      onCheckUpdate={onCheckUpdate}
                      onSetUpdateIgnore={onSetUpdateIgnore}
                      onOpenDiagnostics={(target, triggerId) => onOpenDiagnostics(triggerId, target)}
                      onOpenInfo={onOpenInfo}
                      onOpenPlugin={onOpenPlugin}
                      onShowSignature={onShowSignature}
                    />
                  );
                })}
              </div>
            </section>
          )}
          {marketVisible && !loading && (
            <WebAppSection
              apps={filteredWebApps}
              totalCount={totalWebAppsCount}
              searchQuery={searchQuery}
              loading={webAppsLoading}
              busyKey={busyWebAppKey}
              hostChannel={hostChannel}
              hubUrl={hubUrl}
              onAddCard={onAddWebApp}
              onEditCard={onEditWebApp}
              onTogglePin={onToggleWebAppPin}
              onDeleteCard={onDeleteWebApp}
            />
          )}
        </>
      )}
    </main>
  );
};

export { DEFAULT_STATUS_DEBOUNCE_MS };
