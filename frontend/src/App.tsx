import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { CountBadge } from './components/CountBadge';
import { SrOnly } from './components/SrOnly';
import { useMenuKeyboard } from './lib/useMenuKeyboard';
import {
  buildHubResourceUrl,
  detectFrontendHostChannel,
  detectRuntimeCapabilities,
  formatHostChannelLabel,
  resolveHubBasePrefix,
  resolveLanLogoutOutcome,
} from './lib/navigation';
import {
  buildPluginMutationPayload,
  executePluginServiceControl,
  filterCatalogPackages,
  formatCleanDataSuccessToast,
  formatHubOperationSuccessToast,
  formatProjectionSuccessToast,
  formatUninstallSuccessToast,
  matchesCatalogStatusFilter,
  type CatalogPackage,
  type CatalogPayload,
  type CatalogSortBy,
  type CatalogStatusFilter,
  type PluginCleanMode,
  type PluginServiceAction,
} from './lib/pluginCardState';
import {
  normalizeHubAuthSecurityStatus,
  resolveAuthSecurityRecoveryHint,
  type HubAuthSecurityStatus,
} from './lib/authSecurityState';
import { HyperGlassIcon } from './components/HyperGlassIcon';
import { HubAboutDialog } from './components/HubAboutDialog';
import { SkipLink } from './components/SkipLink';
import { CustomInstallDialog } from './components/CustomInstallDialog';
import { isBatchActive } from './lib/updateCenterState';
import { WebAppCardDialog } from './components/WebAppCardDialog';
import { WebAppSection } from './components/WebAppSection';
import {
  filterWebAppCards,
  resolveMarketEmptyDisplayState,
} from './lib/webApps';
import { ThemeProvider, ThemeSwitch } from './components/ThemeProvider';
import type { LanPasswordView } from './components/LanPasswordPage';
import { SegmentedControl, type SegmentedOption } from './components/SegmentedControl';
import { AdaptivePicker } from './components/AdaptivePicker';
import type { AdaptivePickerOption } from './lib/pluginWorkbenches';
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
import { readMicroAppPublicPath } from './lib/workbenchClient';
import { HubAuthView } from './hub/HubAuthView';
import { useWebApps } from './hub/useWebApps';
import { useUpdateCenter } from './hub/useUpdateCenter';
import { HubUpdateCenterModals } from './hub/HubUpdateCenterModals';
import { HubStackedModals } from './hub/HubStackedModals';
import { useHubStackedModals } from './hub/useHubStackedModals';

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
  const refreshOpenPluginInfoIfMatchesRef = useRef<(targetIds: readonly string[]) => void>(() => {});
  const [hubMenuOpen, setHubMenuOpen] = useState<boolean>(false);
  const [aboutOpen, setAboutOpen] = useState(false);
  const [customInstallOpen, setCustomInstallOpen] = useState(false);
  const [authSecurity, setAuthSecurity] = useState<HubAuthSecurityStatus | null>(null);
  const [authSecurityChecking, setAuthSecurityChecking] = useState<boolean>(false);
  const authSecuritySeqRef = useRef<number>(0);
  const authSecurityAbortRef = useRef<AbortController | null>(null);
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
  const resetStackedModalsRef = useRef<() => void>(() => undefined);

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
          resetStackedModalsRef.current();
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

  const webAppsCtrl = useWebApps({
    hubUrl,
    sessionTokenRef,
    buildAuthedHeaders,
    clearAuthSession,
    showToast,
  });
  const { fetchWebApps } = webAppsCtrl;

  const updateCenter = useUpdateCenter({
    marketVisible,
    hubUrl,
    buildAuthedHeaders,
    clearAuthSession,
    showToast,
    refreshNotifications,
    fetchCatalog,
  });
  const { fetchUpdates } = updateCenter;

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

  useEffect(() => {
    if (!marketVisible || !catalog.sourcesRefreshing || loading || refreshing) return;
    const timer = window.setTimeout(() => {
      if (!catalogAbortRef.current) void fetchCatalog('background');
    }, 5000);
    return () => window.clearTimeout(timer);
  }, [catalog, marketVisible, loading, refreshing, fetchCatalog]);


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
            refreshOpenPluginInfoIfMatchesRef.current(
              finishedOps.map((op) => op.target).filter((t): t is string => Boolean(t)),
            );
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

  const stackedModals = useHubStackedModals({
    hubPrefix,
    hubUrl,
    buildAuthedHeaders,
    clearAuthSession,
    showToast,
    refreshNotifications,
    publishNotification: notificationCenter.publish,
    busyByPluginId,
    setBusyByPluginId,
    clearPluginBusy,
    recordIncomingHubOperation,
    resolveIsExternalPlugin,
  });
  resetStackedModalsRef.current = stackedModals.resetStackedModalsState;
  refreshOpenPluginInfoIfMatchesRef.current = stackedModals.refreshOpenPluginInfoIfMatches;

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
        clearServiceError: stackedModals.clearServiceError,
        setBusy: (id, act) => {
          setBusyByPluginId((prev) => ({ ...prev, [id]: act }));
        },
        clearBusy: clearPluginBusy,
        onAuthExpired: clearAuthSession,
        recordIncomingOperation: recordIncomingHubOperation,
        recordPendingOperationMeta: (operationId, pluginName) => {
          pendingHubOpMetaRef.current.set(operationId, { pluginName });
        },
        applyServiceStatusToDetail: stackedModals.applyServiceStatusToDetail,
        refreshCatalog: (mode) => {
          void fetchCatalog(mode);
        },
        refreshOpenPluginInfo: stackedModals.refreshOpenPluginInfo,
        setServiceError: stackedModals.setServiceError,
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
      showToast,
      stackedModals.applyServiceStatusToDetail,
      stackedModals.clearServiceError,
      stackedModals.refreshOpenPluginInfo,
      stackedModals.setServiceError,
    ],
  );

  const { resetWebAppsState, abortWebApps } = webAppsCtrl;
  const { resetUpdateCenterState } = updateCenter;
  const { resetStackedModalsState, abortStackedModals } = stackedModals;

  useEffect(() => {
    registerAuthCleanup(() => {
      catalogSeqRef.current += 1;
      catalogAbortRef.current?.abort();
      catalogAbortRef.current = null;
      authSecuritySeqRef.current += 1;
      authSecurityAbortRef.current?.abort();
      authSecurityAbortRef.current = null;
      setAuthSecurity(null);
      setAuthSecurityChecking(false);
      setLoading(false);
      setRefreshing(false);
      setAboutOpen(false);
      setCustomInstallOpen(false);
      resetWebAppsState();
      resetUpdateCenterState();
      resetStackedModalsState();
    });
  }, [
    registerAuthCleanup,
    resetStackedModalsState,
    resetUpdateCenterState,
    resetWebAppsState,
  ]);

  useEffect(() => {
    void fetchCatalog();
    return () => {
      catalogSeqRef.current += 1;
      catalogAbortRef.current?.abort();
      catalogAbortRef.current = null;
      abortWebApps();
      abortStackedModals();
    };
  }, [abortStackedModals, abortWebApps, fetchCatalog]);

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
    () => filterWebAppCards(webAppsCtrl.webApps, searchQuery),
    [webAppsCtrl.webApps, searchQuery],
  );

  const hasActiveSearch = searchQuery.trim().length > 0;
  const marketEmptyDisplayState = resolveMarketEmptyDisplayState({
    catalogLoading: loading,
    webAppsLoading: webAppsCtrl.webAppsLoading,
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
            totalWebAppCount: webAppsCtrl.webApps.length,
            webAppsLoading: webAppsCtrl.webAppsLoading,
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
      webAppsCtrl.webApps.length,
      webAppsCtrl.webAppsLoading,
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
      isBatchActive(updateCenter.updateSnapshot?.batch) ||
      updateCenter.reconnectingHub,
    [activeHubOps, updateCenter.reconnectingHub, updateCenter.updateSnapshot?.batch],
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
                const ucBadgeCount = updateCenter.updateSnapshot?.badgeCount ?? 0;
                const ucBadgeText = ucBadgeCount > 99 ? '99+' : ucBadgeCount > 0 ? String(ucBadgeCount) : '';
                const ucActive = isBatchActive(updateCenter.updateSnapshot?.batch) || updateCenter.reconnectingHub;
                return (
                  <button
                    id="updateCenterBtn"
                    data-testid="hg-update-center-btn"
                    type="button"
                    className={`hg-btn hg-btn-glass hg-btn-topbar-compact hg-notif-bell-btn hg-update-center-btn${
                      ucActive ? ' is-active' : ''
                    }`}
                    aria-haspopup="dialog"
                    aria-expanded={updateCenter.updateCenterOpen}
                    onClick={() => {
                      updateCenter.openUpdateCenter();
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
                  onOpenUpdateCenter={updateCenter.openUpdateCenterForBatch}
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
                            webAppsCtrl.handleOpenAddWebApp('hubMoreMenuBtn');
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
                            stackedModals.handleOpenDiagnostics('hubMoreMenuBtn');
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
          <HubAuthView
            view={view}
            authError={authError}
            setAuthError={setAuthError}
            setView={setView}
            hubUrl={hubUrl}
            buildAuthedHeaders={buildAuthedHeaders}
            acceptAndRefresh={acceptAndRefresh}
            clearAuthSession={clearAuthSession}
            showToast={showToast}
            fetchAuthSecurity={fetchAuthSecurity}
            fetchCatalog={fetchCatalog}
          />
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
                        onRequestUninstall={stackedModals.handleRequestUninstall}
                        onRequestCleanData={stackedModals.handleRequestCleanData}
                        onControlService={(target, action) => void handleControlPluginService(target, action)}
                        onToggleProjection={(target, nextEnabled) => void handleToggleProjection(target, nextEnabled)}
                        onCheckUpdate={(target, triggerId) =>
                          updateCenter.requestSingleUpdateCheck(
                            `plugin:${target.id}`,
                            target.name,
                            target.ignoreRule?.mode ?? null,
                            triggerId,
                          )
                        }
                        onSetUpdateIgnore={(target, mode) =>
                          void updateCenter.handleSetUpdateIgnore(
                            `plugin:${target.id}`,
                            mode,
                            mode === 'version' ? target.version : undefined,
                          )
                        }
                        onOpenDiagnostics={(target, triggerId) => stackedModals.handleOpenDiagnostics(triggerId, target)}
                        onOpenInfo={(target, triggerId) => void stackedModals.handleOpenPluginInfo(target, triggerId)}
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
                totalCount={webAppsCtrl.webApps.length}
                searchQuery={searchQuery}
                loading={webAppsCtrl.webAppsLoading}
                busyKey={webAppsCtrl.busyWebAppKey}
                hostChannel={hostChannel}
                hubUrl={hubUrl}
                onAddCard={webAppsCtrl.handleOpenAddWebApp}
                onEditCard={webAppsCtrl.handleOpenEditWebApp}
                onTogglePin={webAppsCtrl.handleToggleWebAppPin}
                onDeleteCard={webAppsCtrl.handleDeleteWebApp}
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

      {marketVisible && webAppsCtrl.webAppDialogOpen && (
        <WebAppCardDialog
          isOpen={webAppsCtrl.webAppDialogOpen}
          editingCard={webAppsCtrl.editingWebApp}
          reservedPorts={webAppsCtrl.webAppReservedPorts}
          triggerElementId={webAppsCtrl.webAppTriggerId}
          hubUrl={hubUrl}
          buildHeaders={buildAuthedHeaders}
          onAuthExpired={clearAuthSession}
          onSaved={webAppsCtrl.handleWebAppSaved}
          onClose={webAppsCtrl.handleCloseWebAppDialog}
        />
      )}

      {marketVisible && customInstallOpen && (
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
      )}

      <HubUpdateCenterModals
        marketVisible={marketVisible}
        updateCenter={updateCenter}
        safeHubIconUrl={safeHubIconUrl}
      />

      {marketVisible && aboutOpen && (
        <HubAboutDialog
          apiUrl={hubUrl('api/hub-update')}
          currentVersion={updateCenter.updateSnapshot?.hub.currentVersion}
          buildHeaders={buildAuthedHeaders}
          onAuthExpired={clearAuthSession}
          onClose={() => setAboutOpen(false)}
        />
      )}
      <HubStackedModals
        controller={stackedModals}
        packages={catalog.packages}
        busyByPluginId={busyByPluginId}
        resolveEffectiveBusyAction={resolveEffectiveBusyAction}
        resolveIsExternalPlugin={resolveIsExternalPlugin}
        runCleanPluginData={runCleanPluginData}
        runPluginMutation={runPluginMutation}
        onControlService={(target, action) => void handleControlPluginService(target, action)}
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
