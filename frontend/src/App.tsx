import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { CustomInstallDialog } from './components/CustomInstallDialog';
import { HubAboutDialog } from './components/HubAboutDialog';
import { HyperGlassModal } from './components/HyperGlassModal';
import type { LanPasswordView } from './components/LanPasswordPage';
import { useDebouncedStatusAnnouncement } from './components/LiveStatusRegion';
import {
  NotificationCenterProvider,
  NotificationToastHost,
  useNotificationCenter,
} from './components/NotificationCenterProvider';
import { SkipLink } from './components/SkipLink';
import { ThemeProvider } from './components/ThemeProvider';
import { UpdateCenterDialog } from './components/UpdateCenterDialog';
import { useDesktopScrollViewport } from './components/useDesktopScrollViewport';
import { WebAppCardDialog } from './components/WebAppCardDialog';
import { HubModalViews } from './hub/HubModalViews';
import { HubStoreMain } from './hub/HubStoreMain';
import { HubTopbar } from './hub/HubTopbar';
import {
  getStorageKey,
  readInitialToken,
  type HubModalPayload,
  type HubStoreScreenProps,
} from './hub/types';
import { useHubAuth } from './hub/useHubAuth';
import { useHubCatalogAndOps } from './hub/useHubCatalogAndOps';
import { useHubDiagnostics } from './hub/useHubDiagnostics';
import { useHubPluginActions } from './hub/useHubPluginActions';
import { useHubUpdates } from './hub/useHubUpdates';
import { useHubWebApps } from './hub/useHubWebApps';
import {
  DEFAULT_STATUS_DEBOUNCE_MS,
  formatMarketLiveStatusMessage,
} from './lib/liveStatusAnnouncement';
import {
  createModalStackState,
  popTopModal,
  type ModalStackState,
} from './lib/modalStack';
import {
  buildHubResourceUrl,
  detectFrontendHostChannel,
  detectRuntimeCapabilities,
  resolveHubBasePrefix,
} from './lib/navigation';
import type { OperationSnapshot } from './lib/operationState';
import type { CatalogPackage } from './lib/pluginCardState';
import { isBatchActive, type UnifiedUpdateEntry } from './lib/updateCenterState';
import { useMenuKeyboard } from './lib/useMenuKeyboard';
import { resolveMarketEmptyDisplayState } from './lib/webApps';
import { readMicroAppPublicPath } from './lib/workbenchClient';

declare global {
  interface Window {
    openManagedPlugin?: (pkg: CatalogPackage) => Promise<void>;
  }
}

const HubStoreScreen: React.FC<HubStoreScreenProps> = ({
  hubPrefix,
  view,
  setView,
  authError,
  setAuthError,
  sessionToken,
  sessionTokenRef,
  csrfTokenRef,
  buildAuthedHeaders,
  acceptSession,
  clearAuthSession,
  registerAuthCleanup,
}) => {
  const notificationCenter = useNotificationCenter();
  const showToast = notificationCenter.toast;
  const refreshNotifications = notificationCenter.refresh;
  const publishNotification = notificationCenter.publish;
  const marketVisible = view === 'market';

  const [modalState, setModalState] = useState<ModalStackState<HubModalPayload>>(
    () => createModalStackState<HubModalPayload>(),
  );
  const [hubMenuOpen, setHubMenuOpen] = useState<boolean>(false);
  const [aboutOpen, setAboutOpen] = useState(false);
  const [customInstallOpen, setCustomInstallOpen] = useState(false);
  const hubMenuWrapRef = useRef<HTMLDivElement | null>(null);
  const hubMenuKeys = useMenuKeyboard(hubMenuOpen, setHubMenuOpen, hubMenuWrapRef);

  const hubUrl = useCallback(
    (relPath: string) => buildHubResourceUrl(hubPrefix, relPath),
    [hubPrefix],
  );
  const safeHubIconUrl = useCallback(
    (iconRelPath: string) => {
      if (!iconRelPath) {
        return '';
      }
      try {
        return hubUrl(`catalog/${iconRelPath}`);
      } catch {
        return '';
      }
    },
    [hubUrl],
  );

  const capabilities = useMemo(() => detectRuntimeCapabilities(), []);
  const hostChannel = useMemo(() => detectFrontendHostChannel(), []);
  const shellRef = useRef<HTMLDivElement | null>(null);
  useDesktopScrollViewport(hostChannel, shellRef);

  const onOperationsFinishedRef = useRef<(finishedOps: OperationSnapshot[]) => void>(() => {});

  const catalogOps = useHubCatalogAndOps({
    marketVisible,
    setView,
    setAuthError,
    setHubMenuOpen,
    setModalState,
    sessionTokenRef,
    hubUrl,
    buildAuthedHeaders,
    clearAuthSession,
    refreshNotifications,
    showToast,
    onOperationsFinishedRef,
  });

  const auth = useHubAuth({
    view,
    setAuthError,
    setErrorMessage: catalogOps.setErrorMessage,
    sessionTokenRef,
    csrfTokenRef,
    hubUrl,
    buildAuthedHeaders,
    acceptSession,
    clearAuthSession,
    refreshNotifications,
    fetchCatalog: catalogOps.fetchCatalog,
    showToast,
  });

  const webAppsState = useHubWebApps({
    searchQuery: catalogOps.searchQuery,
    sessionTokenRef,
    hubUrl,
    buildAuthedHeaders,
    clearAuthSession,
    showToast,
  });

  const diagnostics = useHubDiagnostics({
    hubPrefix,
    hubUrl,
    buildAuthedHeaders,
    clearAuthSession,
    setModalState,
    publishNotification,
    showToast,
  });

  const updates = useHubUpdates({
    marketVisible,
    hubUrl,
    buildAuthedHeaders,
    clearAuthSession,
    fetchCatalog: catalogOps.fetchCatalog,
    refreshNotifications,
    showToast,
  });

  const pluginActions = useHubPluginActions({
    hubUrl,
    buildAuthedHeaders,
    clearAuthSession,
    setBusyByPluginId: catalogOps.setBusyByPluginId,
    clearPluginBusy: catalogOps.clearPluginBusy,
    pendingHubOpMetaRef: catalogOps.pendingHubOpMetaRef,
    recordIncomingHubOperation: catalogOps.recordIncomingHubOperation,
    fetchCatalog: catalogOps.fetchCatalog,
    fetchUpdates: updates.fetchUpdates,
    refreshNotifications,
    setModalState,
    showToast,
  });

  const { abortCatalog, resetCatalogLoadingState, fetchCatalog } = catalogOps;
  const { abortWebApps, resetWebAppsState, fetchWebApps } = webAppsState;
  const { abortDiagnostics } = diagnostics;
  const { resetAuthSecurity, fetchAuthSecurity } = auth;
  const { resetUpdatesState, fetchUpdates } = updates;
  const {
    pluginInfoOpenIdRef,
    pluginInfoRequest,
    refreshPluginInfoRef,
    setUninstallCleanMode,
    setStorageExpanded,
  } = pluginActions;

  useEffect(() => {
    onOperationsFinishedRef.current = (finishedOps) => {
      void fetchUpdates();
      const openInfoId = pluginInfoOpenIdRef.current;
      if (openInfoId && finishedOps.some((op) => op.target === openInfoId)) {
        void refreshPluginInfoRef.current(openInfoId, false);
      }
    };
  }, [fetchUpdates, pluginInfoOpenIdRef, refreshPluginInfoRef]);

  useEffect(() => {
    registerAuthCleanup(() => {
      resetCatalogLoadingState();
      resetWebAppsState();
      resetAuthSecurity();
      pluginInfoRequest.current?.abort();
      setAboutOpen(false);
      resetUpdatesState();
      setCustomInstallOpen(false);
      setModalState(createModalStackState<HubModalPayload>());
      setUninstallCleanMode('none');
    });
  }, [
    pluginInfoRequest,
    registerAuthCleanup,
    resetAuthSecurity,
    resetCatalogLoadingState,
    resetUpdatesState,
    resetWebAppsState,
    setUninstallCleanMode,
  ]);

  useEffect(() => {
    void fetchCatalog();
    return () => {
      abortCatalog();
      abortWebApps();
      abortDiagnostics();
    };
  }, [abortCatalog, abortDiagnostics, abortWebApps, fetchCatalog]);

  useEffect(() => {
    if (!marketVisible) {
      return;
    }
    void fetchWebApps();
    void fetchUpdates();
    void fetchAuthSecurity();
  }, [fetchAuthSecurity, fetchUpdates, fetchWebApps, marketVisible]);

  const handlePopTopModal = useCallback(() => {
    pluginInfoRequest.current?.abort();
    abortDiagnostics();
    setUninstallCleanMode('none');
    setStorageExpanded(false);
    setModalState((prev) => popTopModal(prev));
  }, [abortDiagnostics, pluginInfoRequest, setStorageExpanded, setUninstallCleanMode]);

  const marketEmptyDisplayState = resolveMarketEmptyDisplayState({
    catalogLoading: catalogOps.loading,
    webAppsLoading: webAppsState.webAppsLoading,
    filteredPluginCount: catalogOps.filteredPackages.length,
    filteredWebAppCount: webAppsState.filteredWebApps.length,
    hasActiveSearch: catalogOps.hasActiveSearch,
  });

  const marketStatusMessage = useMemo(
    () =>
      catalogOps.marketStatusArmed
        ? formatMarketLiveStatusMessage({
            marketVisible,
            loading: catalogOps.loading,
            errorMessage: catalogOps.errorMessage,
            hasActiveSearch: catalogOps.hasActiveSearch,
            filteredPluginCount: catalogOps.filteredPackages.length,
            filteredWebAppCount: webAppsState.filteredWebApps.length,
            totalWebAppCount: webAppsState.webApps.length,
            webAppsLoading: webAppsState.webAppsLoading,
            activeCategoryLabel: catalogOps.activeCategoryLabel,
          })
        : '',
    [
      catalogOps.marketStatusArmed,
      marketVisible,
      catalogOps.loading,
      catalogOps.errorMessage,
      catalogOps.hasActiveSearch,
      catalogOps.filteredPackages.length,
      webAppsState.filteredWebApps.length,
      webAppsState.webApps.length,
      webAppsState.webAppsLoading,
      catalogOps.activeCategoryLabel,
    ],
  );

  const marketStatusAnnouncement = useDebouncedStatusAnnouncement(marketStatusMessage, {
    delayMs: catalogOps.marketStatusDelayMs,
    announceKey: catalogOps.marketRefreshAnnounceKey,
  });

  const hasActiveHostLifecycleOp = useMemo(
    () =>
      catalogOps.activeHubOps.some(
        (op) =>
          op.kind !== 'plugin_clear_cache' &&
          op.kind !== 'plugin_start' &&
          op.kind !== 'plugin_stop' &&
          op.kind !== 'plugin_restart',
      ) ||
      isBatchActive(updates.updateSnapshot?.batch) ||
      updates.reconnectingHub,
    [catalogOps.activeHubOps, updates.reconnectingHub, updates.updateSnapshot?.batch],
  );

  const topModalEntry = modalState.stack[modalState.stack.length - 1];
  const topModalPayload = topModalEntry?.payload;
  useEffect(() => {
    pluginActions.pluginInfoOpenIdRef.current =
      topModalPayload?.kind === 'info' ? topModalPayload.pkg.id : null;
  }, [pluginActions.pluginInfoOpenIdRef, topModalPayload]);

  const isModalBusy = Boolean(
    (topModalPayload && 'pkg' in topModalPayload && catalogOps.busyByPluginId[topModalPayload.pkg.id]) ||
      (topModalPayload?.kind === 'diagnostics' &&
        (diagnostics.diagnosticsLoading || diagnostics.diagnosticsDownloading)),
  );

  const shellContent = (
    <>
      <SkipLink />
      <HubTopbar
        hubUrl={hubUrl}
        marketVisible={marketVisible}
        view={view}
        loading={catalogOps.loading}
        refreshing={catalogOps.refreshing}
        onRefresh={() => {
          catalogOps.pendingManualRefreshAnnounceRef.current = true;
          void fetchCatalog('refresh');
          void fetchWebApps();
          void fetchUpdates();
          void fetchAuthSecurity();
        }}
        updateSnapshot={updates.updateSnapshot}
        reconnectingHub={updates.reconnectingHub}
        updateCenterOpen={updates.updateCenterOpen}
        onOpenUpdateCenter={updates.openUpdateCenter}
        onOpenUpdateCenterFromNotification={updates.openUpdateCenterFromNotification}
        hubMenuOpen={hubMenuOpen}
        hubMenuWrapRef={hubMenuWrapRef}
        hubMenuKeys={hubMenuKeys}
        onOpenAddWebApp={webAppsState.handleOpenAddWebApp}
        onOpenCustomInstall={() => setCustomInstallOpen(true)}
        onOpenDiagnostics={diagnostics.handleOpenDiagnostics}
        onOpenAbout={() => setAboutOpen(true)}
        capabilities={capabilities}
        sessionToken={sessionToken}
        onOpenResetPassword={() => {
          setAuthError(null);
          setView('reset');
        }}
        onLanLogout={() => void auth.handleLanLogout()}
      />

      <HubStoreMain
        marketVisible={marketVisible}
        view={view}
        marketStatusAnnouncement={marketStatusAnnouncement}
        catalog={catalogOps.catalog}
        installedCount={catalogOps.installedCount}
        hostChannel={hostChannel}
        capabilities={capabilities}
        authSecurity={auth.authSecurity}
        authSecurityChecking={auth.authSecurityChecking}
        onResetPasswordView={() => {
          setAuthError(null);
          setView('reset');
        }}
        onRecheckAuthSecurity={() => void fetchAuthSecurity({ manual: true })}
        authBusy={auth.authBusy}
        authError={authError}
        onLanLogin={auth.handleLanLogin}
        onPasswordReset={auth.handlePasswordReset}
        onCancelAuthView={() => {
          setAuthError(null);
          setView('market');
        }}
        categoryOptions={catalogOps.categoryOptions}
        activeCategory={catalogOps.activeCategory}
        onSelectCategory={(nextCategory) => {
          catalogOps.setMarketStatusDelayMs(0);
          catalogOps.setMarketStatusArmed(true);
          catalogOps.setActiveCategory(nextCategory);
        }}
        searchQuery={catalogOps.searchQuery}
        onChangeSearch={(nextQuery) => {
          catalogOps.setMarketStatusDelayMs(DEFAULT_STATUS_DEBOUNCE_MS);
          catalogOps.setMarketStatusArmed(true);
          catalogOps.setSearchQuery(nextQuery);
        }}
        onClearSearch={() => {
          catalogOps.setMarketStatusDelayMs(0);
          catalogOps.setMarketStatusArmed(true);
          catalogOps.setSearchQuery('');
        }}
        activeSecondaryFilterCount={catalogOps.activeSecondaryFilterCount}
        mobileFiltersOpen={catalogOps.mobileFiltersOpen}
        onToggleMobileFilters={() => catalogOps.setMobileFiltersOpen((prev) => !prev)}
        statusOptions={catalogOps.statusOptions}
        statusFilter={catalogOps.statusFilter}
        onSelectStatusFilter={(nextStatus) => {
          catalogOps.setMarketStatusDelayMs(0);
          catalogOps.setMarketStatusArmed(true);
          catalogOps.setStatusFilter(nextStatus);
        }}
        sourcePickerOptions={catalogOps.sourcePickerOptions}
        sourceFilter={catalogOps.sourceFilter}
        onSelectSourceFilter={(nextSource) => {
          catalogOps.setMarketStatusDelayMs(0);
          catalogOps.setMarketStatusArmed(true);
          catalogOps.setSourceFilter(nextSource);
        }}
        sortPickerOptions={catalogOps.sortPickerOptions}
        sortBy={catalogOps.sortBy}
        onSelectSortBy={(nextSort) => {
          catalogOps.setMarketStatusDelayMs(0);
          catalogOps.setMarketStatusArmed(true);
          catalogOps.setSortBy(nextSort);
        }}
        loading={catalogOps.loading}
        errorMessage={catalogOps.errorMessage}
        onRetryCatalog={() => void fetchCatalog()}
        filteredPackages={catalogOps.filteredPackages}
        marketEmptyDisplayState={marketEmptyDisplayState}
        hasActiveSearch={catalogOps.hasActiveSearch}
        hasActiveMarketFilters={catalogOps.hasActiveMarketFilters}
        onResetMarketFilters={catalogOps.resetMarketFilters}
        resolveEffectiveBusyAction={catalogOps.resolveEffectiveBusyAction}
        safeHubIconUrl={safeHubIconUrl}
        activeHubOps={catalogOps.activeHubOps}
        onCancelDownload={pluginActions.cancelDownload}
        hasActiveHostLifecycleOp={hasActiveHostLifecycleOp}
        onInstallOrUpdate={(target) => void pluginActions.runPluginMutation('install', target)}
        onRequestUninstall={pluginActions.handleRequestUninstall}
        onRequestCleanData={pluginActions.handleRequestCleanData}
        onControlService={(target, action) => void pluginActions.handleControlPluginService(target, action)}
        onToggleProjection={(target, nextEnabled) => void pluginActions.handleToggleProjection(target, nextEnabled)}
        onCheckUpdate={(target, triggerId) =>
          updates.requestSingleUpdateCheck(
            `plugin:${target.id}`,
            target.name,
            target.ignoreRule?.mode ?? null,
            triggerId,
          )
        }
        onSetUpdateIgnore={(target, mode) =>
          void updates.handleSetUpdateIgnore(
            `plugin:${target.id}`,
            mode,
            mode === 'version' ? target.version : undefined,
          )
        }
        onOpenDiagnostics={diagnostics.handleOpenDiagnostics}
        onOpenInfo={(target, triggerId) => void pluginActions.handleOpenPluginInfo(target, triggerId)}
        onOpenPlugin={(target) => void pluginActions.handleOpenPlugin(target)}
        onShowSignature={showToast}
        filteredWebApps={webAppsState.filteredWebApps}
        totalWebAppsCount={webAppsState.webApps.length}
        webAppsLoading={webAppsState.webAppsLoading}
        busyWebAppKey={webAppsState.busyWebAppKey}
        hubUrl={hubUrl}
        onAddWebApp={webAppsState.handleOpenAddWebApp}
        onEditWebApp={webAppsState.handleOpenEditWebApp}
        onToggleWebAppPin={webAppsState.handleToggleWebAppPin}
        onDeleteWebApp={webAppsState.handleDeleteWebApp}
      />
    </>
  );

  return (
    <div
      ref={shellRef}
      className="hg-app-shell"
      data-host-channel={hostChannel}
    >
      {hostChannel === 'desktop_micro_app' ? (
        <div className="hg-desktop-scrollport" data-hg-scroll-container="true">
          {shellContent}
        </div>
      ) : (
        shellContent
      )}

      {marketVisible && webAppsState.webAppDialogOpen && (
        <WebAppCardDialog
          isOpen={webAppsState.webAppDialogOpen}
          editingCard={webAppsState.editingWebApp}
          reservedPorts={webAppsState.webAppReservedPorts}
          triggerElementId={webAppsState.webAppTriggerId}
          hubUrl={hubUrl}
          buildHeaders={buildAuthedHeaders}
          onAuthExpired={clearAuthSession}
          onSaved={(nextApps, saved, wasEdit) => {
            webAppsState.setWebApps(nextApps.length > 0 ? nextApps : [saved]);
            webAppsState.setWebAppDialogOpen(false);
            webAppsState.setEditingWebApp(null);
            showToast(
              wasEdit
                ? `已更新「${saved.name}」卡片配置`
                : `已创建「${saved.name}」卡片${saved.pinned ? '并同步原生桌面入口' : ''}`,
            );
            void fetchWebApps();
          }}
          onClose={() => {
            webAppsState.setWebAppDialogOpen(false);
            webAppsState.setEditingWebApp(null);
          }}
        />
      )}

      {marketVisible && customInstallOpen && (
        <CustomInstallDialog
          hubUrl={hubUrl}
          buildHeaders={buildAuthedHeaders}
          operations={catalogOps.hubOperations}
          observe={catalogOps.recordIncomingHubOperation}
          refresh={() => {
            void fetchCatalog('refresh');
            void refreshNotifications();
            void fetchUpdates();
          }}
          onAuthExpired={clearAuthSession}
          hostBusy={hasActiveHostLifecycleOp}
          onClose={() => {
            setCustomInstallOpen(false);
            hubMenuWrapRef.current?.querySelector('button')?.focus();
          }}
        />
      )}

      {marketVisible && updates.updateCenterOpen && (
        <UpdateCenterDialog
          snapshot={updates.updateSnapshot}
          checkingAll={updates.checkingUpdatesAll}
          checkingTargetKey={updates.checkingTargetKey}
          ignoringTargetKey={updates.ignoringTargetKey}
          batchBusy={updates.batchUpdateBusy}
          reconnectingHub={updates.reconnectingHub}
          focusedBatchId={updates.updateCenterFocusBatchId}
          focusedBatchState={updates.updateCenterFocusState}
          onRetryVerifyFocusedBatch={updates.retryVerifyFocusedBatch}
          onClearFocusedBatch={updates.clearFocusedBatch}
          coveredByNestedModal={Boolean(updates.confirmCheckIgnored)}
          iconUrl={safeHubIconUrl}
          onCheckAll={updates.handleCheckAllUpdates}
          onCheckSingle={async (entry: UnifiedUpdateEntry, triggerElementId: string) => {
            updates.requestSingleUpdateCheck(
              entry.item.targetKey,
              entry.item.name,
              entry.item.ignoreRule?.mode ?? null,
              triggerElementId,
            );
          }}
          onSetIgnore={updates.handleSetUpdateIgnore}
          onStartBatch={updates.handleStartBatchUpdate}
          onCancelBatch={updates.handleCancelBatchUpdate}
          onUpdateAutoConfig={updates.handleUpdateAutoConfig}
          autoSaving={updates.autoUpdateSaving}
          autoError={updates.autoUpdateError}
          onClose={updates.closeUpdateCenter}
        />
      )}

      {marketVisible && updates.confirmCheckIgnored && (
        <HyperGlassModal
          isOpen
          modalId="confirm-check-ignored"
          nested={updates.updateCenterOpen}
          triggerElementId={updates.confirmCheckIgnored.triggerElementId}
          ariaLabel="确认取消永久忽略并检查更新"
          closeAriaLabel="关闭确认"
          title="确认取消永久忽略并检查更新？"
          onClose={() => updates.setConfirmCheckIgnored(null)}
          footer={
            <>
              <button
                type="button"
                data-autofocus="true"
                className="hg-btn hg-btn-glass"
                onClick={() => updates.setConfirmCheckIgnored(null)}
              >
                取消
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                data-testid="hg-confirm-check-ignored-btn"
                onClick={() => {
                  const targetKey = updates.confirmCheckIgnored!.targetKey;
                  updates.setConfirmCheckIgnored(null);
                  void updates.executeSingleUpdateCheck(targetKey, true);
                }}
              >
                确认继续
              </button>
            </>
          }
        >
          <p style={{ margin: 0, color: 'var(--text-primary)', lineHeight: 1.55 }}>
            {updates.confirmCheckIgnored.isHub
              ? '当前 Hub 已配置为永久忽略更新，检查更新将取消这一配置，继续吗？'
              : '当前插件已配置为永久忽略更新，检查更新将取消这一配置，继续吗？'}
          </p>
        </HyperGlassModal>
      )}

      {marketVisible && aboutOpen && (
        <HubAboutDialog
          apiUrl={hubUrl('api/hub-update')}
          currentVersion={updates.updateSnapshot?.hub.currentVersion}
          buildHeaders={buildAuthedHeaders}
          onAuthExpired={clearAuthSession}
          onClose={() => setAboutOpen(false)}
        />
      )}

      <HubModalViews
        modalState={modalState}
        setModalState={setModalState}
        onPopTop={handlePopTopModal}
        isModalBusy={isModalBusy}
        packages={catalogOps.catalog.packages}
        diagnosticsQuery={diagnostics.diagnosticsQuery}
        diagnosticsLoading={diagnostics.diagnosticsLoading}
        diagnosticsDownloading={diagnostics.diagnosticsDownloading}
        diagnosticsError={diagnostics.diagnosticsError}
        diagnosticsDownloadNotice={diagnostics.diagnosticsDownloadNotice}
        diagnosticsSnapshot={diagnostics.diagnosticsSnapshot}
        onChangeDiagnosticsQuery={diagnostics.changeDiagnosticsQuery}
        requestLogSettings={diagnostics.requestLogSettings}
        onCopyDiagnostics={diagnostics.handleCopyDiagnostics}
        onDownloadDiagnostics={diagnostics.handleDownloadDiagnostics}
        pluginInfoLoading={pluginActions.pluginInfoLoading}
        pluginInfoError={pluginActions.pluginInfoError}
        pluginInfoDetail={pluginActions.pluginInfoDetail}
        pluginServiceError={pluginActions.pluginServiceError}
        storageExpanded={pluginActions.storageExpanded}
        setStorageExpanded={pluginActions.setStorageExpanded}
        busyByPluginId={catalogOps.busyByPluginId}
        resolveEffectiveBusyAction={catalogOps.resolveEffectiveBusyAction}
        resolveIsExternalPlugin={pluginActions.resolveIsExternalPlugin}
        onControlPluginService={pluginActions.handleControlPluginService}
        onClearPluginCache={pluginActions.handleClearPluginCache}
        residualCleanMode={pluginActions.residualCleanMode}
        setResidualCleanMode={pluginActions.setResidualCleanMode}
        uninstallCleanMode={pluginActions.uninstallCleanMode}
        setUninstallCleanMode={pluginActions.setUninstallCleanMode}
        onCleanPluginData={pluginActions.runCleanPluginData}
        onUninstallPlugin={(pkg, mode) => pluginActions.runPluginMutation('uninstall', pkg, mode)}
      />

      <NotificationToastHost id="toastBanner" />
    </div>
  );
};

const HubStoreRoot: React.FC = () => {
  const hubPrefix = useMemo(() => {
    const pathname = typeof window !== 'undefined' ? window.location.pathname : '/';
    const rawMeta =
      typeof document !== 'undefined'
        ? document.querySelector<HTMLMetaElement>('meta[name="plugin-base-path"]')?.content
        : '';
    return resolveHubBasePrefix(pathname, rawMeta);
  }, []);
  const assetBase = useMemo(() => readMicroAppPublicPath() || undefined, []);

  const [csrfToken, setCsrfToken] = useState<string>(() =>
    readInitialToken('csrf-token', 'csrf', hubPrefix),
  );
  const [sessionToken, setSessionToken] = useState<string>(() =>
    readInitialToken('session-token', 'session', hubPrefix),
  );
  const sessionTokenRef = useRef<string>(sessionToken);
  sessionTokenRef.current = sessionToken;
  const csrfTokenRef = useRef<string>(csrfToken);
  csrfTokenRef.current = csrfToken;

  const [view, setView] = useState<'checking' | 'market' | LanPasswordView>('checking');
  const [authError, setAuthError] = useState<string | null>(null);
  const authCleanupRef = useRef<(() => void) | null>(null);

  useEffect(() => {
    if (typeof document === 'undefined' || typeof window === 'undefined') {
      return;
    }
    if (sessionToken) {
      document.querySelector('meta[name="session-token"]')?.setAttribute('content', sessionToken);
      try {
        window.sessionStorage.setItem(getStorageKey('session', hubPrefix), sessionToken);
      } catch {
        // Ignore storage quota / privacy mode errors
      }
    } else {
      document.querySelector('meta[name="session-token"]')?.setAttribute('content', '');
      try {
        window.sessionStorage.removeItem(getStorageKey('session', hubPrefix));
      } catch {
        // Ignore storage errors
      }
    }
    if (csrfToken) {
      document.querySelector('meta[name="csrf-token"]')?.setAttribute('content', csrfToken);
      try {
        window.sessionStorage.setItem(getStorageKey('csrf', hubPrefix), csrfToken);
      } catch {
        // Ignore storage quota / privacy mode errors
      }
    } else {
      document.querySelector('meta[name="csrf-token"]')?.setAttribute('content', '');
      try {
        window.sessionStorage.removeItem(getStorageKey('csrf', hubPrefix));
      } catch {
        // Ignore storage errors
      }
    }
  }, [csrfToken, hubPrefix, sessionToken]);

  const buildAuthedHeaders = useCallback(
    (includeJson = false, includeCsrf = false): Record<string, string> => {
      const headers: Record<string, string> = {};
      if (includeJson) {
        headers['Content-Type'] = 'application/json';
      }
      const activeSession = sessionTokenRef.current || sessionToken;
      const activeCsrf = csrfTokenRef.current || csrfToken;
      if (activeSession) {
        headers['X-Hub-Session'] = activeSession;
      }
      if (includeCsrf && activeCsrf) {
        headers['X-CSRF-Token'] = activeCsrf;
      }
      return headers;
    },
    [csrfToken, sessionToken],
  );

  const acceptSession = useCallback(
    (newSession: string, newCsrf: string) => {
      if (typeof document !== 'undefined') {
        document.querySelector('meta[name="session-token"]')?.setAttribute('content', newSession);
        document.querySelector('meta[name="csrf-token"]')?.setAttribute('content', newCsrf);
      }
      if (typeof window !== 'undefined') {
        try {
          window.sessionStorage.setItem(getStorageKey('session', hubPrefix), newSession);
          window.sessionStorage.setItem(getStorageKey('csrf', hubPrefix), newCsrf);
        } catch {
          // The current page can still use the in-memory session when storage is unavailable.
        }
      }
      sessionTokenRef.current = newSession;
      csrfTokenRef.current = newCsrf;
      setSessionToken(newSession);
      setCsrfToken(newCsrf);
      setView('market');
    },
    [hubPrefix],
  );

  const clearAuthSession = useCallback(
    (message?: string) => {
      if (typeof document !== 'undefined') {
        document.querySelector('meta[name="session-token"]')?.setAttribute('content', '');
        document.querySelector('meta[name="csrf-token"]')?.setAttribute('content', '');
      }
      if (typeof window !== 'undefined') {
        try {
          window.sessionStorage.removeItem(getStorageKey('session', hubPrefix));
          window.sessionStorage.removeItem(getStorageKey('csrf', hubPrefix));
        } catch {
          // Ignore storage errors
        }
      }
      sessionTokenRef.current = '';
      csrfTokenRef.current = '';
      authCleanupRef.current?.();
      setSessionToken('');
      setCsrfToken('');
      setView('login');
      setAuthError(message ?? null);
    },
    [hubPrefix],
  );

  const registerAuthCleanup = useCallback((fn: () => void) => {
    authCleanupRef.current = fn;
  }, []);

  return (
    <NotificationCenterProvider
      ownerPluginId="hub"
      ownerLabel="插件中心"
      hubBasePrefix={hubPrefix}
      assetBase={assetBase}
      getHeaders={buildAuthedHeaders}
      onAuthExpired={clearAuthSession}
      toastElementId="toastBanner"
      registerGlobalToast
      renderToast={false}
      pollSuspended={view !== 'market'}
    >
      <HubStoreScreen
        hubPrefix={hubPrefix}
        view={view}
        setView={setView}
        authError={authError}
        setAuthError={setAuthError}
        sessionToken={sessionToken}
        sessionTokenRef={sessionTokenRef}
        csrfTokenRef={csrfTokenRef}
        buildAuthedHeaders={buildAuthedHeaders}
        acceptSession={acceptSession}
        clearAuthSession={clearAuthSession}
        registerAuthCleanup={registerAuthCleanup}
      />
    </NotificationCenterProvider>
  );
};

export function App(): React.ReactElement {
  return (
    <ThemeProvider>
      <HubStoreRoot />
    </ThemeProvider>
  );
}

export default App;
