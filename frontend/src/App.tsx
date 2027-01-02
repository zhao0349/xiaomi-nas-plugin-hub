import { copyTextToClipboard } from './lib/clipboard';
import { useMenuKeyboard } from './lib/useMenuKeyboard';
import React, { lazy, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { CountBadge } from './components/CountBadge';
import { SrOnly } from './components/SrOnly';
import {
  buildHubResourceUrl,
  buildLanLoginPayload,
  detectFrontendHostChannel,
  detectRuntimeCapabilities,
  formatHostChannelLabel,
  resolveHubBasePrefix,
  resolveLanLogoutOutcome,
} from './lib/navigation';
import {
  closeModalById,
  createModalStackState,
  popTopModal,
  pushModal,
  type ModalStackState,
} from './lib/modalStack';
import {
  assertNever,
  buildPluginMutationPayload,
  describeServiceStatus,
  executePluginInfoRefresh,
  executePluginServiceControl,
  filterCatalogPackages,
  formatCleanDataSuccessToast,
  formatHubOperationSuccessToast,
  formatProjectionSuccessToast,
  formatInstalledTime,
  formatStorageBytes,
  formatUninstallSuccessToast,
  getResidualCleanOptions,
  getUninstallCleanOptions,
  matchesCatalogStatusFilter,
  normalizeServiceStatus,
  type CatalogPackage,
  type CatalogPayload,
  type CatalogSortBy,
  type CatalogStatusFilter,
  type PluginCleanMode,
  type PluginInfoDetail,
  type PluginServiceAction,
} from './lib/pluginCardState';
import {
  normalizeHubAuthSecurityStatus,
  resolveAuthSecurityRecoveryHint,
  type HubAuthSecurityStatus,
} from './lib/authSecurityState';
import { PluginRequirements } from './components/PluginRequirements';
import { HyperGlassIcon } from './components/HyperGlassIcon';
import { HyperGlassRadio } from './components/HyperGlassRadio';
import { HyperGlassModal } from './components/HyperGlassModal';
import { ViewLoadBoundary } from './components/ViewLoadBoundary';
import { SkipLink } from './components/SkipLink';
import { extractAutoUpdateStatusPayload, type AutoUpdateConfig } from './lib/autoUpdateState';
import {
  formatBatchTerminalToast,
  formatSingleCheckToast,
  isBatchActive,
  isHubDisconnectError,
  type FocusedBatchVerificationState,
  type SingleCheckOutcome,
  type UnifiedUpdateEntry,
  type UpdateCenterSnapshot,
  type UpdateIgnoreMode,
} from './lib/updateCenterState';
import { WebAppSection } from './components/WebAppSection';
import {
  filterWebAppCards,
  resolveMarketEmptyDisplayState,
  type WebAppCardItem,
} from './lib/webApps';
import { ThemeProvider, ThemeSwitch } from './components/ThemeProvider';
import type { LanPasswordView } from './components/LanPasswordPage';
import { SegmentedControl, type SegmentedOption } from './components/SegmentedControl';
import { AdaptivePicker } from './components/AdaptivePicker';
import type { AdaptivePickerOption } from './lib/pluginWorkbenches';
import { ModalStackHost } from './components/ModalStack';
import { OfficialAppsMonitor } from './components/OfficialAppsMonitor';
import { LiveStatusRegion, useDebouncedStatusAnnouncement } from './components/LiveStatusRegion';
import {
  DEFAULT_STATUS_DEBOUNCE_MS,
  formatMarketLiveStatusMessage,
} from './lib/liveStatusAnnouncement';
import { NotificationBell } from './components/NotificationBell';
import {
  NotificationCenterProvider,
  NotificationToastHost,
  useNotificationCenter,
} from './components/NotificationCenterProvider';
import { PluginCard, type PluginCardBusyAction } from './components/PluginCard';
import { useDesktopScrollViewport } from './components/useDesktopScrollViewport';
import {
  OPERATION_POLL_INTERVAL_MS,
  extractActiveOperationFromPayload,
  isOperationActive,
  mergeOperationSnapshot,
  normalizeOperationList,
  type OperationSnapshot,
} from './lib/operationState';
import type {
  DiagnosticsQuery,
  LogSettings,
  LogSettingsResponse,
  ScopedDiagnosticsApiResponse,
  ScopedDiagnosticsSnapshot,
} from './lib/diagnosticsClient';
import type { NasPreparedNativeFile } from './lib/nasDownload';
import { readMicroAppPublicPath } from './lib/workbenchClient';

const HubAboutDialog = lazy(() =>
  import('./components/HubAboutDialog').then((m) => ({ default: m.HubAboutDialog })),
);
const UpdateCenterDialog = lazy(() =>
  import('./components/UpdateCenterDialog').then((m) => ({ default: m.UpdateCenterDialog })),
);
const CustomInstallDialog = lazy(() =>
  import('./components/CustomInstallDialog').then((m) => ({ default: m.CustomInstallDialog })),
);
const DiagnosticsModal = lazy(() =>
  import('./components/DiagnosticsModal').then((m) => ({ default: m.DiagnosticsModal })),
);
const WebAppCardDialog = lazy(() =>
  import('./components/WebAppCardDialog').then((m) => ({ default: m.WebAppCardDialog })),
);
const LanPasswordPage = lazy(() =>
  import('./components/LanPasswordPage').then((m) => ({ default: m.LanPasswordPage })),
);

function createInitialDiagnosticsQuery(pluginId?: string): DiagnosticsQuery {
  return {
    page: 1,
    cursorHistory: [],
    level: 'all',
    keyword: '',
    source: '',
    from: '',
    to: '',
    scope: pluginId ? 'plugins' : 'overview',
    pluginIds: pluginId ? [pluginId] : [],
    windowMinutes: 60,
  };
}

type HubModalPayload =
  | { kind: 'uninstall'; pkg: CatalogPackage }
  | { kind: 'clean-data'; pkg: CatalogPackage }
  | { kind: 'info'; pkg: CatalogPackage }
  | { kind: 'diagnostics' };

declare global {
  interface Window {
    openManagedPlugin?: (pkg: CatalogPackage) => Promise<void>;
  }
}

function readMetaContent(name: string): string {
  if (typeof document === 'undefined') {
    return '';
  }
  const meta = document.querySelector<HTMLMetaElement>(`meta[name="${name}"]`);
  const content = meta?.content?.trim() ?? '';
  if (
    content === '__CSRF_TOKEN__' ||
    content === '__SESSION_TOKEN__' ||
    content === '__COMMUNITY_BASE_PATH__'
  ) {
    return '';
  }
  return content;
}

function getStorageKey(kind: 'session' | 'csrf', hubPrefix: string): string {
  return `hg_${kind}:${hubPrefix || '/'}`;
}

function readInitialToken(metaName: string, kind: 'session' | 'csrf', hubPrefix: string): string {
  const fromMeta = readMetaContent(metaName);
  if (fromMeta) {
    return fromMeta;
  }
  if (typeof window !== 'undefined') {
    try {
      return window.sessionStorage.getItem(getStorageKey(kind, hubPrefix))?.trim() ?? '';
    } catch {
      return '';
    }
  }
  return '';
}

interface HubStoreScreenProps {
  hubPrefix: string;
  view: 'checking' | 'market' | LanPasswordView;
  setView: React.Dispatch<React.SetStateAction<'checking' | 'market' | LanPasswordView>>;
  authError: string | null;
  setAuthError: React.Dispatch<React.SetStateAction<string | null>>;
  sessionToken: string;
  sessionTokenRef: React.RefObject<string>;
  csrfTokenRef: React.RefObject<string>;
  buildAuthedHeaders: (includeJson?: boolean, includeCsrf?: boolean) => Record<string, string>;
  acceptSession: (newSession: string, newCsrf: string) => void;
  clearAuthSession: (message?: string) => void;
  registerAuthCleanup: (fn: () => void) => void;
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
  const catalogSeqRef = useRef<number>(0);
  const catalogAbortRef = useRef<AbortController | null>(null);
  const [catalog, setCatalog] = useState<CatalogPayload>({
    categories: [],
    packages: [],
    officialApps: [],
  });
  const [loading, setLoading] = useState<boolean>(true);
  const [refreshing, setRefreshing] = useState<boolean>(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const marketVisible = view === 'market';
  const [authBusy, setAuthBusy] = useState(false);

  const [activeCategory, setActiveCategory] = useState<string>('all');
  const [statusFilter, setStatusFilter] = useState<CatalogStatusFilter>('all');
  const [sourceFilter, setSourceFilter] = useState<string>('all');
  const [sortBy, setSortBy] = useState<CatalogSortBy>('default');
  const [mobileFiltersOpen, setMobileFiltersOpen] = useState<boolean>(false);
  const [searchQuery, setSearchQuery] = useState<string>('');
  const [marketStatusArmed, setMarketStatusArmed] = useState<boolean>(false);
  const [marketStatusDelayMs, setMarketStatusDelayMs] = useState<number>(DEFAULT_STATUS_DEBOUNCE_MS);
  const [marketRefreshAnnounceKey, setMarketRefreshAnnounceKey] = useState<number>(0);
  const pendingManualRefreshAnnounceRef = useRef<boolean>(false);
  const [busyByPluginId, setBusyByPluginId] = useState<Record<string, Exclude<PluginCardBusyAction, null>>>({});

  const [modalState, setModalState] = useState<ModalStackState<HubModalPayload>>(
    () => createModalStackState<HubModalPayload>(),
  );
  const [uninstallCleanMode, setUninstallCleanMode] = useState<PluginCleanMode>('none');
  const [residualCleanMode, setResidualCleanMode] = useState<'config' | 'all'>('config');
  const [pluginInfoDetail, setPluginInfoDetail] = useState<PluginInfoDetail | null>(null);
  const pluginInfoRequest = useRef<AbortController | null>(null);
  const pluginInfoOpenIdRef = useRef<string | null>(null);
  const [pluginInfoLoading, setPluginInfoLoading] = useState<boolean>(false);
  const [pluginInfoError, setPluginInfoError] = useState<string | null>(null);
  const [pluginServiceError, setPluginServiceError] = useState<{ pluginId: string; message: string } | null>(null);
  const [storageExpanded, setStorageExpanded] = useState<boolean>(false);
  const [diagnosticsQuery, setDiagnosticsQuery] = useState<DiagnosticsQuery>(() => createInitialDiagnosticsQuery());
  const [diagnosticsSnapshot, setDiagnosticsSnapshot] = useState<ScopedDiagnosticsSnapshot | null>(null);
  const diagnosticsAbortRef = useRef<AbortController | null>(null);
  const [diagnosticsLoading, setDiagnosticsLoading] = useState<boolean>(false);
  const [diagnosticsError, setDiagnosticsError] = useState<string | null>(null);
  const [diagnosticsDownloading, setDiagnosticsDownloading] = useState<boolean>(false);
  const [diagnosticsDownloadNotice, setDiagnosticsDownloadNotice] = useState<{
    tone: 'info' | 'error';
    text: string;
  } | null>(null);
  const [hubMenuOpen, setHubMenuOpen] = useState<boolean>(false);
  const [aboutOpen, setAboutOpen] = useState(false);
  const [updateCenterOpen, setUpdateCenterOpen] = useState(false);
  const [updateCenterFocusBatchId, setUpdateCenterFocusBatchId] = useState<string | null>(null);
  const [updateCenterFocusState, setUpdateCenterFocusState] = useState<FocusedBatchVerificationState>('idle');
  const focusBatchCheckSeqRef = useRef<number>(0);
  const [confirmCheckIgnored, setConfirmCheckIgnored] = useState<{
    targetKey: string;
    targetName: string;
    isHub: boolean;
    triggerElementId: string;
  } | null>(null);
  const [updateSnapshot, setUpdateSnapshot] = useState<UpdateCenterSnapshot | null>(null);
  const [checkingUpdatesAll, setCheckingUpdatesAll] = useState(false);
  const [checkingTargetKey, setCheckingTargetKey] = useState<string | null>(null);
  const [ignoringTargetKey, setIgnoringTargetKey] = useState<string | null>(null);
  const [batchUpdateBusy, setBatchUpdateBusy] = useState(false);
  const [reconnectingHub, setReconnectingHub] = useState(false);
  const [autoUpdateSaving, setAutoUpdateSaving] = useState(false);
  const [autoUpdateError, setAutoUpdateError] = useState('');
  const prevBatchStatusRef = useRef<string | null>(null);
  const prevUpdatesCheckingRef = useRef<boolean>(false);
  const updatesSeqRef = useRef<number>(0);
  const [customInstallOpen, setCustomInstallOpen] = useState(false);
  const webAppsSeqRef = useRef<number>(0);
  const webAppsAbortRef = useRef<AbortController | null>(null);
  const [authSecurity, setAuthSecurity] = useState<HubAuthSecurityStatus | null>(null);
  const [authSecurityChecking, setAuthSecurityChecking] = useState<boolean>(false);
  const authSecuritySeqRef = useRef<number>(0);
  const authSecurityAbortRef = useRef<AbortController | null>(null);
  const [webApps, setWebApps] = useState<WebAppCardItem[]>([]);
  const [webAppReservedPorts, setWebAppReservedPorts] = useState<number[]>([18119, 18443]);
  const [webAppsLoading, setWebAppsLoading] = useState<boolean>(false);
  const [webAppDialogOpen, setWebAppDialogOpen] = useState<boolean>(false);
  const [webAppTriggerId, setWebAppTriggerId] = useState<string>('addWebAppCardBtn');
  const [editingWebApp, setEditingWebApp] = useState<WebAppCardItem | null>(null);
  const [busyWebAppKey, setBusyWebAppKey] = useState<string | null>(null);
  const hubMenuWrapRef = useRef<HTMLDivElement | null>(null);
  const hubMenuKeys = useMenuKeyboard(hubMenuOpen, setHubMenuOpen, hubMenuWrapRef);
  const [hubOperations, setHubOperations] = useState<OperationSnapshot[]>([]);
  const prevActiveHubOpsRef = useRef<Map<string, OperationSnapshot>>(new Map());
  const pendingHubOpMetaRef = useRef(new Map<string, {
    pluginName: string;
    cleanMode?: PluginCleanMode;
    projectionEnabled?: boolean;
  }>());
  const catalogPackagesRef = useRef<CatalogPackage[]>(catalog.packages);
  catalogPackagesRef.current = catalog.packages;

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

  useEffect(() => {
    registerAuthCleanup(() => {
      catalogSeqRef.current += 1;
      catalogAbortRef.current?.abort();
      catalogAbortRef.current = null;
      webAppsSeqRef.current += 1;
      webAppsAbortRef.current?.abort();
      webAppsAbortRef.current = null;
      authSecuritySeqRef.current += 1;
      authSecurityAbortRef.current?.abort();
      authSecurityAbortRef.current = null;
      setAuthSecurity(null);
      setAuthSecurityChecking(false);
      setLoading(false);
      setRefreshing(false);
      setWebAppsLoading(false);
      pluginInfoRequest.current?.abort();
      setAboutOpen(false);
      setUpdateCenterOpen(false);
      focusBatchCheckSeqRef.current += 1;
      setUpdateCenterFocusBatchId(null);
      setUpdateCenterFocusState('idle');
      setConfirmCheckIgnored(null);
      setUpdateSnapshot(null);
      setReconnectingHub(false);
      setCustomInstallOpen(false);
      setWebAppDialogOpen(false);
      setEditingWebApp(null);
      setBusyWebAppKey(null);
      setWebApps([]);
      setModalState(createModalStackState<HubModalPayload>());
      setUninstallCleanMode('none');
    });
  }, [registerAuthCleanup, setModalState]);

  const fetchCatalog = useCallback(
    async (mode: 'load' | 'refresh' | 'background' | 'silent' = 'load', overrideSessionToken?: string) => {
      const reqSeq = ++catalogSeqRef.current;
      catalogAbortRef.current?.abort();
      const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
      catalogAbortRef.current = controller;

      if (mode === 'refresh') {
        setRefreshing(true);
      } else if (mode === 'load') {
        setLoading(true);
      }
      if (mode !== 'background' && mode !== 'silent') setErrorMessage(null);

      try {
        const headers: Record<string, string> = {};
        const activeSession =
          overrideSessionToken !== undefined ? overrideSessionToken : sessionTokenRef.current;
        if (activeSession) {
          headers['X-Hub-Session'] = activeSession;
        }
        const resp = await fetch(hubUrl('api/catalog'), {
          method: 'GET',
          credentials: 'same-origin',
          cache: 'no-store',
          headers,
          signal: controller?.signal,
        });

        const body = (await resp.json().catch(() => null)) as {
          ok?: boolean;
          catalog?: CatalogPayload;
          operations?: unknown[];
          error?: string;
          errorCode?: string;
        } | null;

        if (reqSeq !== catalogSeqRef.current) {
          return;
        }

        if (resp.status === 401) {
          clearAuthSession();
          return;
        }
        if (resp.status === 403 && body?.errorCode === 'PASSWORD_RESET_REQUIRED') {
          setModalState(createModalStackState<HubModalPayload>());
          setHubMenuOpen(false);
          setAuthError(null);
          setView('setup');
          return;
        }

        if (!resp.ok || !body?.ok || !body.catalog) {
          throw new Error(body?.error || `无法加载插件目录 (${resp.status})`);
        }

        setView((current) => current === 'reset' ? current : 'market');
        setCatalog(body.catalog);
        if (mode === 'refresh' && pendingManualRefreshAnnounceRef.current) {
          pendingManualRefreshAnnounceRef.current = false;
          setMarketStatusDelayMs(0);
          setMarketStatusArmed(true);
          setMarketRefreshAnnounceKey((k) => k + 1);
        }
        if (Array.isArray(body.operations)) {
          const ops = normalizeOperationList(body.operations);
          setHubOperations(ops);
        }
      } catch (err) {
        if (mode === 'refresh') {
          pendingManualRefreshAnnounceRef.current = false;
        }
        if (controller?.signal.aborted || reqSeq !== catalogSeqRef.current) {
          return;
        }
        const msg = err instanceof Error ? err.message : '加载插件目录失败';
        if (mode !== 'background' && mode !== 'silent') setErrorMessage(msg);
        if (mode !== 'load' && mode !== 'silent') showToast(msg, { tone: 'error' });
      } finally {
        if (catalogAbortRef.current === controller) {
          catalogAbortRef.current = null;
        }
        if (reqSeq === catalogSeqRef.current) {
          setLoading(false);
          setRefreshing(false);
        }
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing HubStoreScreen auth/session callback deps; defer semantic review to dedicated follow-up.
    [clearAuthSession, hubUrl, showToast],
  );

  const fetchWebApps = useCallback(
    async (overrideSessionToken?: string) => {
      const reqSeq = ++webAppsSeqRef.current;
      webAppsAbortRef.current?.abort();
      const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
      webAppsAbortRef.current = controller;
      setWebAppsLoading(true);
      try {
        const headers: Record<string, string> = {};
        const activeSession =
          overrideSessionToken !== undefined ? overrideSessionToken : sessionTokenRef.current;
        if (activeSession) {
          headers['X-Hub-Session'] = activeSession;
        }
        const resp = await fetch(hubUrl('api/web-apps'), {
          method: 'GET',
          credentials: 'same-origin',
          cache: 'no-store',
          headers,
          signal: controller?.signal,
        });
        const body = (await resp.json().catch(() => null)) as {
          ok?: boolean;
          apps?: WebAppCardItem[];
          reservedPorts?: number[];
          error?: string;
        } | null;
        if (reqSeq !== webAppsSeqRef.current || controller?.signal.aborted) {
          return;
        }
        if (resp.status === 401) {
          clearAuthSession(body?.error || '登录会话已失效，请重新验证管理员身份');
          return;
        }
        if (resp.ok && body?.ok && Array.isArray(body.apps)) {
          setWebApps(body.apps);
          if (Array.isArray(body.reservedPorts)) {
            setWebAppReservedPorts(body.reservedPorts);
          }
        }
      } catch {
        // Keep current list on transient/aborted fetches
      } finally {
        if (webAppsAbortRef.current === controller) {
          webAppsAbortRef.current = null;
        }
        if (reqSeq === webAppsSeqRef.current) {
          setWebAppsLoading(false);
        }
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing HubStoreScreen auth/session callback deps; defer semantic review to dedicated follow-up.
    [clearAuthSession, hubUrl],
  );

  useEffect(() => {
    void fetchCatalog();
    return () => {
      catalogSeqRef.current += 1;
      catalogAbortRef.current?.abort();
      catalogAbortRef.current = null;
      webAppsSeqRef.current += 1;
      webAppsAbortRef.current?.abort();
      webAppsAbortRef.current = null;
      diagnosticsAbortRef.current?.abort();
      diagnosticsAbortRef.current = null;
    };
  }, [fetchCatalog]);

  const ingestUpdateSnapshot = useCallback(
    (body: Record<string, unknown> | null, advanceSeq = true): UpdateCenterSnapshot | null => {
      if (!body || !body.hub || !Array.isArray(body.plugins)) {
        return null;
      }
      if (advanceSeq) {
        updatesSeqRef.current += 1;
      }
      const snap: UpdateCenterSnapshot = {
        checking: Boolean(body.checking),
        lastCheckedAt: typeof body.lastCheckedAt === 'number' ? body.lastCheckedAt : null,
        badgeCount: typeof body.badgeCount === 'number' ? body.badgeCount : 0,
        sourceError: typeof body.sourceError === 'string' ? body.sourceError : null,
        hub: body.hub as UpdateCenterSnapshot['hub'],
        plugins: body.plugins as UpdateCenterSnapshot['plugins'],
        batch: (body.batch as UpdateCenterSnapshot['batch']) ?? null,
        auto: extractAutoUpdateStatusPayload(body.auto),
      };
      setUpdateSnapshot(snap);
      return snap;
    },
    [],
  );

  const fetchUpdates = useCallback(async () => {
    const reqSeq = ++updatesSeqRef.current;
    try {
      const resp = await fetch(hubUrl('api/updates'), {
        method: 'GET',
        credentials: 'same-origin',
        cache: 'no-store',
        headers: buildAuthedHeaders(false, false),
      });
      if (reqSeq !== updatesSeqRef.current) {
        return null;
      }
      if (resp.status === 401) {
        const body = (await resp.json().catch(() => null)) as { error?: string } | null;
        clearAuthSession(body?.error || '登录会话已失效，请重新登录。');
        return null;
      }
      const body = (await resp.json().catch(() => null)) as Record<string, unknown> | null;
      if (reqSeq !== updatesSeqRef.current) {
        return null;
      }
      if (!resp.ok || !body?.ok) {
        if (
          prevBatchStatusRef.current === 'waiting_hub_restart' &&
          isHubDisconnectError(resp.status, body)
        ) {
          setReconnectingHub(true);
        }
        return null;
      }
      setReconnectingHub(false);
      const snap = ingestUpdateSnapshot(body, false);
      if (snap) {
        focusBatchCheckSeqRef.current += 1;
        setUpdateCenterFocusState((prev) =>
          prev === 'checking' || prev === 'unverified' ? 'verified' : prev,
        );
        const prevStatus = prevBatchStatusRef.current;
        const nextStatus = snap.batch?.status ?? null;
        const wasActive = prevStatus === 'running' || prevStatus === 'waiting_hub_restart';
        const nowActive = isBatchActive(snap.batch);
        prevBatchStatusRef.current = nextStatus;
        if (wasActive && !nowActive && snap.batch) {
          const hasBatchFailure = snap.batch.items.some(
            (it) => it.status === 'failed' || it.status === 'interrupted',
          );
          const hasBatchSkipped = snap.batch.items.some((it) => it.status === 'skipped');
          const batchTone = hasBatchFailure
            ? 'error'
            : snap.batch.status === 'cancelled' || hasBatchSkipped
              ? 'warn'
              : 'success';
          showToast(formatBatchTerminalToast(snap.batch), { tone: batchTone });
          void refreshNotifications();
          void fetchCatalog('refresh');
        }
        const wasChecking = prevUpdatesCheckingRef.current;
        prevUpdatesCheckingRef.current = snap.checking;
        if (wasChecking && !snap.checking) {
          void fetchCatalog('background');
        }
      }
      return snap;
    } catch {
      if (reqSeq !== updatesSeqRef.current) {
        return null;
      }
      if (prevBatchStatusRef.current === 'waiting_hub_restart') {
        setReconnectingHub(true);
      }
      return null;
    }
  }, [buildAuthedHeaders, clearAuthSession, fetchCatalog, hubUrl, ingestUpdateSnapshot, refreshNotifications, showToast]);

  const acceptAndRefresh = useCallback(
    (newSession: string, newCsrf: string) => {
      acceptSession(newSession, newCsrf);
      void refreshNotifications();
    },
    [acceptSession, refreshNotifications],
  );

  const fetchAuthSecurity = useCallback(
    async (opts?: { overrideSessionToken?: string; manual?: boolean }) => {
      const manual = opts?.manual === true;
      const reqSeq = ++authSecuritySeqRef.current;
      authSecurityAbortRef.current?.abort();
      const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
      authSecurityAbortRef.current = controller;
      setAuthSecurityChecking(true);
      try {
        const headers: Record<string, string> = {};
        const activeSession =
          opts?.overrideSessionToken !== undefined
            ? opts.overrideSessionToken
            : sessionTokenRef.current;
        if (activeSession) {
          headers['X-Hub-Session'] = activeSession;
        }
        const resp = await fetch(hubUrl('api/auth/security'), {
          method: 'GET',
          credentials: 'same-origin',
          cache: 'no-store',
          headers,
          signal: controller?.signal,
        });
        if (reqSeq !== authSecuritySeqRef.current) {
          return;
        }
        if (resp.status === 401) {
          clearAuthSession();
          return;
        }
        if (!resp.ok) {
          if (manual) {
            const errBody = (await resp.json().catch(() => null)) as { error?: unknown } | null;
            if (reqSeq !== authSecuritySeqRef.current) {
              return;
            }
            const serverErr =
              errBody && typeof errBody.error === 'string' && errBody.error.trim()
                ? errBody.error.trim()
                : '';
            showToast(serverErr || `密码状态检测失败 (${resp.status})`, { tone: 'error' });
          }
          return;
        }
        const body = (await resp.json().catch(() => null)) as unknown;
        if (reqSeq !== authSecuritySeqRef.current) {
          return;
        }
        const normalized = normalizeHubAuthSecurityStatus(body);
        if (normalized) {
          if (
            typeof body === 'object' &&
            body !== null &&
            !Array.isArray(body)
          ) {
            const rawSession = (body as { sessionToken?: unknown }).sessionToken;
            const rawCsrf = (body as { csrfToken?: unknown }).csrfToken;
            if (
              typeof rawSession === 'string' &&
              rawSession.trim() &&
              typeof rawCsrf === 'string' &&
              rawCsrf.trim()
            ) {
              acceptAndRefresh(rawSession, rawCsrf);
            }
          }
          setAuthSecurity(normalized);
          if (manual) {
            showToast(
              normalized.corrupted
                ? normalized.error || '管理密码记录仍处于异常状态'
                : '局域网管理密码配置已恢复正常',
              { tone: normalized.corrupted ? 'error' : 'success' },
            );
          }
        } else if (manual) {
          showToast('密码状态检测返回异常，请稍后重试', { tone: 'error' });
        }
      } catch {
        if (controller?.signal.aborted || reqSeq !== authSecuritySeqRef.current) {
          return;
        }
        if (manual) {
          showToast('密码状态检测失败，请检查网络连接后重试', { tone: 'error' });
        }
      } finally {
        if (authSecurityAbortRef.current === controller) {
          authSecurityAbortRef.current = null;
        }
        if (reqSeq === authSecuritySeqRef.current) {
          setAuthSecurityChecking(false);
        }
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing HubStoreScreen auth/session callback deps; defer semantic review to dedicated follow-up.
    [acceptAndRefresh, clearAuthSession, hubUrl, showToast],
  );

  useEffect(() => () => {
    authSecuritySeqRef.current += 1;
    authSecurityAbortRef.current?.abort();
    authSecurityAbortRef.current = null;
  }, []);

  useEffect(() => {
    if (!marketVisible) {
      return;
    }
    void fetchWebApps();
    void fetchUpdates();
    void fetchAuthSecurity();
  }, [fetchAuthSecurity, fetchUpdates, fetchWebApps, marketVisible]);

  const updatePollActive =
    marketVisible &&
    (isBatchActive(updateSnapshot?.batch) || reconnectingHub || Boolean(updateSnapshot?.checking));
  const updatePollDelayMs = isBatchActive(updateSnapshot?.batch) || reconnectingHub ? 1500 : 2000;

  useEffect(() => {
    if (!updatePollActive) {
      return;
    }
    let cancelled = false;
    let timerId: number | null = null;
    const scheduleNext = () => {
      if (cancelled) {
        return;
      }
      timerId = window.setTimeout(() => {
        timerId = null;
        void fetchUpdates().finally(() => {
          scheduleNext();
        });
      }, updatePollDelayMs);
    };
    scheduleNext();
    return () => {
      cancelled = true;
      if (timerId !== null) {
        window.clearTimeout(timerId);
      }
    };
  }, [fetchUpdates, updatePollActive, updatePollDelayMs]);

  useEffect(() => {
    if (!marketVisible || !catalog.sourcesRefreshing || loading || refreshing) return;
    const timer = window.setTimeout(() => {
      if (!catalogAbortRef.current) void fetchCatalog('background');
    }, 5000);
    return () => window.clearTimeout(timer);
  }, [catalog, marketVisible, loading, refreshing, fetchCatalog]);


  const handlePasswordReset = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    const newPassword = String(fields.get('newPassword'));
    const confirmPassword = String(fields.get('confirmPassword'));
    if (Array.from(newPassword.trim()).length < 12) {
      setAuthError('新密码至少需要 12 个字符');
      return;
    }
    if (newPassword !== confirmPassword) {
      setAuthError('两次输入的新密码不一致');
      return;
    }
    setAuthBusy(true);
    setAuthError(null);
    try {
      const resp = await fetch(hubUrl('api/auth/password'), {
        method: 'POST',
        credentials: 'same-origin',
        headers: buildAuthedHeaders(true, true),
        body: JSON.stringify({ newPassword, confirmPassword }),
      });
      const body = await resp.json();
      if ((view === 'setup' && resp.status === 401) ||
          (resp.status === 403 && body?.errorCode === 'PASSWORD_RESET_REQUIRED')) {
        window.location.reload();
        return;
      }
      if (resp.status === 401) {
        clearAuthSession('会话已失效，请重新登录');
        return;
      }
      if (!resp.ok || !body?.ok || !body.sessionToken || !body.csrfToken) {
        throw new Error(body?.error || '重置密码失败');
      }
      acceptAndRefresh(body.sessionToken, body.csrfToken);
      showToast('新密码已保存', { tone: 'success' });
      void fetchAuthSecurity({ overrideSessionToken: body.sessionToken });
      await fetchCatalog('refresh', body.sessionToken);
    } catch (err) {
      setAuthError(err instanceof Error ? err.message : '重置密码失败');
    } finally {
      setAuthBusy(false);
    }
  };

  const handleLanLogin = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    const loginPayload = buildLanLoginPayload(String(fields.get('userId')), String(fields.get('password')));
    if (!loginPayload) {
      setAuthError('请输入 NAS 机主账号 ID 和管理密码');
      return;
    }

    setAuthBusy(true);
    setAuthError(null);
    try {
      const resp = await fetch(hubUrl('api/auth/login'), {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(loginPayload),
      });
      const body = (await resp.json().catch(() => null)) as {
        ok?: boolean;
        sessionToken?: string;
        csrfToken?: string;
        errorCode?: string;
        rateLimitScope?: string;
        error?: string;
      } | null;

      if (resp.status === 403 && body?.errorCode === 'PASSWORD_RESET_REQUIRED') {
        window.location.reload();
        return;
      }
      if (!resp.ok || !body?.ok || !body.sessionToken || !body.csrfToken) {
        let errMsg = body?.error || '登录失败，请核对机主账号 ID 和管理密码';
        if (
          body?.errorCode === 'LOGIN_RATE_LIMITED' &&
          body?.rateLimitScope === 'global' &&
          !errMsg.includes('小米')
        ) {
          errMsg += '（也可直接从小米智能存储 App 进入插件中心）';
        }
        throw new Error(errMsg);
      }

      acceptAndRefresh(body.sessionToken, body.csrfToken);
      showToast('已通过局域网管理认证', { tone: 'success' });
      await fetchCatalog('load', body.sessionToken);
    } catch (err) {
      setAuthError(err instanceof Error ? err.message : '认证请求失败');
    } finally {
      setAuthBusy(false);
    }
  };

  const handleLanLogout = useCallback(async () => {
    const activeSession = sessionTokenRef.current;
    const activeCsrf = csrfTokenRef.current;
    try {
      const headers: Record<string, string> = {};
      if (activeSession) {
        headers['X-Hub-Session'] = activeSession;
      }
      if (activeCsrf) {
        headers['X-CSRF-Token'] = activeCsrf;
      }
      const res = await fetch(hubUrl('api/auth/logout'), {
        method: 'POST',
        credentials: 'same-origin',
        headers,
      });
      let payloadOk: boolean | null = null;
      let serverError: string | null = null;
      try {
        const data = (await res.json()) as { ok?: unknown; error?: unknown };
        payloadOk = typeof data?.ok === 'boolean' ? data.ok : null;
        serverError = typeof data?.error === 'string' ? data.error : null;
      } catch {
        payloadOk = null;
      }
      const outcome = resolveLanLogoutOutcome({
        httpStatus: res.status,
        payloadOk,
        serverError,
      });
      if (outcome.clearLocalSession) {
        clearAuthSession();
      } else {
        setErrorMessage(outcome.message);
      }
      showToast(outcome.message);
    } catch {
      const outcome = resolveLanLogoutOutcome({ networkError: true });
      setErrorMessage(outcome.message);
      showToast(outcome.message);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing HubStoreScreen auth/session callback deps; defer semantic review to dedicated follow-up.
  }, [clearAuthSession, hubUrl, showToast]);

  const clearPluginBusy = useCallback((pkgId: string) => {
    setBusyByPluginId((prev) => {
      const next = { ...prev };
      delete next[pkgId];
      return next;
    });
  }, []);

  const recordIncomingHubOperation = useCallback(
    (op: OperationSnapshot) => {
      setHubOperations((prev) => mergeOperationSnapshot(prev, op));
      void refreshNotifications();
    },
    [refreshNotifications],
  );

  useEffect(() => {
    const nextMap = new Map<string, OperationSnapshot>();
    for (const op of hubOperations) {
      if (isOperationActive(op)) {
        nextMap.set(op.operationId, op);
      }
    }
    prevActiveHubOpsRef.current = nextMap;
  }, [hubOperations]);

  const hasActiveHubOperations =
    marketVisible && hubOperations.some((op) => isOperationActive(op));

  useEffect(() => {
    if (!hasActiveHubOperations || typeof window === 'undefined') {
      return;
    }
    let cancelled = false;
    let timerId: number | null = null;
    const controller = new AbortController();

    const pollOnce = async () => {
      if (cancelled || controller.signal.aborted) {
        return;
      }
      try {
        const headers = buildAuthedHeaders(false, false);
        const resp = await fetch(hubUrl('api/operations'), {
          method: 'GET',
          credentials: 'same-origin',
          cache: 'no-store',
          headers,
          signal: controller.signal,
        });
        const body = (await resp.json().catch(() => null)) as {
          ok?: boolean;
          operations?: unknown[];
          error?: string;
        } | null;
        if (cancelled || controller.signal.aborted) {
          return;
        }
        if (resp.status === 401) {
          if ((headers['X-Hub-Session'] || '') === sessionTokenRef.current) {
            clearAuthSession(body?.error || '登录会话已失效，请重新验证管理员身份');
          }
          return;
        }
        if (resp.ok && body?.ok && Array.isArray(body.operations)) {
          const nextList = normalizeOperationList(body.operations);
          setHubOperations(nextList);

          const finishedOps: OperationSnapshot[] = [];
          for (const op of nextList) {
            if (!isOperationActive(op) && prevActiveHubOpsRef.current.has(op.operationId)) {
              prevActiveHubOpsRef.current.delete(op.operationId);
              finishedOps.push(op);
            }
          }
          if (finishedOps.length > 0) {
            for (const doneOp of finishedOps) {
              const pendingMeta = pendingHubOpMetaRef.current.get(doneOp.operationId);
              pendingHubOpMetaRef.current.delete(doneOp.operationId);
              if (doneOp.operationStatus === 'succeeded') {
                const catalogPkgName = catalogPackagesRef.current.find(
                  (p) => p.id === doneOp.target,
                )?.name;
                showToast(
                  formatHubOperationSuccessToast(doneOp, {
                    pluginName: pendingMeta?.pluginName ?? catalogPkgName,
                    cleanMode: pendingMeta?.cleanMode,
                    projectionEnabled: pendingMeta?.projectionEnabled,
                  }),
                );
              } else if (doneOp.errorCode === 'INSTALL_CANCELLED') {
                showToast('已取消安装');
              } else {
                showToast(doneOp.error || `${doneOp.title} 未完成`);
              }
            }
            void refreshNotifications();
            void fetchCatalog('refresh');
            void fetchUpdates();
            const openInfoId = pluginInfoOpenIdRef.current;
            if (openInfoId && finishedOps.some((op) => op.target === openInfoId)) {
              void refreshPluginInfoRef.current(openInfoId, false);
            }
          }
          if (nextList.some((op) => isOperationActive(op)) && !cancelled) {
            timerId = window.setTimeout(() => {
              void pollOnce();
            }, OPERATION_POLL_INTERVAL_MS);
          }
          return;
        }
      } catch {
        if (cancelled || controller.signal.aborted) {
          return;
        }
      }
      if (!cancelled) {
        timerId = window.setTimeout(() => {
          void pollOnce();
        }, OPERATION_POLL_INTERVAL_MS);
      }
    };

    timerId = window.setTimeout(() => {
      void pollOnce();
    }, OPERATION_POLL_INTERVAL_MS);

    return () => {
      cancelled = true;
      controller.abort();
      if (timerId !== null) {
        window.clearTimeout(timerId);
      }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing HubStoreScreen polling effect deps; defer semantic review to dedicated follow-up.
  }, [
    buildAuthedHeaders,
    clearAuthSession,
    fetchCatalog,
    hasActiveHubOperations,
    hubUrl,
    refreshNotifications,
    showToast,
  ]);

  const runPluginMutation = useCallback(
    async (action: 'install' | 'uninstall', pkg: CatalogPackage, cleanMode: PluginCleanMode = 'none') => {
      setBusyByPluginId((prev) => ({ ...prev, [pkg.id]: action }));
      try {
        const effectiveCleanMode: PluginCleanMode = action === 'uninstall' ? cleanMode : 'none';
        const resp = await fetch(hubUrl(`api/${action}`), {
          method: 'POST',
          credentials: 'same-origin',
          headers: buildAuthedHeaders(true, true),
          body: JSON.stringify({
            ...buildPluginMutationPayload(pkg.id, effectiveCleanMode),
            ...(action === 'install' && pkg.sourceId ? {sourceId: pkg.sourceId} : {}),
            waitTimeoutSec: action === 'install' ? 0 : 0.4,
          }),
        });

        const body = (await resp.json().catch(() => null)) as Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          error?: string;
        } | null;

        if (resp.status === 401) {
          const authMsg = body?.error || '登录会话已失效，请重新验证管理员身份';
          clearAuthSession(authMsg);
          showToast(authMsg);
          return false;
        }

        if (!resp.ok || !body?.ok) {
          const conflictOp = extractActiveOperationFromPayload(body);
          if (conflictOp) {
            recordIncomingHubOperation(conflictOp);
          }
          throw new Error(body?.error || '操作未完成，请稍后重试');
        }

        if (resp.status === 202 || body.accepted) {
          const acceptedOp = extractActiveOperationFromPayload(body);
          if (acceptedOp) {
            pendingHubOpMetaRef.current.set(acceptedOp.operationId, {
              pluginName: pkg.name,
              cleanMode: action === 'uninstall' ? effectiveCleanMode : undefined,
            });
            recordIncomingHubOperation(acceptedOp);
          }
          if (action === 'install') {
            const startVerb =
              pkg.status === 'update_available'
                ? '开始更新'
                : pkg.status === 'entry_missing'
                  ? '开始修复部署'
                  : '开始安装';
            showToast(`${startVerb}：${pkg.name}`);
          } else {
            showToast(`开始卸载：${pkg.name}`);
          }
          return true;
        }

        showToast(
          action === 'install'
            ? `${pkg.name} 已部署完成`
            : formatUninstallSuccessToast(pkg.name, effectiveCleanMode),
        );
        void refreshNotifications();
        await fetchCatalog('refresh');
        void fetchUpdates();
        return true;
      } catch (err) {
        showToast(err instanceof Error ? err.message : '执行插件操作失败');
        return false;
      } finally {
        clearPluginBusy(pkg.id);
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing HubStoreScreen plugin-action callback deps; defer semantic review to dedicated follow-up.
    [
      buildAuthedHeaders,
      clearAuthSession,
      clearPluginBusy,
      fetchCatalog,
      hubUrl,
      recordIncomingHubOperation,
      refreshNotifications,
      showToast,
    ],
  );

  const resolveIsExternalPlugin = useCallback(
    (pkg: CatalogPackage) =>
      Boolean(pkg.residualData?.isExternal ?? (pkg.extension && pkg.sourceId !== 'official')),
    [],
  );

  const runCleanPluginData = useCallback(
    async (pkg: CatalogPackage, cleanMode: 'config' | 'all') => {
      setBusyByPluginId((prev) => ({ ...prev, [pkg.id]: 'clean_data' }));
      try {
        const resp = await fetch(hubUrl('api/plugin/clean-data'), {
          method: 'POST',
          credentials: 'same-origin',
          headers: buildAuthedHeaders(true, true),
          body: JSON.stringify({
            id: pkg.id,
            cleanMode,
            confirmClean: true,
            waitTimeoutSec: 0.4,
          }),
        });

        const body = (await resp.json().catch(() => null)) as Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          error?: string;
        } | null;

        if (resp.status === 401) {
          const authMsg = body?.error || '登录会话已失效，请重新验证管理员身份';
          clearAuthSession(authMsg);
          showToast(authMsg);
          return false;
        }

        if (!resp.ok || !body?.ok) {
          const conflictOp = extractActiveOperationFromPayload(body);
          if (conflictOp) {
            recordIncomingHubOperation(conflictOp);
          }
          throw new Error(body?.error || '清理残留数据失败，请稍后重试');
        }

        if (resp.status === 202 || body.accepted) {
          const acceptedOp = extractActiveOperationFromPayload(body);
          if (acceptedOp) {
            pendingHubOpMetaRef.current.set(acceptedOp.operationId, {
              pluginName: pkg.name,
              cleanMode,
            });
            recordIncomingHubOperation(acceptedOp);
          }
          showToast(`开始清理：${pkg.name}`);
          return true;
        }

        showToast(formatCleanDataSuccessToast(pkg.name, cleanMode));
        void refreshNotifications();
        await fetchCatalog('refresh');
        void fetchUpdates();
        return true;
      } catch (err) {
        showToast(err instanceof Error ? err.message : '清理残留数据失败');
        return false;
      } finally {
        clearPluginBusy(pkg.id);
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing HubStoreScreen clean-data callback deps; defer semantic review to dedicated follow-up.
    [
      buildAuthedHeaders,
      clearAuthSession,
      clearPluginBusy,
      fetchCatalog,
      hubUrl,
      recordIncomingHubOperation,
      refreshNotifications,
      showToast,
    ],
  );

  const handleToggleProjection = useCallback(
    async (pkg: CatalogPackage, nextEnabled: boolean) => {
      setBusyByPluginId((prev) => ({ ...prev, [pkg.id]: 'projection' }));
      try {
        const resp = await fetch(hubUrl('api/native-projection'), {
          method: 'POST',
          credentials: 'same-origin',
          headers: buildAuthedHeaders(true, true),
          body: JSON.stringify({ id: pkg.id, enabled: nextEnabled, waitTimeoutSec: 0.4 }),
        });
        const body = (await resp.json().catch(() => null)) as Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          error?: string;
        } | null;
        if (resp.status === 401) {
          const authMsg = body?.error || '登录会话已失效，请重新验证管理员身份';
          clearAuthSession(authMsg);
          showToast(authMsg);
          return;
        }
        if (!resp.ok || !body?.ok) {
          const conflictOp = extractActiveOperationFromPayload(body);
          if (conflictOp) {
            recordIncomingHubOperation(conflictOp);
          }
          throw new Error(body?.error || '更新原生入口固定状态失败');
        }
        if (resp.status === 202 || body.accepted) {
          const acceptedOp = extractActiveOperationFromPayload(body);
          if (acceptedOp) {
            pendingHubOpMetaRef.current.set(acceptedOp.operationId, {
              pluginName: pkg.name,
              projectionEnabled: nextEnabled,
            });
            recordIncomingHubOperation(acceptedOp);
          }
          showToast(`「${pkg.name}」原生入口更新已转入后台执行`);
          return;
        }
        showToast(formatProjectionSuccessToast(pkg.name, nextEnabled));
        await fetchCatalog('refresh');
      } catch (err) {
        showToast(err instanceof Error ? err.message : '更新原生入口状态失败');
      } finally {
        clearPluginBusy(pkg.id);
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing HubStoreScreen projection callback deps; defer semantic review to dedicated follow-up.
    [
      buildAuthedHeaders,
      clearAuthSession,
      clearPluginBusy,
      fetchCatalog,
      hubUrl,
      recordIncomingHubOperation,
      refreshNotifications,
      showToast,
    ],
  );

  const refreshPluginInfo = useCallback(
    async (pkgId: string, showLoading: boolean) => {
      await executePluginInfoRefresh({
        pkgId,
        showLoading,
        requestRef: pluginInfoRequest,
        fetchInfo: async (id, signal) => {
          const resp = await fetch(hubUrl(`api/plugin/info?id=${encodeURIComponent(id)}`), {
            method: 'GET',
            signal,
            credentials: 'same-origin',
            headers: buildAuthedHeaders(false, false),
          });
          const body = (await resp.json().catch(() => null)) as {
            ok?: boolean;
            plugin?: PluginInfoDetail;
            error?: string;
          } | null;
          return { status: resp.status, ok: resp.ok, body };
        },
        setLoading: setPluginInfoLoading,
        setDetail: setPluginInfoDetail,
        setError: setPluginInfoError,
        onAuthExpired: clearAuthSession,
      });
    },
    [buildAuthedHeaders, clearAuthSession, hubUrl],
  );

  const refreshPluginInfoRef = useRef(refreshPluginInfo);
  refreshPluginInfoRef.current = refreshPluginInfo;

  const handleOpenPluginInfo = useCallback(
    async (pkg: CatalogPackage, triggerId: string) => {
      pluginInfoOpenIdRef.current = pkg.id;
      setPluginInfoDetail(null);
      setPluginInfoError(null);
      setPluginServiceError(null);
      setStorageExpanded(false);
      setModalState((prev) =>
        pushModal(prev, {
          id: `info-${pkg.id}`,
          title: `插件信息 · ${pkg.name}`,
          triggerElementId: triggerId,
          payload: { kind: 'info', pkg },
        }),
      );
      await refreshPluginInfo(pkg.id, true);
    },
    [refreshPluginInfo],
  );

  const handleControlPluginService = useCallback(
    async (pkg: CatalogPackage, action: PluginServiceAction) => {
      await executePluginServiceControl({
        pkg,
        action,
        sendRequest: async (id, act) => {
          const resp = await fetch(hubUrl(`api/plugin/${act}`), {
            method: 'POST',
            credentials: 'same-origin',
            headers: buildAuthedHeaders(true, true),
            body: JSON.stringify({ id, waitTimeoutSec: 3.0 }),
          });
          const body = (await resp.json().catch(() => null)) as (Record<string, unknown> & {
            ok?: boolean;
            accepted?: boolean;
            serviceStatus?: string;
            error?: string;
          }) | null;
          return { status: resp.status, ok: resp.ok, body };
        },
        extractActiveOperation: extractActiveOperationFromPayload,
        clearServiceError: (id) => {
          setPluginServiceError((prev) => (prev?.pluginId === id ? null : prev));
        },
        setBusy: (id, act) => {
          setBusyByPluginId((prev) => ({ ...prev, [id]: act }));
        },
        clearBusy: clearPluginBusy,
        onAuthExpired: clearAuthSession,
        recordIncomingOperation: recordIncomingHubOperation,
        recordPendingOperationMeta: (operationId, pluginName) => {
          pendingHubOpMetaRef.current.set(operationId, { pluginName });
        },
        applyServiceStatusToDetail: (id, serviceStatus) => {
          setPluginInfoDetail((prev) => (prev && prev.id === id ? { ...prev, serviceStatus } : prev));
        },
        refreshCatalog: (mode) => {
          void fetchCatalog(mode);
        },
        refreshOpenPluginInfo: (id) => {
          if (pluginInfoOpenIdRef.current === id) {
            void refreshPluginInfo(id, false);
          }
        },
        setServiceError: (id, message) => {
          setPluginServiceError({ pluginId: id, message });
        },
        showToast,
      });
    },
    [
      buildAuthedHeaders,
      clearAuthSession,
      clearPluginBusy,
      fetchCatalog,
      hubUrl,
      recordIncomingHubOperation,
      refreshPluginInfo,
      showToast,
    ],
  );

  const handleClearPluginCache = useCallback(
    async (pkg: CatalogPackage) => {
      setBusyByPluginId((prev) => ({ ...prev, [pkg.id]: 'cache' }));
      try {
        const resp = await fetch(hubUrl('api/plugin/clear-cache'), {
          method: 'POST',
          credentials: 'same-origin',
          headers: buildAuthedHeaders(true, true),
          body: JSON.stringify({ id: pkg.id, waitTimeoutSec: 0.4 }),
        });
        const body = (await resp.json().catch(() => null)) as Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          freedBytes?: number;
          plugin?: PluginInfoDetail;
          error?: string;
        } | null;
        if (resp.status === 401) {
          const authMsg = body?.error || '登录会话已失效，请重新验证管理员身份';
          clearAuthSession(authMsg);
          showToast(authMsg);
          return;
        }
        if (!resp.ok || !body?.ok) {
          const conflictOp = extractActiveOperationFromPayload(body);
          if (conflictOp) {
            recordIncomingHubOperation(conflictOp);
          }
          throw new Error(body?.error || '清理插件缓存失败');
        }
        if (resp.status === 202 || body.accepted) {
          const acceptedOp = extractActiveOperationFromPayload(body);
          if (acceptedOp) {
            recordIncomingHubOperation(acceptedOp);
          }
          showToast(`开始清理缓存：${pkg.name}`);
          return;
        }
        if (body.plugin) {
          setPluginInfoDetail(body.plugin);
        }
        void refreshNotifications();
        showToast(
          `已清理「${pkg.name}」缓存 ${formatStorageBytes(body.freedBytes ?? 0)}（配置与 /nas/pool0 用户数据未受影响）`,
        );
      } catch (err) {
        showToast(err instanceof Error ? err.message : '清理插件缓存失败');
      } finally {
        clearPluginBusy(pkg.id);
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing HubStoreScreen toggle callback deps; defer semantic review to dedicated follow-up.
    [buildAuthedHeaders, clearAuthSession, clearPluginBusy, hubUrl, recordIncomingHubOperation, showToast],
  );

  const handleOpenPlugin = useCallback(
    async (pkg: CatalogPackage) => {
      if (!pkg.entryUrl || !pkg.entryUrl.trim()) {
        return;
      }
      if (typeof window !== 'undefined' && typeof window.openManagedPlugin === 'function') {
        await window.openManagedPlugin(pkg);
        return;
      }
      showToast(`正在打开 ${pkg.name}`);
    },
    [showToast],
  );

  const handleOpenAddWebApp = useCallback((triggerId: string) => {
    setEditingWebApp(null);
    setWebAppTriggerId(triggerId);
    setWebAppDialogOpen(true);
  }, []);

  const handleOpenEditWebApp = useCallback((card: WebAppCardItem, triggerId: string) => {
    setEditingWebApp(card);
    setWebAppTriggerId(triggerId);
    setWebAppDialogOpen(true);
  }, []);

  const handleToggleWebAppPin = useCallback(
    async (card: WebAppCardItem) => {
      setBusyWebAppKey(card.key);
      try {
        const resp = await fetch(hubUrl('api/web-apps/pin'), {
          method: 'POST',
          credentials: 'same-origin',
          headers: buildAuthedHeaders(true, true),
          body: JSON.stringify({ key: card.key, pinned: !card.pinned }),
        });
        const body = (await resp.json().catch(() => null)) as {
          ok?: boolean;
          apps?: WebAppCardItem[];
          error?: string;
        } | null;
        if (resp.status === 401) {
          const authMsg = body?.error || '登录会话已失效，请重新验证管理员身份';
          clearAuthSession(authMsg);
          showToast(authMsg);
          return;
        }
        if (!resp.ok || !body?.ok) {
          throw new Error(body?.error || '更新原生桌面固定状态失败');
        }
        if (Array.isArray(body.apps)) {
          setWebApps(body.apps);
        } else {
          void fetchWebApps();
        }
        showToast(
          !card.pinned
            ? `已固定「${card.name}」到小米原生桌面`
            : `已取消「${card.name}」原生桌面固定`,
        );
      } catch (err) {
        showToast(err instanceof Error ? err.message : '更新原生桌面固定状态失败');
      } finally {
        setBusyWebAppKey(null);
      }
    },
    [buildAuthedHeaders, clearAuthSession, fetchWebApps, hubUrl, showToast],
  );

  const handleDeleteWebApp = useCallback(
    async (card: WebAppCardItem): Promise<boolean> => {
      setBusyWebAppKey(card.key);
      try {
        const resp = await fetch(hubUrl('api/web-apps/delete'), {
          method: 'POST',
          credentials: 'same-origin',
          headers: buildAuthedHeaders(true, true),
          body: JSON.stringify({ key: card.key }),
        });
        const body = (await resp.json().catch(() => null)) as {
          ok?: boolean;
          apps?: WebAppCardItem[];
          error?: string;
        } | null;
        if (resp.status === 401) {
          const authMsg = body?.error || '登录会话已失效，请重新验证管理员身份';
          clearAuthSession(authMsg);
          showToast(authMsg);
          return false;
        }
        if (!resp.ok || !body?.ok) {
          throw new Error(body?.error || '删除自定义 Web 应用卡片失败');
        }
        if (Array.isArray(body.apps)) {
          setWebApps(body.apps);
        } else {
          void fetchWebApps();
        }
        showToast(`已移除「${card.name}」卡片，宿主机 Docker 容器与数据保持不变`);
        return true;
      } catch (err) {
        showToast(err instanceof Error ? err.message : '删除自定义 Web 应用卡片失败');
        return false;
      } finally {
        setBusyWebAppKey(null);
      }
    },
    [buildAuthedHeaders, clearAuthSession, fetchWebApps, hubUrl, showToast],
  );

  const handleCheckAllUpdates = useCallback(async () => {
    if (checkingUpdatesAll) {
      return;
    }
    setCheckingUpdatesAll(true);
    try {
      const resp = await fetch(hubUrl('api/updates/check'), {
        method: 'POST',
        credentials: 'same-origin',
        headers: buildAuthedHeaders(true, true),
        body: JSON.stringify({ scope: 'all' }),
      });
      const body = (await resp.json().catch(() => null)) as Record<string, unknown> | null;
      if (resp.status === 401) {
        clearAuthSession(typeof body?.error === 'string' ? body.error : '登录会话已失效，请重新登录。');
        return;
      }
      if (!resp.ok || !body?.ok) {
        showToast(typeof body?.error === 'string' ? body.error : '检查更新失败，请稍后重试');
        return;
      }
      const snap = ingestUpdateSnapshot(body);
      prevUpdatesCheckingRef.current = Boolean(snap?.checking);
      void fetchCatalog('background');
      if (snap) {
        showToast(snap.badgeCount > 0 ? `发现 ${snap.badgeCount} 项可用更新` : '已完成更新检查');
      }
    } catch {
      showToast('检查更新失败，请检查网络连接');
    } finally {
      setCheckingUpdatesAll(false);
    }
  }, [buildAuthedHeaders, checkingUpdatesAll, clearAuthSession, fetchCatalog, hubUrl, ingestUpdateSnapshot, showToast]);

  const executeSingleUpdateCheck = useCallback(async (targetKey: string, clearPermanentIgnore = false) => {
    setCheckingTargetKey(targetKey);
    showToast('已发起更新检查');
    try {
      const resp = await fetch(hubUrl('api/updates/check'), {
        method: 'POST',
        credentials: 'same-origin',
        headers: buildAuthedHeaders(true, true),
        body: JSON.stringify({
          target: targetKey,
          ...(clearPermanentIgnore ? { clearPermanentIgnore: true } : {}),
        }),
      });
      const body = (await resp.json().catch(() => null)) as Record<string, unknown> | null;
      if (resp.status === 401) {
        clearAuthSession(typeof body?.error === 'string' ? body.error : '登录会话已失效，请重新登录。');
        return;
      }
      if (!resp.ok || !body?.ok) {
        showToast(typeof body?.error === 'string' ? body.error : '检查更新失败，请稍后重试');
        return;
      }
      ingestUpdateSnapshot(body);
      void fetchCatalog('background');
      if (body.checkOutcome && typeof body.checkOutcome === 'object') {
        showToast(formatSingleCheckToast(body.checkOutcome as SingleCheckOutcome));
      }
    } catch {
      showToast('检查更新失败，请检查网络连接');
    } finally {
      setCheckingTargetKey(null);
    }
  }, [buildAuthedHeaders, clearAuthSession, fetchCatalog, hubUrl, ingestUpdateSnapshot, showToast]);

  const requestSingleUpdateCheck = useCallback((
    targetKey: string,
    targetName: string,
    ignoreMode: 'version' | 'all' | null | undefined,
    triggerElementId: string,
  ) => {
    if (ignoreMode === 'all') {
      setConfirmCheckIgnored({
        targetKey,
        targetName,
        isHub: targetKey === 'hub',
        triggerElementId,
      });
      return;
    }
    void executeSingleUpdateCheck(targetKey, false);
  }, [executeSingleUpdateCheck]);

  const handleSetUpdateIgnore = useCallback(async (
    targetKey: string,
    mode: UpdateIgnoreMode,
    version?: string,
  ) => {
    setIgnoringTargetKey(targetKey);
    try {
      const resp = await fetch(hubUrl('api/updates/ignore'), {
        method: 'POST',
        credentials: 'same-origin',
        headers: buildAuthedHeaders(true, true),
        body: JSON.stringify({
          target: targetKey,
          mode,
          ...(mode === 'version' && version ? { version } : {}),
        }),
      });
      const body = (await resp.json().catch(() => null)) as Record<string, unknown> | null;
      if (resp.status === 401) {
        clearAuthSession(typeof body?.error === 'string' ? body.error : '登录会话已失效，请重新登录。');
        return;
      }
      if (!resp.ok || !body?.ok) {
        showToast(typeof body?.error === 'string' ? body.error : '更新忽略设置失败');
        return;
      }
      ingestUpdateSnapshot(body);
      void fetchCatalog('background');
      if (mode === 'none') {
        showToast('已取消忽略更新');
      } else if (mode === 'all') {
        showToast('已永久忽略更新');
      } else {
        showToast(version ? `已忽略版本 ${version}` : '已忽略此版本');
      }
    } catch {
      showToast('保存忽略设置失败，请稍后重试');
    } finally {
      setIgnoringTargetKey(null);
    }
  }, [buildAuthedHeaders, clearAuthSession, fetchCatalog, hubUrl, ingestUpdateSnapshot, showToast]);

  const handleStartBatchUpdate = useCallback(async (targets: string[]) => {
    if (targets.length === 0 || batchUpdateBusy) {
      return;
    }
    setBatchUpdateBusy(true);
    try {
      const resp = await fetch(hubUrl('api/updates/batch/start'), {
        method: 'POST',
        credentials: 'same-origin',
        headers: buildAuthedHeaders(true, true),
        body: JSON.stringify({ targets }),
      });
      const body = (await resp.json().catch(() => null)) as Record<string, unknown> | null;
      if (resp.status === 401) {
        clearAuthSession(typeof body?.error === 'string' ? body.error : '登录会话已失效，请重新登录。');
        return;
      }
      if (!resp.ok || !body?.ok) {
        if (targets.includes('hub') && isHubDisconnectError(resp.status, body)) {
          prevBatchStatusRef.current = 'waiting_hub_restart';
          setReconnectingHub(true);
          return;
        }
        showToast(typeof body?.error === 'string' ? body.error : '无法启动批量更新');
        if (targets.includes('hub')) {
          void fetchUpdates();
          void refreshNotifications();
        }
        return;
      }
      const snap = ingestUpdateSnapshot(body);
      focusBatchCheckSeqRef.current += 1;
      setUpdateCenterFocusBatchId(null);
      setUpdateCenterFocusState('idle');
      prevBatchStatusRef.current = snap?.batch?.status ?? null;
      void refreshNotifications();
      showToast(targets.includes('hub') ? '已启动批量更新，Hub 重启后将自动续跑' : `已开始批量更新（共 ${targets.length} 项）`);
    } catch {
      if (targets.includes('hub')) {
        prevBatchStatusRef.current = 'waiting_hub_restart';
        setReconnectingHub(true);
      } else {
        showToast('启动批量更新失败，请检查网络连接');
      }
    } finally {
      setBatchUpdateBusy(false);
    }
  }, [batchUpdateBusy, buildAuthedHeaders, clearAuthSession, fetchUpdates, hubUrl, ingestUpdateSnapshot, refreshNotifications, showToast]);

  const handleCancelBatchUpdate = useCallback(async () => {
    if (batchUpdateBusy) {
      return;
    }
    setBatchUpdateBusy(true);
    try {
      const resp = await fetch(hubUrl('api/updates/batch/cancel'), {
        method: 'POST',
        credentials: 'same-origin',
        headers: buildAuthedHeaders(true, true),
        body: JSON.stringify({}),
      });
      const body = (await resp.json().catch(() => null)) as Record<string, unknown> | null;
      if (resp.status === 401) {
        clearAuthSession(typeof body?.error === 'string' ? body.error : '登录会话已失效，请重新登录。');
        return;
      }
      if (!resp.ok || !body?.ok) {
        showToast(typeof body?.error === 'string' ? body.error : '取消批量更新失败');
        return;
      }
      const snap = ingestUpdateSnapshot(body);
      prevBatchStatusRef.current = snap?.batch?.status ?? null;
      void refreshNotifications();
      showToast('已请求取消剩余批量更新');
    } catch {
      showToast('取消批量更新失败，请稍后重试');
    } finally {
      setBatchUpdateBusy(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing HubStoreScreen batch-update callback deps; defer semantic review to dedicated follow-up.
  }, [batchUpdateBusy, buildAuthedHeaders, clearAuthSession, fetchUpdates, hubUrl, ingestUpdateSnapshot, refreshNotifications, showToast]);

  const handleUpdateAutoConfig = useCallback(async (patch: Partial<AutoUpdateConfig>) => {
    if (autoUpdateSaving) {
      return;
    }
    setAutoUpdateSaving(true);
    setAutoUpdateError('');
    try {
      const resp = await fetch(hubUrl('api/hub-update/auto'), {
        method: 'POST',
        credentials: 'same-origin',
        headers: buildAuthedHeaders(true, true),
        body: JSON.stringify(patch),
      });
      const body = (await resp.json().catch(() => null)) as Record<string, unknown> | null;
      if (resp.status === 401) {
        clearAuthSession(typeof body?.error === 'string' ? body.error : '登录会话已失效，请重新登录。');
        return;
      }
      if (!resp.ok || !body?.ok) {
        throw new Error(typeof body?.error === 'string' ? body.error : '保存自动更新设置失败');
      }
      const nextAuto = extractAutoUpdateStatusPayload(body);
      if (!nextAuto) {
        throw new Error('自动更新设置返回格式异常');
      }
      updatesSeqRef.current += 1;
      setUpdateSnapshot((prev) => (prev ? { ...prev, auto: nextAuto } : prev));
    } catch (err) {
      setAutoUpdateError(err instanceof Error ? err.message : '保存自动更新设置失败');
    } finally {
      setAutoUpdateSaving(false);
    }
  }, [autoUpdateSaving, buildAuthedHeaders, clearAuthSession, hubUrl]);

  const handleRequestUninstall = useCallback((pkg: CatalogPackage, triggerId: string) => {
    setUninstallCleanMode('none');
    setModalState((prev) =>
      pushModal(prev, {
        id: `uninstall-${pkg.id}`,
        title: `卸载「${pkg.name}」？`,
        triggerElementId: triggerId,
        payload: { kind: 'uninstall', pkg },
      }),
    );
  }, []);

  const handleRequestCleanData = useCallback(
    (pkg: CatalogPackage, triggerId: string) => {
      const opts = getResidualCleanOptions(pkg.id, pkg.residualData, resolveIsExternalPlugin(pkg));
      setResidualCleanMode(opts[0]?.mode ?? 'config');
      setModalState((prev) =>
        pushModal(prev, {
          id: `clean-data-${pkg.id}`,
          title: `清理「${pkg.name}」的残留数据？`,
          triggerElementId: triggerId,
          payload: { kind: 'clean-data', pkg },
        }),
      );
    },
    [resolveIsExternalPlugin],
  );

  const cancelDownload = async (operationId: string) => {
    try {
      const response = await fetch(hubUrl('api/install/cancel'), {
        method: 'POST',
        credentials: 'same-origin',
        headers: buildAuthedHeaders(true, true),
        body: JSON.stringify({ operationId }),
      });
      const result = await response.json();
      if (response.status === 401) clearAuthSession(result.error);
      if (!response.ok || !result.ok) throw new Error(result.error || '取消安装失败');
      void refreshNotifications();
    } catch (err) {
      showToast(err instanceof Error ? err.message : '取消安装失败');
    }
  };

  const handlePopTopModal = useCallback(() => {
    pluginInfoRequest.current?.abort();
    diagnosticsAbortRef.current?.abort();
    diagnosticsAbortRef.current = null;
    setUninstallCleanMode('none');
    setStorageExpanded(false);
    setModalState((prev) => popTopModal(prev));
  }, []);

  const loadDiagnosticsSnapshot = useCallback(
    async (query: DiagnosticsQuery) => {
      diagnosticsAbortRef.current?.abort();
      const controller = new AbortController();
      diagnosticsAbortRef.current = controller;
      setDiagnosticsLoading(true);
      setDiagnosticsSnapshot(null);
      setDiagnosticsError(null);
      setDiagnosticsDownloadNotice(null);
      if (query.scope === 'plugins' && query.pluginIds.length === 0) {
        diagnosticsAbortRef.current = null;
        setDiagnosticsLoading(false);
        return;
      }
      try {
        const { buildScopedDiagnosticsEndpoint, serializeScopedDiagnosticsSnapshot } = await import(
          './lib/diagnosticsClient'
        );
        if (controller.signal.aborted) {
          return;
        }
        const resp = await fetch(hubUrl(buildScopedDiagnosticsEndpoint(query)), {
          cache: 'no-store',
          credentials: 'same-origin',
          headers: buildAuthedHeaders(false, false),
          signal: controller.signal,
        });
        if (controller.signal.aborted) {
          return;
        }
        const body = (await resp.json().catch(() => null)) as ScopedDiagnosticsApiResponse | null;
        if (controller.signal.aborted) {
          return;
        }
        if (resp.status === 401) {
          const authMsg = body?.error || '登录会话已失效，请重新验证管理员身份';
          clearAuthSession(authMsg);
          setDiagnosticsError(authMsg);
          return;
        }
        if (!resp.ok || !body?.ok || !body.diagnostics) {
          throw new Error(body?.error || '生成诊断快照失败');
        }
        setDiagnosticsSnapshot(
          serializeScopedDiagnosticsSnapshot(body.diagnostics, query, body.filename, body.downloadBridge),
        );
      } catch (err) {
        if (controller.signal.aborted) {
          return;
        }
        setDiagnosticsError(err instanceof Error ? err.message : '生成诊断快照失败');
      } finally {
        if (diagnosticsAbortRef.current === controller) {
          diagnosticsAbortRef.current = null;
          setDiagnosticsLoading(false);
        }
      }
    },
    [buildAuthedHeaders, clearAuthSession, hubUrl],
  );

  const handleOpenDiagnostics = useCallback(
    (triggerId: string, pkg?: CatalogPackage) => {
      const query = createInitialDiagnosticsQuery(pkg?.id);
      setDiagnosticsQuery(query);
      setDiagnosticsSnapshot(null);
      setDiagnosticsError(null);
      setDiagnosticsDownloadNotice(null);
      setModalState((prev) =>
        pushModal(prev, {
          id: 'hub-diagnostics',
          title: '日志与诊断',
          triggerElementId: triggerId,
          payload: { kind: 'diagnostics' },
        }),
      );
      void loadDiagnosticsSnapshot(query);
    },
    [loadDiagnosticsSnapshot],
  );

  const changeDiagnosticsQuery = useCallback((query: DiagnosticsQuery, generate = true) => {
    setDiagnosticsQuery(query);
    if (generate) void loadDiagnosticsSnapshot(query);
    else {
      diagnosticsAbortRef.current?.abort();
      diagnosticsAbortRef.current = null;
      setDiagnosticsLoading(false);
      setDiagnosticsSnapshot(null);
      setDiagnosticsError(null);
      setDiagnosticsDownloadNotice(null);
    }
  }, [loadDiagnosticsSnapshot]);

  const requestLogSettings = useCallback(async (settings?: LogSettings): Promise<LogSettingsResponse> => {
    const resp = await fetch(hubUrl('api/log-settings'), {
      method: settings ? 'POST' : 'GET', cache: 'no-store', credentials: 'same-origin',
      headers: buildAuthedHeaders(Boolean(settings), Boolean(settings)),
      ...(settings ? { body: JSON.stringify(settings) } : {}),
    });
    const body = await resp.json().catch(() => null);
    if (resp.status === 401) clearAuthSession(body?.error);
    if (!resp.ok || !body?.ok || !body.settings || !body.limits || !body.defaults) {
      throw new Error(body?.error || '无法读取或保存日志设置');
    }
    return body;
  }, [buildAuthedHeaders, clearAuthSession, hubUrl]);

  const handleCopyDiagnostics = useCallback(async () => {
    if (!diagnosticsSnapshot) {
      return;
    }
    const copied = await copyTextToClipboard(diagnosticsSnapshot.text);
    if (copied) {
      showToast('已复制当前页诊断内容至剪贴板');
    } else {
      showToast('当前环境不支持直接写入剪贴板，请全选文本复制或点击下载文件');
    }
  }, [diagnosticsSnapshot, showToast]);

  const handleDownloadDiagnostics = useCallback(async () => {
    if (!diagnosticsSnapshot || diagnosticsDownloading) {
      return;
    }
    const filename = diagnosticsSnapshot.filename;
    const query = diagnosticsSnapshot.query;
    const notifId = `hub:diagnostics:${Date.now().toString(36)}`;
    const notifTitle = '导出诊断 ZIP';
    setDiagnosticsDownloading(true);
    setDiagnosticsDownloadNotice(null);
    showToast('开始导出诊断 ZIP');
    void notificationCenter.publish({
      id: notifId,
      title: notifTitle,
      status: 'running',
      stage: '正在打包并传输诊断快照',
      progressMode: 'indeterminate',
      testId: 'hub-diagnostics-notification-card',
      leaseMs: 90_000,
    });
    try {
      const [
        { dispatchNasDownload },
        { DIAGNOSTICS_PREPARE_DOWNLOAD_ENDPOINT, buildScopedDiagnosticsEndpoint, diagnosticsExportOptions },
      ] = await Promise.all([import('./lib/nasDownload'), import('./lib/diagnosticsClient')]);
      const assetBase = readMicroAppPublicPath() || undefined;
      const dispatched = await dispatchNasDownload({
        filename,
        // Fetch through the logged-in page. Chromium's download manager can
        // reject a self-signed LAN certificate even when the page can use it.
        prepareBrowserFile: async () => {
          const resp = await fetch(hubUrl(buildScopedDiagnosticsEndpoint(query, true)), {
            credentials: 'same-origin', cache: 'no-store', headers: buildAuthedHeaders(),
          });
          if (!resp.ok) {
            const body = await resp.json().catch(() => null);
            const message = body?.error || `下载诊断 ZIP 失败（HTTP ${resp.status}）`;
            if (resp.status === 401) clearAuthSession(message);
            throw new Error(message);
          }
          if (resp.headers.get('Content-Type')?.split(';')[0].trim().toLowerCase() !== 'application/zip') {
            throw new Error('服务器未返回诊断 ZIP 文件，请刷新面板后重试。');
          }
          // The export is a new snapshot, not the one named by the preview.
          const name = /^attachment;\s*filename="([a-z0-9][a-z0-9._-]*\.zip)"$/i
            .exec(resp.headers.get('Content-Disposition') || '')?.[1];
          return { blob: await resp.blob(), filename: name || filename };
        },
        capabilities: diagnosticsSnapshot.downloadBridge,
        ctx: { basePath: hubPrefix, assetBase },
        clientUnavailableHint: '请复制当前页，或使用独立局域网浏览器下载诊断 ZIP 文件。',
        prepareNativeFile: async () => {
          const resp = await fetch(hubUrl(DIAGNOSTICS_PREPARE_DOWNLOAD_ENDPOINT), {
            method: 'POST',
            cache: 'no-store',
            credentials: 'same-origin',
            headers: buildAuthedHeaders(true, true),
            body: JSON.stringify(diagnosticsExportOptions(query)),
          });
          const body = (await resp.json().catch(() => null)) as
            | (NasPreparedNativeFile & { ok?: boolean; error?: string })
            | null;
          if (resp.status === 401) {
            const authMsg = body?.error || '登录会话已失效，请重新验证管理员身份';
            clearAuthSession(authMsg);
            throw new Error(authMsg);
          }
          if (!resp.ok || !body?.ok || !body.fileServicePath) {
            throw new Error(body?.error || '准备完整诊断导出文件失败');
          }
          return body;
        },
      });
      const resultText = dispatched.message || dispatched.error || '下载诊断文件失败';
      setDiagnosticsDownloadNotice({
        tone: dispatched.ok ? 'info' : 'error',
        text: resultText,
      });
      if (dispatched.ok) {
        void notificationCenter.publish({
          id: notifId,
          title: notifTitle,
          status: 'succeeded',
          stage: '已发起下载',
          detail: resultText,
          testId: 'hub-diagnostics-notification-card',
        });
        showToast(resultText);
      } else {
        void notificationCenter.publish({
          id: notifId,
          title: notifTitle,
          status: 'failed',
          stage: '导出失败',
          error: resultText,
          testId: 'hub-diagnostics-notification-card',
        });
        showToast(resultText);
      }
    } catch (err) {
      const errMsg = err instanceof Error ? err.message : '下载诊断文件失败';
      setDiagnosticsDownloadNotice({ tone: 'error', text: errMsg });
      void notificationCenter.publish({
        id: notifId,
        title: notifTitle,
        status: 'failed',
        stage: '导出失败',
        error: errMsg,
        testId: 'hub-diagnostics-notification-card',
      });
      showToast(errMsg);
    } finally {
      setDiagnosticsDownloading(false);
    }
  }, [
    buildAuthedHeaders,
    clearAuthSession,
    diagnosticsDownloading,
    diagnosticsSnapshot,
    hubPrefix,
    hubUrl,
    notificationCenter,
    showToast,
  ]);

  const categoryOptions: SegmentedOption[] = useMemo(() => {
    const allOption: SegmentedOption = {
      id: 'all',
      label: '全部',
      count: catalog.packages.length,
    };
    const catOptions = (catalog.categories || []).map((cat) => ({
      id: cat.id,
      label: cat.label,
      count: catalog.packages.filter((p) => p.category === cat.id).length,
    }));
    return [allOption, ...catOptions];
  }, [catalog.categories, catalog.packages]);

  const entryMissingCount = useMemo(
    () => catalog.packages.filter((p) => p.status === 'entry_missing').length,
    [catalog.packages],
  );

  const statusOptions: SegmentedOption[] = useMemo(() => {
    const items: SegmentedOption[] = [
      {
        id: 'all',
        label: '全部状态',
        count: catalog.packages.length,
        testId: 'market-status-all',
      },
      {
        id: 'installed',
        label: '已安装',
        count: catalog.packages.filter((p) => matchesCatalogStatusFilter(p.status, 'installed')).length,
        testId: 'market-status-installed',
      },
      {
        id: 'not_installed',
        label: '未安装',
        count: catalog.packages.filter((p) => matchesCatalogStatusFilter(p.status, 'not_installed')).length,
        testId: 'market-status-not-installed',
      },
      {
        id: 'updatable',
        label: '可更新',
        count: catalog.packages.filter((p) => matchesCatalogStatusFilter(p.status, 'updatable')).length,
        testId: 'market-status-updatable',
      },
    ];
    if (entryMissingCount > 0) {
      items.push({
        id: 'entry_missing',
        label: '部署异常',
        count: entryMissingCount,
        testId: 'market-status-entry-missing',
      });
    }
    return items;
  }, [catalog.packages, entryMissingCount]);

  useEffect(() => {
    if (statusFilter === 'entry_missing' && entryMissingCount === 0) {
      setStatusFilter('all');
    }
  }, [entryMissingCount, statusFilter]);

  const distinctCatalogSources = useMemo(() => {
    const seen = new Map<string, string>();
    for (const pkg of catalog.packages) {
      const id = (pkg.sourceId || '').trim();
      if (!id || seen.has(id)) {
        continue;
      }
      seen.set(id, (pkg.sourceName || '').trim() || id);
    }
    return Array.from(seen.entries()).map(([value, label]) => ({ value, label }));
  }, [catalog.packages]);

  const sourcePickerOptions: AdaptivePickerOption<string>[] = useMemo(() => {
    if (distinctCatalogSources.length <= 1) {
      return [];
    }
    return [{ value: 'all', label: '全部来源' }, ...distinctCatalogSources];
  }, [distinctCatalogSources]);

  useEffect(() => {
    if (
      sourceFilter !== 'all' &&
      (distinctCatalogSources.length <= 1 ||
        !distinctCatalogSources.some((source) => source.value === sourceFilter))
    ) {
      setSourceFilter('all');
    }
  }, [distinctCatalogSources, sourceFilter]);

  const sortPickerOptions: readonly AdaptivePickerOption<CatalogSortBy>[] = useMemo(
    () => [
      { value: 'default', label: '默认排序' },
      { value: 'name', label: '按名称排序' },
      { value: 'status', label: '按状态优先' },
      { value: 'installed_at', label: '按安装时间' },
    ],
    [],
  );

  const filteredPackages = useMemo(
    () =>
      filterCatalogPackages(catalog.packages, activeCategory, searchQuery, {
        statusFilter,
        sourceFilter,
        sortBy,
      }),
    [catalog.packages, activeCategory, searchQuery, statusFilter, sourceFilter, sortBy],
  );

  const filteredWebApps = useMemo(
    () => filterWebAppCards(webApps, searchQuery),
    [webApps, searchQuery],
  );

  const hasActiveSearch = searchQuery.trim().length > 0;
  const marketEmptyDisplayState = resolveMarketEmptyDisplayState({
    catalogLoading: loading,
    webAppsLoading,
    filteredPluginCount: filteredPackages.length,
    filteredWebAppCount: filteredWebApps.length,
    hasActiveSearch,
  });

  const activeSecondaryFilterCount =
    (statusFilter !== 'all' ? 1 : 0) +
    (sourceFilter !== 'all' ? 1 : 0) +
    (sortBy !== 'default' ? 1 : 0);

  const hasActiveMarketFilters =
    activeCategory !== 'all' ||
    statusFilter !== 'all' ||
    sourceFilter !== 'all' ||
    hasActiveSearch;

  const activeCategoryLabel = useMemo(
    () => categoryOptions.find((opt) => opt.id === activeCategory)?.label,
    [activeCategory, categoryOptions],
  );

  const marketStatusMessage = useMemo(
    () =>
      marketStatusArmed
        ? formatMarketLiveStatusMessage({
            marketVisible,
            loading,
            errorMessage,
            hasActiveSearch,
            filteredPluginCount: filteredPackages.length,
            filteredWebAppCount: filteredWebApps.length,
            totalWebAppCount: webApps.length,
            webAppsLoading,
            activeCategoryLabel,
          })
        : '',
    [
      marketStatusArmed,
      marketVisible,
      loading,
      errorMessage,
      hasActiveSearch,
      filteredPackages.length,
      filteredWebApps.length,
      webApps.length,
      webAppsLoading,
      activeCategoryLabel,
    ],
  );

  const marketStatusAnnouncement = useDebouncedStatusAnnouncement(marketStatusMessage, {
    delayMs: marketStatusDelayMs,
    announceKey: marketRefreshAnnounceKey,
  });

  const resetMarketFilters = useCallback(() => {
    setMarketStatusDelayMs(0);
    setMarketStatusArmed(true);
    setActiveCategory('all');
    setStatusFilter('all');
    setSourceFilter('all');
    setSortBy('default');
    setSearchQuery('');
  }, []);

  const installedCount = useMemo(
    () => catalog.packages.filter((p) => Boolean(p.installedVersion)).length,
    [catalog.packages],
  );

  const activeHubOps = useMemo(
    () => hubOperations.filter((op) => isOperationActive(op)),
    [hubOperations],
  );
  const hasActiveHostLifecycleOp = useMemo(
    () =>
      activeHubOps.some(
        (op) =>
          op.kind !== 'plugin_clear_cache' &&
          op.kind !== 'plugin_start' &&
          op.kind !== 'plugin_stop' &&
          op.kind !== 'plugin_restart',
      ) ||
      isBatchActive(updateSnapshot?.batch) ||
      reconnectingHub,
    [activeHubOps, reconnectingHub, updateSnapshot?.batch],
  );

  const resolveEffectiveBusyAction = useCallback(
    (pkgId: string): PluginCardBusyAction => {
      if (busyByPluginId[pkgId]) {
        return busyByPluginId[pkgId];
      }
      const active = activeHubOps.find((op) => op.target === pkgId);
      if (!active) {
        return null;
      }
      if (active.kind === 'plugin_install') return 'install';
      if (active.kind === 'plugin_uninstall') return 'uninstall';
      if (active.kind === 'plugin_clean_data') return 'clean_data';
      if (active.kind === 'plugin_projection') return 'projection';
      if (active.kind === 'plugin_clear_cache') return 'cache';
      if (active.kind === 'plugin_start') return 'start';
      if (active.kind === 'plugin_stop') return 'stop';
      if (active.kind === 'plugin_restart') return 'restart';
      return null;
    },
    [activeHubOps, busyByPluginId],
  );

  const topModalEntry = modalState.stack[modalState.stack.length - 1];
  const topModalPayload = topModalEntry?.payload;
  useEffect(() => {
    pluginInfoOpenIdRef.current = topModalPayload?.kind === 'info' ? topModalPayload.pkg.id : null;
  }, [topModalPayload]);
  const isModalBusy = Boolean(
    (topModalPayload && 'pkg' in topModalPayload && busyByPluginId[topModalPayload.pkg.id]) ||
      (topModalPayload?.kind === 'diagnostics' && (diagnosticsLoading || diagnosticsDownloading)),
  );

  const shellContent = (
    <>
      <SkipLink />
      {/* Sticky Top Bar */}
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
                  onClick={() => {
                    pendingManualRefreshAnnounceRef.current = true;
                    void fetchCatalog('refresh');
                    void fetchWebApps();
                    void fetchUpdates();
                    void fetchAuthSecurity();
                  }}
                >
                  <HyperGlassIcon
                    name={refreshing ? 'spinner' : 'refresh'}
                    size={15}
                    className={refreshing ? 'hg-spin' : ''}
                  />
                  <span className="hg-refresh-text">{refreshing ? '正在刷新…' : '刷新状态'}</span>
                </button>
              )}

              {marketVisible && (() => {
                const ucBadgeCount = updateSnapshot?.badgeCount ?? 0;
                const ucBadgeText = ucBadgeCount > 99 ? '99+' : ucBadgeCount > 0 ? String(ucBadgeCount) : '';
                const ucActive = isBatchActive(updateSnapshot?.batch) || reconnectingHub;
                return (
                  <button
                    id="updateCenterBtn"
                    data-testid="hg-update-center-btn"
                    type="button"
                    className={`hg-btn hg-btn-glass hg-btn-topbar-compact hg-notif-bell-btn hg-update-center-btn${
                      ucActive ? ' is-active' : ''
                    }`}
                    aria-haspopup="dialog"
                    aria-expanded={updateCenterOpen}
                    onClick={() => {
                      focusBatchCheckSeqRef.current += 1;
                      setUpdateCenterFocusBatchId(null);
                      setUpdateCenterFocusState('idle');
                      setUpdateCenterOpen(true);
                      void fetchUpdates();
                    }}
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
                );
              })()}

              {marketVisible && (
                <NotificationBell
                  onOpenUpdateCenter={(batchId) => {
                    const normalizedBatchId = batchId?.trim() || null;
                    const checkSeq = ++focusBatchCheckSeqRef.current;
                    setUpdateCenterFocusBatchId(normalizedBatchId);
                    setUpdateCenterOpen(true);
                    if (normalizedBatchId) {
                      setUpdateCenterFocusState('checking');
                      void fetchUpdates().then((snap) => {
                        if (focusBatchCheckSeqRef.current === checkSeq) {
                          setUpdateCenterFocusState(snap ? 'verified' : 'unverified');
                        }
                      });
                    } else {
                      setUpdateCenterFocusState('idle');
                      void fetchUpdates();
                    }
                  }}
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
                  aria-controls={hubMenuOpen ? "hubMoreMenuBtn-menu" : undefined}
                >
                  <HyperGlassIcon name="menu-lines" size={18} />
                </button>

                {hubMenuOpen && (
                  <div
                    className="hg-topbar-menu-popover"
                    role="menu"
                    id={"hubMoreMenuBtn-menu"}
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
                            handleOpenAddWebApp('hubMoreMenuBtn');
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
                          onClick={() => { hubMenuKeys.close(); setCustomInstallOpen(true); }}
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
                            handleOpenDiagnostics('hubMoreMenuBtn');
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
                            setAboutOpen(true);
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
                          setAuthError(null);
                          setView('reset');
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
                              void handleLanLogout();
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
                      onClick={() => {
                        setAuthError(null);
                        setView('reset');
                      }}
                      data-testid="hub-auth-security-reset-btn"
                    >
                      立即重置密码
                    </button>
                  ) : null}
                  <button
                    type="button"
                    className="hg-btn"
                    disabled={authSecurityChecking}
                    onClick={() => void fetchAuthSecurity({ manual: true })}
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
          <ViewLoadBoundary
            key={view}
            mode="inline"
            title={view === 'login' ? '局域网登录' : '重置密码'}
            loadingText="正在加载验证界面…"
            onClose={
              view === 'reset'
                ? () => {
                    setAuthError(null);
                    setView('market');
                  }
                : undefined
            }
          >
            <LanPasswordPage
              key={view}
              view={view}
              busy={authBusy}
              error={authError}
              onSubmit={view === 'login' ? handleLanLogin : handlePasswordReset}
              onCancel={() => { setAuthError(null); setView('market'); }}
            />
          </ViewLoadBoundary>
        ) : (
          <>
            {/* Filter & Search Toolbar */}
            {marketVisible && (
              <div className="hg-toolbar-row">
                <SegmentedControl
                  options={categoryOptions}
                  value={activeCategory}
                  onChange={(nextCategory) => {
                    setMarketStatusDelayMs(0);
                    setMarketStatusArmed(true);
                    setActiveCategory(nextCategory);
                  }}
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
                      onChange={(e) => {
                        setMarketStatusDelayMs(DEFAULT_STATUS_DEBOUNCE_MS);
                        setMarketStatusArmed(true);
                        setSearchQuery(e.target.value);
                      }}
                    />
                    {searchQuery && (
                      <button
                        type="button"
                        className="hg-search-clear"
                        aria-label="清除搜索关键词"
                        onClick={() => {
                          setMarketStatusDelayMs(0);
                          setMarketStatusArmed(true);
                          setSearchQuery('');
                        }}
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
                    onClick={() => setMobileFiltersOpen((prev) => !prev)}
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
                    onChange={(nextId) => {
                      setMarketStatusDelayMs(0);
                      setMarketStatusArmed(true);
                      setStatusFilter(nextId as CatalogStatusFilter);
                    }}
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
                        onChange={(nextSource) => {
                          setMarketStatusDelayMs(0);
                          setMarketStatusArmed(true);
                          setSourceFilter(nextSource);
                        }}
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
                      onChange={(nextSort) => {
                        setMarketStatusDelayMs(0);
                        setMarketStatusArmed(true);
                        setSortBy(nextSort);
                      }}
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
                  onClick={() => void fetchCatalog()}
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
                      onClick={resetMarketFilters}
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
                        installOperation={activeHubOps.find(op => op.target === pkg.id && op.kind === 'plugin_install')}
                        onCancelDownload={cancelDownload}
                        hostLifecycleBusy={hasActiveHostLifecycleOp && effectiveBusy === null}
                        onInstallOrUpdate={(target) => void runPluginMutation('install', target)}
                        onRequestUninstall={handleRequestUninstall}
                        onRequestCleanData={handleRequestCleanData}
                        onControlService={(target, action) => void handleControlPluginService(target, action)}
                        onToggleProjection={(target, nextEnabled) => void handleToggleProjection(target, nextEnabled)}
                        onCheckUpdate={(target, triggerId) =>
                          requestSingleUpdateCheck(
                            `plugin:${target.id}`,
                            target.name,
                            target.ignoreRule?.mode ?? null,
                            triggerId,
                          )
                        }
                        onSetUpdateIgnore={(target, mode) =>
                          void handleSetUpdateIgnore(
                            `plugin:${target.id}`,
                            mode,
                            mode === 'version' ? target.version : undefined,
                          )
                        }
                        onOpenDiagnostics={(target, triggerId) => handleOpenDiagnostics(triggerId, target)}
                        onOpenInfo={(target, triggerId) => void handleOpenPluginInfo(target, triggerId)}
                        onOpenPlugin={(target) => void handleOpenPlugin(target)}
                        onShowSignature={showToast}
                      />
                    );
                  })}
                </div>
              </section>
            )}
            {marketVisible && !loading && (
              <WebAppSection
                apps={filteredWebApps}
                totalCount={webApps.length}
                searchQuery={searchQuery}
                loading={webAppsLoading}
                busyKey={busyWebAppKey}
                hostChannel={hostChannel}
                hubUrl={hubUrl}
                onAddCard={handleOpenAddWebApp}
                onEditCard={handleOpenEditWebApp}
                onTogglePin={handleToggleWebAppPin}
                onDeleteCard={handleDeleteWebApp}
              />
            )}
          </>
        )}
      </main>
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

      {marketVisible && webAppDialogOpen && (
        <ViewLoadBoundary
          modalId={editingWebApp ? `webapp-edit-${editingWebApp.key}` : 'webapp-create-wizard'}
          title={editingWebApp ? '编辑 Web 应用卡片' : '添加 Web 应用卡片'}
          triggerElementId={webAppTriggerId}
          onClose={() => {
            setWebAppDialogOpen(false);
            setEditingWebApp(null);
          }}
        >
          <WebAppCardDialog
            isOpen={webAppDialogOpen}
            editingCard={editingWebApp}
            reservedPorts={webAppReservedPorts}
            triggerElementId={webAppTriggerId}
            hubUrl={hubUrl}
            buildHeaders={buildAuthedHeaders}
            onAuthExpired={clearAuthSession}
            onSaved={(nextApps, saved, wasEdit) => {
              setWebApps(nextApps.length > 0 ? nextApps : [saved]);
              setWebAppDialogOpen(false);
              setEditingWebApp(null);
              showToast(
                wasEdit
                  ? `已更新「${saved.name}」卡片配置`
                  : `已创建「${saved.name}」卡片${saved.pinned ? '并同步原生桌面入口' : ''}`,
              );
              void fetchWebApps();
            }}
            onClose={() => {
              setWebAppDialogOpen(false);
              setEditingWebApp(null);
            }}
          />
        </ViewLoadBoundary>
      )}

      {marketVisible && customInstallOpen && (
        <ViewLoadBoundary
          modalId="custom-install"
          title="自定义安装"
          triggerElementId="hubMoreMenuBtn"
          onClose={() => {
            setCustomInstallOpen(false);
            hubMenuWrapRef.current?.querySelector('button')?.focus();
          }}
        >
          <CustomInstallDialog
            hubUrl={hubUrl}
            buildHeaders={buildAuthedHeaders}
            operations={hubOperations}
            observe={recordIncomingHubOperation}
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
        </ViewLoadBoundary>
      )}
      {marketVisible && updateCenterOpen && (
        <ViewLoadBoundary
          modalId="update-center"
          title="更新中心"
          triggerElementId="updateCenterBtn"
          onClose={() => {
            focusBatchCheckSeqRef.current += 1;
            setUpdateCenterOpen(false);
            setUpdateCenterFocusBatchId(null);
            setUpdateCenterFocusState('idle');
          }}
        >
          <UpdateCenterDialog
            snapshot={updateSnapshot}
            checkingAll={checkingUpdatesAll}
            checkingTargetKey={checkingTargetKey}
            ignoringTargetKey={ignoringTargetKey}
            batchBusy={batchUpdateBusy}
            reconnectingHub={reconnectingHub}
            focusedBatchId={updateCenterFocusBatchId}
            focusedBatchState={updateCenterFocusState}
            onRetryVerifyFocusedBatch={() => {
              if (!updateCenterFocusBatchId) {
                return;
              }
              const checkSeq = ++focusBatchCheckSeqRef.current;
              setUpdateCenterFocusState('checking');
              void fetchUpdates().then((snap) => {
                if (focusBatchCheckSeqRef.current === checkSeq) {
                  setUpdateCenterFocusState(snap ? 'verified' : 'unverified');
                }
              });
            }}
            onClearFocusedBatch={() => {
              if (updateCenterFocusState === 'verified') {
                focusBatchCheckSeqRef.current += 1;
                setUpdateCenterFocusBatchId(null);
                setUpdateCenterFocusState('idle');
                return;
              }
              const checkSeq = ++focusBatchCheckSeqRef.current;
              setUpdateCenterFocusState('checking');
              void fetchUpdates().then((snap) => {
                if (snap) {
                  setUpdateCenterFocusBatchId(null);
                  setUpdateCenterFocusState('idle');
                } else if (focusBatchCheckSeqRef.current === checkSeq) {
                  setUpdateCenterFocusState('unverified');
                }
              });
            }}
            coveredByNestedModal={Boolean(confirmCheckIgnored)}
            iconUrl={safeHubIconUrl}
            onCheckAll={handleCheckAllUpdates}
            onCheckSingle={async (entry: UnifiedUpdateEntry, triggerElementId: string) => {
              requestSingleUpdateCheck(
                entry.item.targetKey,
                entry.item.name,
                entry.item.ignoreRule?.mode ?? null,
                triggerElementId,
              );
            }}
            onSetIgnore={handleSetUpdateIgnore}
            onStartBatch={handleStartBatchUpdate}
            onCancelBatch={handleCancelBatchUpdate}
            onUpdateAutoConfig={handleUpdateAutoConfig}
            autoSaving={autoUpdateSaving}
            autoError={autoUpdateError}
            onClose={() => {
              focusBatchCheckSeqRef.current += 1;
              setUpdateCenterOpen(false);
              setUpdateCenterFocusBatchId(null);
              setUpdateCenterFocusState('idle');
            }}
          />
        </ViewLoadBoundary>
      )}
      {marketVisible && confirmCheckIgnored && (
        <HyperGlassModal
          isOpen
          modalId="confirm-check-ignored"
          nested={updateCenterOpen}
          triggerElementId={confirmCheckIgnored.triggerElementId}
          ariaLabel="确认取消永久忽略并检查更新"
          closeAriaLabel="关闭确认"
          title="确认取消永久忽略并检查更新？"
          onClose={() => setConfirmCheckIgnored(null)}
          footer={
            <>
              <button
                type="button"
                data-autofocus="true"
                className="hg-btn hg-btn-glass"
                onClick={() => setConfirmCheckIgnored(null)}
              >
                取消
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                data-testid="hg-confirm-check-ignored-btn"
                onClick={() => {
                  const targetKey = confirmCheckIgnored.targetKey;
                  setConfirmCheckIgnored(null);
                  void executeSingleUpdateCheck(targetKey, true);
                }}
              >
                确认继续
              </button>
            </>
          }
        >
          <p style={{ margin: 0, color: 'var(--text-primary)', lineHeight: 1.55 }}>
            {confirmCheckIgnored.isHub
              ? '当前 Hub 已配置为永久忽略更新，检查更新将取消这一配置，继续吗？'
              : '当前插件已配置为永久忽略更新，检查更新将取消这一配置，继续吗？'}
          </p>
        </HyperGlassModal>
      )}
      {marketVisible && aboutOpen && (
        <ViewLoadBoundary
          modalId="about-view"
          title="关于插件中心"
          triggerElementId="hubMoreMenuBtn"
          onClose={() => setAboutOpen(false)}
        >
          <HubAboutDialog
            apiUrl={hubUrl('api/hub-update')}
            currentVersion={updateSnapshot?.hub.currentVersion}
            buildHeaders={buildAuthedHeaders}
            onAuthExpired={clearAuthSession}
            onClose={() => setAboutOpen(false)}
          />
        </ViewLoadBoundary>
      )}
      {/* 3-Zone Multi-Layer ModalStack for Uninstall & Plugin Info (§3.3, §7.1) */}
      <ModalStackHost
        stack={modalState.stack}
        lastRestoredTriggerId={modalState.lastRestoredTriggerId}
        onPopTop={handlePopTopModal}
        busy={isModalBusy}
        renderBody={({ entry }) => {
          const payload = entry.payload;
          if (!payload) {
            return null;
          }
          if (payload.kind === 'diagnostics') {
            return (
              <ViewLoadBoundary
                mode="inline"
                title="日志与诊断"
                loadingText="正在加载诊断面板…"
                onClose={handlePopTopModal}
              >
                <DiagnosticsModal
                  query={diagnosticsQuery}
                  packages={catalog.packages}
                  loading={diagnosticsLoading || diagnosticsDownloading}
                  error={diagnosticsError}
                  downloadNotice={diagnosticsDownloadNotice}
                  snapshot={diagnosticsSnapshot}
                  onQueryChange={changeDiagnosticsQuery}
                  requestLogSettings={requestLogSettings}
                  onCopyJson={() => void handleCopyDiagnostics()}
                />
              </ViewLoadBoundary>
            );
          }
          const pkg = payload.pkg;
          if (payload.kind === 'info') {
            if (pluginInfoLoading && !pluginInfoDetail) {
              return (
                <div style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '12px 0' }}>
                  <HyperGlassIcon name="spinner" size={18} className="hg-spin" />
                  <span>正在统计插件元信息与 /data 受管占用…</span>
                </div>
              );
            }
            if (pluginInfoError && !pluginInfoDetail) {
              return (
                <div className="hg-modal-danger-box" role="alert">
                  {pluginInfoError}
                </div>
              );
            }
            const info = pluginInfoDetail;
            if (!info) {
              return null;
            }
            const pluginBusy = resolveEffectiveBusyAction(pkg.id);
            const clearingCache = pluginBusy === 'cache';
            const serviceDesc = describeServiceStatus(info.serviceStatus);
            const normalizedInfoSvc = normalizeServiceStatus(info.serviceStatus);
            const serviceErrorForPkg =
              pluginServiceError && pluginServiceError.pluginId === pkg.id ? pluginServiceError.message : null;
            const st = info.storage;
            return (
              <div className="hg-plugin-info-wrap" data-testid={`hg-plugin-info-modal-${pkg.id}`}>
                <div className="hg-plugin-info-list">
                  <PluginRequirements
                    official={
                      info.status !== 'external' &&
                      (info.signatureStatus === 'official' || (!info.signatureStatus && pkg.sourceId === 'official'))
                    }
                    extension={info.extension || pkg.extension}
                  />
                  <div className="hg-plugin-info-row">
                    <span>插件名称 / ID</span>
                    <strong className="tabular-nums">
                      {info.name}（{info.id}）
                    </strong>
                  </div>
                  <div className="hg-plugin-info-row">
                    {info.marketPackageAvailable === false ? (
                      <><span>{info.installedVersion ? '当前版本' : '记录版本'}</span><strong className="tabular-nums">{info.installedVersion || info.version}</strong></>
                    ) : (
                      <><span>当前版本 / 仓库版本</span><strong className="tabular-nums">{info.installedVersion || '未安装'} / {info.version}</strong></>
                    )}
                  </div>
                  {(info.dataVersion != null || info.storedDataVersion != null) && (
                    <div className="hg-plugin-info-row">
                      <span>数据格式版本</span>
                      <strong className="tabular-nums">
                        {info.dataVersion != null
                          ? `v${info.dataVersion}（兼容 v${info.minDataVersion ?? 1}–v${info.dataVersion}）`
                          : '未声明'}
                        {info.storedDataVersion != null
                          ? ` · 设备留存 v${info.storedDataVersion}`
                          : ''}
                      </strong>
                    </div>
                  )}
                  <div className="hg-plugin-info-row">
                    <span>安装时间</span>
                    <strong className="tabular-nums">{formatInstalledTime(info.installedAt)}</strong>
                  </div>
                  <div className="hg-plugin-info-row">
                    <span>安装来源</span>
                    <strong>{info.installSource}</strong>
                  </div>
                  {info.signerFingerprint && (
                    <div className="hg-plugin-info-row">
                      <span>签名公钥指纹（SHA-256）</span>
                      <code className="hg-info-code">{info.signerFingerprint}</code>
                    </div>
                  )}
                  <div className="hg-plugin-info-row">
                    <span>运行状态 / 端口</span>
                    <strong className="tabular-nums">
                      {serviceDesc ? (
                        <span className={`hg-status-label hg-tone-${serviceDesc.tone}`} data-service-status={serviceDesc.state}>
                          {serviceDesc.label}
                        </span>
                      ) : (
                        <span>{info.serviceStatus}</span>
                      )}
                      {' · '}端口 {info.port}
                    </strong>
                  </div>
                  {info.managed && (
                    <>
                      <div className="hg-plugin-service-controls" data-testid={`hg-modal-service-controls-${pkg.id}`}>
                        <button
                          type="button"
                          className="hg-btn hg-btn-glass hg-btn-sm"
                          data-testid={`hg-modal-service-start-${pkg.id}`}
                          disabled={
                            pluginBusy !== null ||
                            normalizedInfoSvc === 'active' ||
                            normalizedInfoSvc === 'reloading' ||
                            normalizedInfoSvc === 'activating'
                          }
                          onClick={() => void handleControlPluginService(pkg, 'start')}
                        >
                          {pluginBusy === 'start' ? (
                            <>
                              <HyperGlassIcon name="spinner" size={14} className="hg-spin" />
                              <span>启动中…</span>
                            </>
                          ) : (
                            <>
                              <HyperGlassIcon name="play" size={14} />
                              <span>启动</span>
                            </>
                          )}
                        </button>
                        <button
                          type="button"
                          className="hg-btn hg-btn-glass hg-btn-sm"
                          data-testid={`hg-modal-service-stop-${pkg.id}`}
                          disabled={
                            pluginBusy !== null ||
                            normalizedInfoSvc === 'inactive' ||
                            normalizedInfoSvc === 'deactivating'
                          }
                          onClick={() => void handleControlPluginService(pkg, 'stop')}
                        >
                          {pluginBusy === 'stop' ? (
                            <>
                              <HyperGlassIcon name="spinner" size={14} className="hg-spin" />
                              <span>停止中…</span>
                            </>
                          ) : (
                            <>
                              <HyperGlassIcon name="stop-square" size={14} />
                              <span>停止</span>
                            </>
                          )}
                        </button>
                        <button
                          type="button"
                          className="hg-btn hg-btn-glass hg-btn-sm"
                          data-testid={`hg-modal-service-restart-${pkg.id}`}
                          disabled={pluginBusy !== null}
                          onClick={() => void handleControlPluginService(pkg, 'restart')}
                        >
                          {pluginBusy === 'restart' ? (
                            <>
                              <HyperGlassIcon name="spinner" size={14} className="hg-spin" />
                              <span>重启中…</span>
                            </>
                          ) : (
                            <>
                              <HyperGlassIcon name="refresh" size={14} />
                              <span>重启</span>
                            </>
                          )}
                        </button>
                      </div>
                      {serviceErrorForPkg && (
                        <div className="hg-plugin-service-error" role="alert">
                          {serviceErrorForPkg}
                        </div>
                      )}
                    </>
                  )}
                  {info.unixSocket && (
                    <div className="hg-plugin-info-row">
                      <span>Unix Socket</span>
                      <code className="hg-info-code">{info.unixSocket}</code>
                    </div>
                  )}
                  <div className="hg-plugin-info-row">
                    <span>原生入口投影</span>
                    <strong>
                      {info.nativeProjected
                        ? `已固定${info.nativeProjectionKey ? `（${info.nativeProjectionKey}）` : ''}`
                        : info.nativeProjectionAvailable
                          ? '未固定'
                          : '未启用'}
                    </strong>
                  </div>
                  {info.installDir && (
                    <div className="hg-plugin-info-row">
                      <span>安装目录</span>
                      <code className="hg-info-code">{info.installDir}</code>
                    </div>
                  )}
                  {info.dataDirs.length > 0 && (
                    <div className="hg-plugin-info-row">
                      <span>配置与状态目录</span>
                      <code className="hg-info-code">{info.dataDirs.join(', ')}</code>
                    </div>
                  )}
                </div>

                {st && (info.managed || st.dataBytes > 0 || st.managedContainer?.present) ? (
                  <div className="hg-storage-accordion">
                    <button
                      type="button"
                      className="hg-storage-toggle"
                      data-testid={`hg-storage-toggle-${pkg.id}`}
                      aria-expanded={storageExpanded}
                      onClick={() => setStorageExpanded((prev) => !prev)}
                    >
                      <span>
                        <strong>{info.managed ? '存储占用' : '残留数据占用'}</strong>
                        <span className="hg-storage-sub">点击查看明细</span>
                      </span>
                      <span className="hg-storage-total tabular-nums">
                        <strong>{formatStorageBytes(st.totalBytes)}</strong>
                        <HyperGlassIcon
                          name="chevron-down"
                          size={16}
                          className={storageExpanded ? 'hg-chevron-rotated' : ''}
                        />
                      </span>
                    </button>

                    {storageExpanded && (
                      <div className="hg-storage-breakdown">
                        {info.managed && (
                          <div className="hg-storage-item">
                            <div>
                              <strong>插件本体</strong>
                            </div>
                            <span className="tabular-nums">{formatStorageBytes(st.appBytes)}</span>
                          </div>
                        )}
                        <div className="hg-storage-item">
                          <div>
                            <strong>用户数据（配置与状态）</strong>
                          </div>
                          <span className="tabular-nums">{formatStorageBytes(st.dataBytes)}</span>
                        </div>
                        {(info.managed || st.cacheBytes > 0) && (
                          <div className="hg-storage-item">
                            <div>
                              <strong>缓存</strong>
                            </div>
                            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                              <span className="tabular-nums">{formatStorageBytes(st.cacheBytes)}</span>
                              {info.canClearCache && (
                                <button
                                  type="button"
                                  className="hg-btn hg-btn-glass hg-btn-sm"
                                  data-testid={`hg-clear-cache-btn-${pkg.id}`}
                                  disabled={!info.canClearCache || clearingCache || st.cacheBytes <= 0}
                                  onClick={() => void handleClearPluginCache(pkg)}
                                >
                                  {clearingCache ? (
                                    <>
                                      <HyperGlassIcon name="spinner" size={14} className="hg-spin" />
                                      <span>清理中…</span>
                                    </>
                                  ) : (
                                    <>
                                      <HyperGlassIcon name="broom" size={14} />
                                      <span>清理缓存</span>
                                    </>
                                  )}
                                </button>
                              )}
                            </div>
                          </div>
                        )}
                        {st.managedContainer && st.managedContainer.present && (
                          <div className="hg-storage-item">
                            <div>
                              <strong>受管容器（{st.managedContainer.name}）</strong>
                            </div>
                            <span className="tabular-nums">
                              {st.managedContainer.sizeText || '运行中/已创建'}
                            </span>
                          </div>
                        )}
                      </div>
                    )}
                  </div>
                ) : null}

                <div className="hg-modal-info-box" style={{ marginTop: 10, padding: '10px 12px', fontSize: 12.5 }}>
                  {info.externalUserDataNote}
                </div>
              </div>
            );
          }

          if (payload.kind === 'clean-data') {
            const cleanOpts = getResidualCleanOptions(
              pkg.id,
              pkg.residualData,
              resolveIsExternalPlugin(pkg),
            );
            return (
              <div>
                <p style={{ margin: 0, color: 'var(--text-primary)', fontWeight: 500 }}>
                  确认清理已卸载插件「{pkg.name}」留在当前 NAS 上的受管目录吗？
                </p>
                {cleanOpts.length === 0 ? (
                  <div className="hg-modal-info-box" style={{ marginTop: 10, padding: '10px 12px', fontSize: 12.5 }}>
                    未检测到可清理的残留受管目录。
                  </div>
                ) : (
                  <>
                    <div
                      role="radiogroup"
                      aria-label="残留数据清理选项"
                      style={{ display: 'flex', flexDirection: 'column', gap: 6, marginTop: 10 }}
                    >
                      {cleanOpts.map((opt) => {
                        const selected = residualCleanMode === opt.mode;
                        const radioId = `clean-data-${pkg.id}-${opt.mode}`;
                        return (
                          <HyperGlassRadio
                            key={opt.mode}
                            id={radioId}
                            name={`clean-data-mode-${pkg.id}`}
                            value={opt.mode}
                            checked={selected}
                            disabled={isModalBusy}
                            onChange={() => setResidualCleanMode(opt.mode)}
                            style={{
                              display: 'flex',
                              alignItems: 'flex-start',
                              gap: 8,
                              padding: '8px 10px',
                              borderRadius: 10,
                              border: selected
                                ? '1px solid rgba(220, 38, 38, 0.55)'
                                : '1px solid var(--border-hairline)',
                              background: selected ? 'var(--status-danger-bg)' : 'transparent',
                              fontSize: 13,
                              lineHeight: 1.45,
                            }}
                            label={
                              <span>
                                <strong
                                  style={{
                                    display: 'block',
                                    color: selected ? 'var(--status-danger-text)' : 'var(--text-primary)',
                                    fontWeight: 600,
                                  }}
                                >
                                  {opt.label}
                                </strong>
                                <span
                                  style={{
                                    display: 'block',
                                    fontSize: 12,
                                    color: 'var(--text-secondary)',
                                  }}
                                >
                                  {opt.description}
                                </span>
                              </span>
                            }
                          />
                        );
                      })}
                    </div>
                    <div className="hg-modal-danger-box" style={{ marginTop: 10, padding: '10px 12px', fontSize: 12.5 }}>
                      <div style={{ fontWeight: 600, color: 'var(--status-danger-text)', marginBottom: 2 }}>
                        不可逆清理提示（用户存储池与容器仍受保护）
                      </div>
                      <div>
                        将移除所选残留受管目录且不可恢复；
                        <strong>/nas/pool0 中的用户文件、现有 Docker 容器/镜像/存储卷及官方小米应用均不受影响</strong>
                        。
                      </div>
                    </div>
                  </>
                )}
              </div>
            );
          }

          if (payload.kind !== 'uninstall') {
            return assertNever(payload);
          }
          const cleanOptions = getUninstallCleanOptions(pkg.id, resolveIsExternalPlugin(pkg));
          const isDestructiveClean = uninstallCleanMode !== 'none';
          return (
            <div>
              <p style={{ margin: 0, color: 'var(--text-primary)', fontWeight: 500 }}>
                确认从当前 NAS 卸载受管插件「{pkg.name}」（版本{' '}
                <span className="tabular-nums">{pkg.installedVersion ?? pkg.version}</span>，端口{' '}
                <span className="tabular-nums">{pkg.port}</span>）吗？
              </p>
              <div
                role="radiogroup"
                aria-label="卸载清理选项"
                style={{ display: 'flex', flexDirection: 'column', gap: 6, marginTop: 10 }}
              >
                {cleanOptions.map((opt) => {
                  const selected = uninstallCleanMode === opt.mode;
                  const radioId = `uninstall-clean-${pkg.id}-${opt.mode}`;
                  return (
                    <HyperGlassRadio
                      key={opt.mode}
                      id={radioId}
                      name={`uninstall-clean-mode-${pkg.id}`}
                      value={opt.mode}
                      checked={selected}
                      disabled={isModalBusy}
                      onChange={() => setUninstallCleanMode(opt.mode)}
                      style={{
                        display: 'flex',
                        alignItems: 'flex-start',
                        gap: 8,
                        padding: '8px 10px',
                        borderRadius: 10,
                        border: selected
                          ? opt.destructive
                            ? '1px solid rgba(220, 38, 38, 0.55)'
                            : '1px solid var(--accent-primary, #2563eb)'
                          : '1px solid var(--border-hairline)',
                        background: selected
                          ? opt.destructive
                            ? 'var(--status-danger-bg)'
                            : 'var(--surface-recessed)'
                          : 'transparent',
                        fontSize: 13,
                        lineHeight: 1.45,
                      }}
                      label={
                        <span>
                          <strong
                            style={{
                              display: 'block',
                              color:
                                selected && opt.destructive
                                  ? 'var(--status-danger-text)'
                                  : 'var(--text-primary)',
                              fontWeight: 600,
                            }}
                          >
                            {opt.label}
                          </strong>
                          <span
                            style={{
                              display: 'block',
                              fontSize: 12,
                              color: 'var(--text-secondary)',
                            }}
                          >
                            {opt.description}
                          </span>
                        </span>
                      }
                    />
                  );
                })}
              </div>
              <div
                className={isDestructiveClean ? 'hg-modal-danger-box' : 'hg-modal-info-box'}
                style={{ marginTop: 10, padding: '10px 12px', fontSize: 12.5 }}
              >
                <div
                  style={{
                    fontWeight: 600,
                    color: isDestructiveClean
                      ? 'var(--status-danger-text)'
                      : 'var(--text-primary)',
                    marginBottom: 2,
                  }}
                >
                  {isDestructiveClean
                    ? '不可逆清理提示（用户存储池与容器仍受保护）'
                    : '数据与配置保留说明'}
                </div>
                <div>
                  {isDestructiveClean ? (
                    <>
                      将同时移除所选插件可控配置/状态目录且不可恢复；
                      <strong>
                        /nas/pool0 中的用户文件、现有 Docker 容器/镜像/存储卷及官方小米应用均不受影响
                      </strong>
                      。
                    </>
                  ) : (
                    <>
                      卸载操作仅停止并移除本插件的程序运行目录、systemd 服务单元与反向代理配置；
                      <strong>
                        您在 NAS 上的历史采样记录、下载文件、同步任务、断点与账号配置将完整保留
                      </strong>
                      ，后续重新安装时可无缝恢复。
                    </>
                  )}
                </div>
              </div>
            </div>
          );
        }}
        renderFooter={({ entry, onRequestClose }) => {
          const payload = entry.payload;
          if (!payload) {
            return null;
          }
          if (payload.kind === 'diagnostics') {
            return (
              <>
                <button
                  type="button"
                  data-autofocus="true"
                  className="hg-btn hg-btn-glass"
                  disabled={diagnosticsLoading || diagnosticsDownloading}
                  onClick={onRequestClose}
                >
                  关闭
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-primary"
                  data-testid="hg-diagnostics-download-btn"
                  disabled={diagnosticsLoading || diagnosticsDownloading || !diagnosticsSnapshot}
                  onClick={() => void handleDownloadDiagnostics()}
                >
                  <HyperGlassIcon
                    name={diagnosticsDownloading ? 'spinner' : 'download-install'}
                    size={15}
                    className={diagnosticsDownloading ? 'hg-spin' : ''}
                  />
                  <span>{diagnosticsDownloading ? '准备下载中…' : '下载诊断 ZIP'}</span>
                </button>
              </>
            );
          }
          const pkg = payload.pkg;
          if (payload.kind === 'info') {
            return (
              <button
                type="button"
                data-autofocus="true"
                className="hg-btn hg-btn-primary"
                disabled={busyByPluginId[pkg.id] === 'cache'}
                onClick={onRequestClose}
              >
                关闭
              </button>
            );
          }
          if (payload.kind === 'clean-data') {
            const cleaning = busyByPluginId[pkg.id] === 'clean_data';
            const cleanOpts = getResidualCleanOptions(
              pkg.id,
              pkg.residualData,
              resolveIsExternalPlugin(pkg),
            );
            return (
              <>
                <button
                  type="button"
                  data-autofocus="true"
                  className="hg-btn hg-btn-glass"
                  disabled={cleaning}
                  onClick={onRequestClose}
                >
                  取消
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-danger-solid"
                  disabled={cleaning || cleanOpts.length === 0}
                  onClick={async () => {
                    const ok = await runCleanPluginData(pkg, residualCleanMode);
                    if (ok) {
                      setModalState((prev) => closeModalById(prev, entry.id));
                    }
                  }}
                >
                  {cleaning ? (
                    <>
                      <HyperGlassIcon name="spinner" size={15} className="hg-spin" />
                      <span>正在清理…</span>
                    </>
                  ) : (
                    <>
                      <HyperGlassIcon name="trash-uninstall" size={15} />
                      <span>确认清理</span>
                    </>
                  )}
                </button>
              </>
            );
          }
          const uninstalling = busyByPluginId[pkg.id] === 'uninstall';
          return (
            <>
              <button
                type="button"
                data-autofocus="true"
                className="hg-btn hg-btn-glass"
                disabled={uninstalling}
                onClick={onRequestClose}
              >
                取消
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-danger-solid"
                disabled={uninstalling}
                onClick={async () => {
                  const ok = await runPluginMutation('uninstall', pkg, uninstallCleanMode);
                  if (ok) {
                    setUninstallCleanMode('none');
                    setModalState((prev) => closeModalById(prev, entry.id));
                  }
                }}
              >
                {uninstalling ? (
                  <>
                    <HyperGlassIcon name="spinner" size={15} className="hg-spin" />
                    <span>正在卸载…</span>
                  </>
                ) : (
                  <>
                    <HyperGlassIcon name="trash-uninstall" size={15} />
                    <span>{uninstallCleanMode === 'none' ? '确认卸载' : '确认卸载并清理'}</span>
                  </>
                )}
              </button>
            </>
          );
        }}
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
