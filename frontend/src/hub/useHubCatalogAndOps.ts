import type React from 'react';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { LanPasswordView } from '../components/LanPasswordPage';
import type { PluginCardBusyAction } from '../components/PluginCard';
import type { SegmentedOption } from '../components/SegmentedControl';
import { DEFAULT_STATUS_DEBOUNCE_MS } from '../lib/liveStatusAnnouncement';
import { createModalStackState, type ModalStackState } from '../lib/modalStack';
import {
  OPERATION_POLL_INTERVAL_MS,
  isOperationActive,
  mergeOperationSnapshot,
  normalizeOperationList,
  type OperationSnapshot,
} from '../lib/operationState';
import type { AdaptivePickerOption } from '../lib/pickerState';
import {
  filterCatalogPackages,
  formatHubOperationSuccessToast,
  matchesCatalogStatusFilter,
  type CatalogPackage,
  type CatalogPayload,
  type CatalogSortBy,
  type CatalogStatusFilter,
} from '../lib/pluginCardState';
import type { ToastOptions } from '../lib/toastController';
import type { HubModalPayload, PendingHubOpMeta } from './types';

export interface UseHubCatalogAndOpsParams {
  marketVisible: boolean;
  setView: React.Dispatch<React.SetStateAction<'checking' | 'market' | LanPasswordView>>;
  setAuthError: React.Dispatch<React.SetStateAction<string | null>>;
  setHubMenuOpen: React.Dispatch<React.SetStateAction<boolean>>;
  setModalState: React.Dispatch<React.SetStateAction<ModalStackState<HubModalPayload>>>;
  sessionTokenRef: React.RefObject<string>;
  hubUrl: (relPath: string) => string;
  buildAuthedHeaders: (includeJson?: boolean, includeCsrf?: boolean) => Record<string, string>;
  clearAuthSession: (message?: string) => void;
  refreshNotifications: () => Promise<void>;
  showToast: (message: string, options?: ToastOptions) => void;
  onOperationsFinishedRef: React.RefObject<(finishedOps: OperationSnapshot[]) => void>;
}

export function useHubCatalogAndOps({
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
}: UseHubCatalogAndOpsParams) {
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

  const [busyByPluginId, setBusyByPluginId] = useState<
    Record<string, Exclude<PluginCardBusyAction, null>>
  >({});
  const [hubOperations, setHubOperations] = useState<OperationSnapshot[]>([]);
  const prevActiveHubOpsRef = useRef<Map<string, OperationSnapshot>>(new Map());
  const pendingHubOpMetaRef = useRef(new Map<string, PendingHubOpMeta>());
  const catalogPackagesRef = useRef<CatalogPackage[]>(catalog.packages);
  catalogPackagesRef.current = catalog.packages;

  const abortCatalog = useCallback(() => {
    catalogSeqRef.current += 1;
    catalogAbortRef.current?.abort();
    catalogAbortRef.current = null;
  }, []);

  const resetCatalogLoadingState = useCallback(() => {
    abortCatalog();
    setLoading(false);
    setRefreshing(false);
  }, [abortCatalog]);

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

        setView((current) => (current === 'reset' ? current : 'market'));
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

  useEffect(() => {
    if (!marketVisible || !catalog.sourcesRefreshing || loading || refreshing) return;
    const timer = window.setTimeout(() => {
      if (!catalogAbortRef.current) void fetchCatalog('background');
    }, 5000);
    return () => window.clearTimeout(timer);
  }, [catalog, marketVisible, loading, refreshing, fetchCatalog]);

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
            onOperationsFinishedRef.current(finishedOps);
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

  const hasActiveSearch = searchQuery.trim().length > 0;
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

  return {
    catalog,
    loading,
    refreshing,
    errorMessage,
    setErrorMessage,
    activeCategory,
    setActiveCategory,
    statusFilter,
    setStatusFilter,
    sourceFilter,
    setSourceFilter,
    sortBy,
    setSortBy,
    mobileFiltersOpen,
    setMobileFiltersOpen,
    searchQuery,
    setSearchQuery,
    marketStatusArmed,
    setMarketStatusArmed,
    marketStatusDelayMs,
    setMarketStatusDelayMs,
    marketRefreshAnnounceKey,
    pendingManualRefreshAnnounceRef,
    busyByPluginId,
    setBusyByPluginId,
    clearPluginBusy,
    hubOperations,
    activeHubOps,
    pendingHubOpMetaRef,
    recordIncomingHubOperation,
    resolveEffectiveBusyAction,
    abortCatalog,
    resetCatalogLoadingState,
    fetchCatalog,
    categoryOptions,
    statusOptions,
    sourcePickerOptions,
    sortPickerOptions,
    filteredPackages,
    hasActiveSearch,
    activeSecondaryFilterCount,
    hasActiveMarketFilters,
    activeCategoryLabel,
    resetMarketFilters,
    installedCount,
  };
}
