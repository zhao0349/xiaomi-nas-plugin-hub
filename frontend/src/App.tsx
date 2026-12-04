import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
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
  buildPluginMutationPayload,
  filterCatalogPackages,
  formatHubOperationSuccessToast,
  formatProjectionSuccessToast,
  formatInstalledTime,
  formatStorageBytes,
  formatUninstallSuccessToast,
  getUninstallCleanOptions,
  type CatalogPackage,
  type CatalogPayload,
  type PluginCleanMode,
  type PluginInfoDetail,
} from './lib/pluginCardState';
import { PluginRequirements } from './components/PluginRequirements';
import { HyperGlassIcon } from './components/HyperGlassIcon';
import { HubAboutDialog } from './components/HubAboutDialog';
import { MarketSourcesDialog } from './components/MarketSourcesDialog';
import { ManualInstallDialog } from './components/ManualInstallDialog';
import { ThemeProvider, ThemeSwitch } from './components/ThemeProvider';
import { LanPasswordPage, type LanPasswordView } from './components/LanPasswordPage';
import { SegmentedControl, type SegmentedOption } from './components/SegmentedControl';
import { ModalStackHost } from './components/ModalStack';
import { OfficialAppsMonitor } from './components/OfficialAppsMonitor';
import { OperationProgressCard } from './components/OperationProgressCard';
import { PluginCard, type PluginCardBusyAction } from './components/PluginCard';
import { useDesktopScrollViewport } from './components/useDesktopScrollViewport';
import {
  OPERATION_POLL_INTERVAL_MS,
  extractActiveOperationFromPayload,
  isOperationActive,
  mergeOperationSnapshot,
  normalizeOperationList,
  selectVisibleOperations,
  type OperationSnapshot,
} from './lib/operationState';
import {
  buildDiagnosticsEndpoint,
  createPreviewDiagnosticsReport,
  formatDiagnosticsBytes,
  serializeDiagnosticsSnapshot,
  type DiagnosticsApiResponse,
  type DiagnosticsSnapshot,
} from './lib/diagnosticsClient';

type HubModalPayload =
  | { kind: 'uninstall'; pkg: CatalogPackage }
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

const INSTALL_STAGE_TEXT: Record<string, string> = {
  queued: '正在准备',
  downloading: '正在下载',
  installing: '正在安装',
};

function displayHubOperation(op: OperationSnapshot): OperationSnapshot {
  if (op.kind !== 'plugin_install') return op;
  return {
    ...op,
    stage: INSTALL_STAGE_TEXT[op.stage] || op.stage,
    // The coordinator copies its initial stage into detail until a worker provides a message.
    detail: INSTALL_STAGE_TEXT[op.detail] ? '' : op.detail,
  };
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

const HubStoreScreen: React.FC = () => {
  const hubPrefix = useMemo(() => {
    const pathname = typeof window !== 'undefined' ? window.location.pathname : '/';
    const rawMeta =
      typeof document !== 'undefined'
        ? document.querySelector<HTMLMetaElement>('meta[name="plugin-base-path"]')?.content
        : '';
    return resolveHubBasePrefix(pathname, rawMeta);
  }, []);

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
  const catalogSeqRef = useRef<number>(0);
  const catalogAbortRef = useRef<AbortController | null>(null);
  const [catalog, setCatalog] = useState<CatalogPayload>({
    categories: [],
    packages: [],
    officialApps: [],
  });
  const [isPreview, setIsPreview] = useState<boolean>(false);
  const [loading, setLoading] = useState<boolean>(true);
  const [refreshing, setRefreshing] = useState<boolean>(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [view, setView] = useState<'checking' | 'market' | LanPasswordView>('checking');
  const marketVisible = view === 'market';
  const [authBusy, setAuthBusy] = useState(false);
  const [authError, setAuthError] = useState<string | null>(null);

  const [activeCategory, setActiveCategory] = useState<string>('all');
  const [searchQuery, setSearchQuery] = useState<string>('');
  const [busyByPluginId, setBusyByPluginId] = useState<Record<string, Exclude<PluginCardBusyAction, null>>>({});
  const [toastMessage, setToastMessage] = useState<string | null>(null);
  const toastTimerRef = useRef<number | null>(null);

  const [modalState, setModalState] = useState<ModalStackState<HubModalPayload>>(
    () => createModalStackState<HubModalPayload>(),
  );
  const [uninstallCleanMode, setUninstallCleanMode] = useState<PluginCleanMode>('none');
  const [pluginInfoDetail, setPluginInfoDetail] = useState<PluginInfoDetail | null>(null);
  const pluginInfoRequest = useRef<AbortController | null>(null);
  const [pluginInfoLoading, setPluginInfoLoading] = useState<boolean>(false);
  const [pluginInfoError, setPluginInfoError] = useState<string | null>(null);
  const [storageExpanded, setStorageExpanded] = useState<boolean>(false);
  const [diagnosticsIncludeLogs, setDiagnosticsIncludeLogs] = useState<boolean>(false);
  const [diagnosticsSnapshot, setDiagnosticsSnapshot] = useState<DiagnosticsSnapshot | null>(null);
  const [diagnosticsLoading, setDiagnosticsLoading] = useState<boolean>(false);
  const [diagnosticsError, setDiagnosticsError] = useState<string | null>(null);
  const [hubMenuOpen, setHubMenuOpen] = useState<boolean>(false);
  const [aboutOpen, setAboutOpen] = useState(false);
  const [manualInstallOpen, setManualInstallOpen] = useState(false);
  const [sourcesOpen, setSourcesOpen] = useState(false);
  const hubMenuWrapRef = useRef<HTMLDivElement | null>(null);
  const [hubOperations, setHubOperations] = useState<OperationSnapshot[]>([]);
  const [dismissedHubOpIds, setDismissedHubOpIds] = useState<string[]>([]);
  const sessionHubOpIdsRef = useRef<Set<string>>(new Set());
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

  const showToast = useCallback((msg: string) => {
    setToastMessage(msg);
    const win = window as unknown as { __hgToastTimer?: number };
    if (typeof document !== 'undefined') {
      const domToast = document.getElementById('toastBanner');
      if (domToast) {
        domToast.hidden = false;
        domToast.textContent = msg;
        domToast.classList.add('visible');
      }
    }
    if (win.__hgToastTimer !== undefined) {
      window.clearTimeout(win.__hgToastTimer);
    }
    if (toastTimerRef.current !== null) {
      window.clearTimeout(toastTimerRef.current);
    }
    const timerId = window.setTimeout(() => {
      setToastMessage(null);
      if (typeof document !== 'undefined') {
        const domToast = document.getElementById('toastBanner');
        if (domToast) {
          domToast.classList.remove('visible');
          domToast.hidden = true;
        }
      }
      toastTimerRef.current = null;
      win.__hgToastTimer = undefined;
    }, 10000);
    toastTimerRef.current = timerId;
    win.__hgToastTimer = timerId;
  }, []);

  useEffect(() => {
    if (typeof document === 'undefined') return;
    const domToast = document.getElementById('toastBanner');
    if (!domToast) return;
    if (toastMessage) {
      domToast.hidden = false;
      domToast.textContent = toastMessage;
      domToast.classList.add('visible');
    } else {
      domToast.classList.remove('visible');
      domToast.hidden = true;
    }
  }, [toastMessage]);

  useEffect(() => {
    (window as unknown as { __hgShowToast?: (msg: string) => void }).__hgShowToast = showToast;
    return () => {
      delete (window as unknown as { __hgShowToast?: (msg: string) => void }).__hgShowToast;
      if (toastTimerRef.current !== null) {
        window.clearTimeout(toastTimerRef.current);
      }
    };
  }, [showToast]);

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
      catalogSeqRef.current += 1;
      catalogAbortRef.current?.abort();
      catalogAbortRef.current = null;
      setLoading(false);
      setRefreshing(false);
      pluginInfoRequest.current?.abort();
      setSessionToken('');
      setCsrfToken('');
      setAboutOpen(false);
      setManualInstallOpen(false);
      setSourcesOpen(false);
      setModalState(createModalStackState<HubModalPayload>());
      setUninstallCleanMode('none');
      setView('login');
      setAuthError(message ?? null);
      if (message !== undefined) {
        setErrorMessage(message);
      }
    },
    [hubPrefix],
  );

  const fetchCatalog = useCallback(
    async (mode: 'load' | 'refresh' | 'background' = 'load', overrideSessionToken?: string) => {
      const reqSeq = ++catalogSeqRef.current;
      catalogAbortRef.current?.abort();
      const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
      catalogAbortRef.current = controller;

      if (mode === 'refresh') {
        setRefreshing(true);
      } else if (mode === 'load') {
        setLoading(true);
      }
      if (mode !== 'background') setErrorMessage(null);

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
          preview?: boolean;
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
        setIsPreview(Boolean(body.preview));
        if (Array.isArray(body.operations)) {
          const ops = normalizeOperationList(body.operations);
          for (const op of ops) {
            if (isOperationActive(op)) {
              sessionHubOpIdsRef.current.add(op.operationId);
            }
          }
          setHubOperations(ops);
        }
      } catch (err) {
        if (controller?.signal.aborted || reqSeq !== catalogSeqRef.current) {
          return;
        }
        const msg = err instanceof Error ? err.message : '加载插件目录失败';
        if (mode !== 'background') setErrorMessage(msg);
        if (mode !== 'load') showToast(msg);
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
    [clearAuthSession, hubUrl, showToast],
  );

  useEffect(() => {
    void fetchCatalog();
    return () => {
      catalogSeqRef.current += 1;
      catalogAbortRef.current?.abort();
      catalogAbortRef.current = null;
    };
  }, [fetchCatalog]);

  useEffect(() => {
    if (!marketVisible || !catalog.sourcesRefreshing || loading || refreshing) return;
    const timer = window.setTimeout(() => {
      if (!catalogAbortRef.current) void fetchCatalog('background');
    }, 5000);
    return () => window.clearTimeout(timer);
  }, [catalog, marketVisible, loading, refreshing, fetchCatalog]);

  useEffect(() => {
    if (!hubMenuOpen) {
      return;
    }
    const ownerDoc = hubMenuWrapRef.current?.ownerDocument ?? document;
    const handlePointerDown = (event: PointerEvent) => {
      if (hubMenuWrapRef.current && !hubMenuWrapRef.current.contains(event.target as Node)) {
        setHubMenuOpen(false);
      }
    };
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setHubMenuOpen(false);
        (ownerDoc.getElementById('hubMoreMenuBtn') as HTMLElement | null)?.focus?.();
      }
    };
    ownerDoc.addEventListener('pointerdown', handlePointerDown, true);
    ownerDoc.addEventListener('keydown', handleKeyDown, true);
    return () => {
      ownerDoc.removeEventListener('pointerdown', handlePointerDown, true);
      ownerDoc.removeEventListener('keydown', handleKeyDown, true);
    };
  }, [hubMenuOpen]);

  const acceptSession = (newSession: string, newCsrf: string) => {
    document.querySelector('meta[name="session-token"]')?.setAttribute('content', newSession);
    document.querySelector('meta[name="csrf-token"]')?.setAttribute('content', newCsrf);
    try {
      window.sessionStorage.setItem(getStorageKey('session', hubPrefix), newSession);
      window.sessionStorage.setItem(getStorageKey('csrf', hubPrefix), newCsrf);
    } catch {
      // The current page can still use the in-memory session when storage is unavailable.
    }
    sessionTokenRef.current = newSession;
    csrfTokenRef.current = newCsrf;
    setSessionToken(newSession);
    setCsrfToken(newCsrf);
    setView('market');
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

      acceptSession(body.sessionToken, body.csrfToken);
      showToast('已通过局域网管理认证');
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
  }, [clearAuthSession, hubUrl, showToast]);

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
      acceptSession(body.sessionToken, body.csrfToken);
      showToast('新密码已保存');
      await fetchCatalog('refresh', body.sessionToken);
    } catch (err) {
      setAuthError(err instanceof Error ? err.message : '重置密码失败');
    } finally {
      setAuthBusy(false);
    }
  };

  const clearPluginBusy = useCallback((pkgId: string) => {
    setBusyByPluginId((prev) => {
      const next = { ...prev };
      delete next[pkgId];
      return next;
    });
  }, []);

  const recordIncomingHubOperation = useCallback((op: OperationSnapshot) => {
    sessionHubOpIdsRef.current.add(op.operationId);
    setDismissedHubOpIds((prev) => prev.filter((id) => id !== op.operationId));
    setHubOperations((prev) => mergeOperationSnapshot(prev, op));
  }, []);

  const handleDismissHubOperation = useCallback((operationId: string) => {
    setDismissedHubOpIds((prev) => (prev.includes(operationId) ? prev : [...prev, operationId]));
  }, []);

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
    !isPreview && marketVisible && hubOperations.some((op) => isOperationActive(op));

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
          for (const op of nextList) {
            if (isOperationActive(op) || prevActiveHubOpsRef.current.has(op.operationId)) {
              sessionHubOpIdsRef.current.add(op.operationId);
            }
          }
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
            void fetchCatalog('refresh');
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
  }, [
    buildAuthedHeaders,
    clearAuthSession,
    fetchCatalog,
    hasActiveHubOperations,
    hubUrl,
    isPreview,
    showToast,
  ]);

  const runPluginMutation = useCallback(
    async (action: 'install' | 'uninstall', pkg: CatalogPackage, cleanMode: PluginCleanMode = 'none') => {
      if (isPreview) {
        showToast('预览模式不会修改真实 NAS 系统');
        return false;
      }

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
          if (action === 'uninstall') showToast(`${pkg.name} 卸载已转入后台执行`);
          return true;
        }

        showToast(
          action === 'install'
            ? `${pkg.name} 已部署完成`
            : formatUninstallSuccessToast(pkg.name, effectiveCleanMode),
        );
        await fetchCatalog('refresh');
        return true;
      } catch (err) {
        showToast(err instanceof Error ? err.message : '执行插件操作失败');
        return false;
      } finally {
        clearPluginBusy(pkg.id);
      }
    },
    [
      buildAuthedHeaders,
      clearAuthSession,
      clearPluginBusy,
      fetchCatalog,
      hubUrl,
      isPreview,
      recordIncomingHubOperation,
      showToast,
    ],
  );

  const handleToggleProjection = useCallback(
    async (pkg: CatalogPackage, nextEnabled: boolean) => {
      if (isPreview) {
        showToast('预览模式不会修改原生入口配置');
        return;
      }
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
    [
      buildAuthedHeaders,
      clearAuthSession,
      clearPluginBusy,
      fetchCatalog,
      hubUrl,
      isPreview,
      recordIncomingHubOperation,
      showToast,
    ],
  );

  const handleOpenPluginInfo = useCallback(
    async (pkg: CatalogPackage, triggerId: string) => {
      pluginInfoRequest.current?.abort();
      setPluginInfoDetail(null);
      setPluginInfoError(null);
      setStorageExpanded(false);
      setModalState((prev) =>
        pushModal(prev, {
          id: `info-${pkg.id}`,
          title: `插件信息 · ${pkg.name}`,
          triggerElementId: triggerId,
          payload: { kind: 'info', pkg },
        }),
      );
      if (isPreview) {
        setPluginInfoLoading(false);
        setPluginInfoDetail({
          id: pkg.id,
          name: pkg.name,
          version: pkg.version,
          installedVersion: pkg.installedVersion,
          category: pkg.category,
          categoryLabel: pkg.categoryLabel,
          summary: pkg.summary,
          icon: pkg.icon,
          status: pkg.status,
          statusLabel: pkg.statusLabel,
          managed: pkg.managed,
          channel: pkg.channel,
          installedAt: pkg.installedAt ?? null,
          installSource: pkg.status === 'external' ? '外部渠道安装（只读）' : '预览模式（未部署至 NAS）',
          signatureVerified: false,
          port: pkg.port,
          service: null,
          serviceStatus: 'preview',
          unixSocket: null,
          nativeProjected: Boolean(pkg.nativeProjected),
          nativeProjectionAvailable: Boolean(pkg.nativeProjectionAvailable),
          nativeProjectionKey: pkg.nativeProjectionKey ?? null,
          nativeProjectionUrl: null,
          installDir: null,
          dataDirs: [],
          externalUserDataNote: '/nas/pool0 数据池的用户业务文件及用户自建 Docker 容器不计入插件存储，卸载亦不删除。',
          canClearCache: false,
          storage: null,
        });
        return;
      }

      const request = new AbortController();
      pluginInfoRequest.current = request;
      setPluginInfoLoading(true);
      try {
        const resp = await fetch(hubUrl(`api/plugin/info?id=${encodeURIComponent(pkg.id)}`), {
          method: 'GET',
          signal: request.signal,
          credentials: 'same-origin',
          headers: buildAuthedHeaders(false, false),
        });
        const body = (await resp.json().catch(() => null)) as {
          ok?: boolean;
          plugin?: PluginInfoDetail;
          error?: string;
        } | null;
        if (request.signal.aborted) return;
        if (resp.status === 401) {
          const authMsg = body?.error || '登录会话已失效，请重新验证管理员身份';
          clearAuthSession(authMsg);
          setPluginInfoError(authMsg);
          return;
        }
        if (!resp.ok || !body?.ok || !body.plugin) {
          throw new Error(body?.error || '获取插件详细信息失败');
        }
        setPluginInfoDetail(body.plugin);
      } catch (err) {
        if (!request.signal.aborted) {
          setPluginInfoError(err instanceof Error ? err.message : '加载插件详细信息失败');
        }
      } finally {
        if (!request.signal.aborted) setPluginInfoLoading(false);
      }
    },
    [buildAuthedHeaders, clearAuthSession, hubUrl, isPreview],
  );

  const handleClearPluginCache = useCallback(
    async (pkg: CatalogPackage) => {
      if (isPreview) {
        showToast('预览模式不会执行缓存清理');
        return;
      }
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
          showToast(`「${pkg.name}」缓存清理已转入后台执行`);
          return;
        }
        if (body.plugin) {
          setPluginInfoDetail(body.plugin);
        }
        showToast(
          `已清理「${pkg.name}」缓存 ${formatStorageBytes(body.freedBytes ?? 0)}（配置与 /nas/pool0 用户数据未受影响）`,
        );
      } catch (err) {
        showToast(err instanceof Error ? err.message : '清理插件缓存失败');
      } finally {
        clearPluginBusy(pkg.id);
      }
    },
    [buildAuthedHeaders, clearAuthSession, clearPluginBusy, hubUrl, isPreview, recordIncomingHubOperation, showToast],
  );

  const handleOpenPlugin = useCallback(
    async (pkg: CatalogPackage) => {
      if (!pkg.entryUrl || !pkg.entryUrl.trim()) {
        return;
      }
      if (isPreview) {
        showToast('预览模式请部署至 NAS 后安装并打开对应独立插件');
        return;
      }
      if (typeof window !== 'undefined' && typeof window.openManagedPlugin === 'function') {
        await window.openManagedPlugin(pkg);
        return;
      }
      showToast(`正在打开 ${pkg.name}`);
    },
    [isPreview, showToast],
  );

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
    } catch (err) {
      showToast(err instanceof Error ? err.message : '取消安装失败');
    }
  };

  const handlePopTopModal = useCallback(() => {
    pluginInfoRequest.current?.abort();
    setUninstallCleanMode('none');
    setStorageExpanded(false);
    setModalState((prev) => popTopModal(prev));
  }, []);

  const loadDiagnosticsSnapshot = useCallback(
    async (includeLogs: boolean) => {
      setDiagnosticsLoading(true);
      setDiagnosticsSnapshot(null);
      setDiagnosticsError(null);
      if (isPreview) {
        const previewReport = createPreviewDiagnosticsReport(includeLogs);
        setDiagnosticsSnapshot(serializeDiagnosticsSnapshot(previewReport));
        setDiagnosticsLoading(false);
        return;
      }
      try {
        const resp = await fetch(hubUrl(buildDiagnosticsEndpoint(includeLogs)), {
          cache: 'no-store',
          credentials: 'same-origin',
          headers: buildAuthedHeaders(false, false),
        });
        const body = (await resp.json().catch(() => null)) as DiagnosticsApiResponse | null;
        if (resp.status === 401) {
          const authMsg = body?.error || '登录会话已失效，请重新验证管理员身份';
          clearAuthSession(authMsg);
          setDiagnosticsError(authMsg);
          return;
        }
        if (!resp.ok || !body?.ok || !body.diagnostics) {
          throw new Error(body?.error || '生成诊断快照失败');
        }
        setDiagnosticsSnapshot(serializeDiagnosticsSnapshot(body.diagnostics, body.filename));
      } catch (err) {
        setDiagnosticsError(err instanceof Error ? err.message : '生成诊断快照失败');
      } finally {
        setDiagnosticsLoading(false);
      }
    },
    [buildAuthedHeaders, clearAuthSession, hubUrl, isPreview],
  );

  const handleOpenDiagnostics = useCallback(
    (triggerId: string) => {
      setDiagnosticsIncludeLogs(false);
      setDiagnosticsSnapshot(null);
      setDiagnosticsError(null);
      setModalState((prev) =>
        pushModal(prev, {
          id: 'hub-diagnostics',
          title: '系统诊断信息导出',
          triggerElementId: triggerId,
          payload: { kind: 'diagnostics' },
        }),
      );
      void loadDiagnosticsSnapshot(false);
    },
    [loadDiagnosticsSnapshot],
  );

  const handleCopyDiagnostics = useCallback(async () => {
    if (!diagnosticsSnapshot) {
      return;
    }
    try {
      await navigator.clipboard.writeText(diagnosticsSnapshot.text);
      showToast('已复制诊断快照 JSON 至剪贴板');
    } catch {
      showToast('当前环境不支持直接写入剪贴板，请全选文本复制或点击下载文件');
    }
  }, [diagnosticsSnapshot, showToast]);

  const handleDownloadDiagnostics = useCallback(() => {
    if (!diagnosticsSnapshot || typeof document === 'undefined') {
      return;
    }
    const blob = new Blob([diagnosticsSnapshot.text], {
      type: 'application/json;charset=utf-8',
    });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = diagnosticsSnapshot.filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    showToast(`已下载诊断文件：${diagnosticsSnapshot.filename}`);
  }, [diagnosticsSnapshot, showToast]);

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

  const filteredPackages = useMemo(
    () => filterCatalogPackages(catalog.packages, activeCategory, searchQuery),
    [catalog.packages, activeCategory, searchQuery],
  );

  const installedCount = useMemo(
    () => catalog.packages.filter((p) => Boolean(p.installedVersion)).length,
    [catalog.packages],
  );

  const activeHubOps = useMemo(
    () => hubOperations.filter((op) => isOperationActive(op)),
    [hubOperations],
  );
  const hasActiveHostLifecycleOp = useMemo(
    () => activeHubOps.some((op) => op.kind !== 'plugin_clear_cache'),
    [activeHubOps],
  );
  const visibleHubOperations = useMemo(
    () =>
      selectVisibleOperations(hubOperations.filter(op => op.errorCode !== 'INSTALL_CANCELLED'), {
        dismissedIds: dismissedHubOpIds,
        sessionOpIds: sessionHubOpIdsRef.current,
        excludeKinds: ['plugin_projection'],
      }),
    [dismissedHubOpIds, hubOperations],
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
      if (active.kind === 'plugin_projection') return 'projection';
      if (active.kind === 'plugin_clear_cache') return 'cache';
      return null;
    },
    [activeHubOps, busyByPluginId],
  );

  const topModalEntry = modalState.stack[modalState.stack.length - 1];
  const topModalPayload = topModalEntry?.payload;
  const isModalBusy = Boolean(
    (topModalPayload && 'pkg' in topModalPayload && busyByPluginId[topModalPayload.pkg.id]) ||
      (topModalPayload?.kind === 'diagnostics' && diagnosticsLoading),
  );

  return (
    <div
      ref={shellRef}
      className="hg-app-shell"
      data-host-channel={hostChannel}
      data-hg-scroll-container={hostChannel === 'desktop_micro_app' ? 'true' : undefined}
    >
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
                  onClick={() => void fetchCatalog('refresh')}
                >
                  <HyperGlassIcon
                    name={refreshing ? 'spinner' : 'refresh'}
                    size={15}
                    className={refreshing ? 'hg-spin' : ''}
                  />
                  <span className="hg-refresh-text">{refreshing ? '正在刷新…' : '刷新状态'}</span>
                </button>
              )}

              <div className="hg-topbar-menu-wrap" ref={hubMenuWrapRef}>
                <button
                  id="hubMoreMenuBtn"
                  data-testid="hg-hub-more-btn"
                  type="button"
                  className="hg-btn hg-btn-glass hg-btn-topbar-compact"
                  aria-haspopup="menu"
                  aria-expanded={hubMenuOpen}
                  aria-label="更多操作"
                  onClick={() => setHubMenuOpen((prev) => !prev)}
                >
                  <HyperGlassIcon name="menu-lines" size={18} />
                </button>

                {hubMenuOpen && (
                  <div
                    className="hg-topbar-menu-popover"
                    role="menu"
                    aria-label="插件中心更多操作"
                    data-testid="hg-hub-more-menu"
                  >
                    <div className="hg-menu-theme-section">
                      <div className="hg-menu-section-label">主题切换</div>
                      <ThemeSwitch className="hg-menu-theme-switch" />
                    </div>

                    {marketVisible && (
                      <>
                        <div className="hg-card-menu-divider" role="separator" />
                        <button
                          type="button"
                          role="menuitem"
                          className="hg-card-menu-item"
                          onClick={() => { setHubMenuOpen(false); setManualInstallOpen(true); }}
                        >
                          <HyperGlassIcon name="download-install" size={15} />
                          <span>手动安装</span>
                        </button>
                        <button type="button" role="menuitem" className="hg-card-menu-item"
                          onClick={() => { setHubMenuOpen(false); setSourcesOpen(true); }}>
                          <HyperGlassIcon name="download-install" size={15} /><span>软件源</span>
                        </button>
                        <button
                          id="diagnosticsBtn"
                          type="button"
                          role="menuitem"
                          className="hg-card-menu-item"
                          onClick={() => {
                            setHubMenuOpen(false);
                            handleOpenDiagnostics('hubMoreMenuBtn');
                          }}
                        >
                          <HyperGlassIcon name="diagnostics" size={15} />
                          <span>导出诊断信息</span>
                        </button>
                        <button
                          type="button"
                          role="menuitem"
                          className="hg-card-menu-item"
                          onClick={() => {
                            setHubMenuOpen(false);
                            setAboutOpen(true);
                          }}
                        >
                          <HyperGlassIcon name="info-circle" size={15} />
                          <span>关于</span>
                        </button>
                      </>
                    )}

                    {marketVisible && capabilities.entryMode === 'lan-direct' && sessionToken && !isPreview && (
                      <button
                        id="changeLanPasswordBtn"
                        type="button"
                        role="menuitem"
                        className="hg-card-menu-item"
                        onClick={() => {
                          setHubMenuOpen(false);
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
                      Boolean(sessionToken) &&
                      !isPreview && (
                        <>
                          <div className="hg-card-menu-divider" role="separator" />
                          <button
                            id="lanLogoutBtn"
                            type="button"
                            role="menuitem"
                            className="hg-card-menu-item hg-card-menu-item-danger"
                            onClick={() => {
                              setHubMenuOpen(false);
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

      <main className="hg-main">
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
              {capabilities.entryMode === 'lan-direct' ? (
                <span className="hg-status-chip">已通过管理员会话认证</span>
              ) : null}
              {isPreview ? <span className="hg-status-chip">只读预览模式</span> : null}
            </section>

            {catalog.sourceError && <p className="hg-source-error" role="status">{catalog.sourceError}</p>}
            {visibleHubOperations.length > 0 ? (
              <section
                className="hg-workbench-stack"
                style={{ marginBottom: 14 }}
                aria-label="插件后台操作进度"
                data-testid="hub-operations-strip"
              >
                {visibleHubOperations.map((op) => (
                  <OperationProgressCard
                    key={op.operationId}
                    operation={displayHubOperation(op)}
                    onDismiss={handleDismissHubOperation}
                    testId={`hub-operation-card-${op.target || op.kind}`}
                  />
                ))}
              </section>
            ) : null}
          </>
        )}

        {view === 'login' || view === 'reset' || view === 'setup' ? (
          <LanPasswordPage
            key={view}
            view={view}
            busy={authBusy}
            error={authError}
            onSubmit={view === 'login' ? handleLanLogin : handlePasswordReset}
            onCancel={() => { setAuthError(null); setView('market'); }}
          />
        ) : (
          <>
            {/* Filter & Search Toolbar */}
            {marketVisible && (
              <div className="hg-toolbar-row">
                <SegmentedControl
                  options={categoryOptions}
                  value={activeCategory}
                  onChange={setActiveCategory}
                  ariaLabel="插件分类筛选"
                />

                <div className="hg-search-wrap">
                  <span className="hg-search-icon" aria-hidden="true">
                    <HyperGlassIcon name="search" size={16} />
                  </span>
                  <input
                    type="search"
                    className="hg-search-input"
                    aria-label="搜索插件名称、ID、功能或端口"
                    placeholder="搜索插件名称、ID、功能或端口…"
                    value={searchQuery}
                    onChange={(e) => setSearchQuery(e.target.value)}
                  />
                  {searchQuery && (
                    <button
                      type="button"
                      className="hg-search-clear"
                      aria-label="清除搜索关键词"
                      onClick={() => setSearchQuery('')}
                    >
                      <HyperGlassIcon name="close" size={14} />
                    </button>
                  )}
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
              <section className="hg-state-panel" aria-live="polite">
                <p>没有找到匹配的插件条目。</p>
                {(activeCategory !== 'all' || searchQuery) && (
                  <button
                    type="button"
                    className="hg-btn hg-btn-glass"
                    style={{ marginTop: 12 }}
                    onClick={() => {
                      setActiveCategory('all');
                      setSearchQuery('');
                    }}
                  >
                    显示全部插件
                  </button>
                )}
              </section>
            ) : (
              <section aria-label="插件列表">
                <div id="pluginGrid" className="hg-plugin-grid" aria-live="polite">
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
                        onToggleProjection={(target, nextEnabled) => void handleToggleProjection(target, nextEnabled)}
                        onOpenInfo={(target, triggerId) => void handleOpenPluginInfo(target, triggerId)}
                        onOpenPlugin={(target) => void handleOpenPlugin(target)}
                        onShowSignature={showToast}
                      />
                    );
                  })}
                </div>
              </section>
            )}
          </>
        )}
      </main>

      {marketVisible && sourcesOpen && <MarketSourcesDialog hubUrl={hubUrl} buildHeaders={buildAuthedHeaders}
        onAuthExpired={clearAuthSession} refresh={() => void fetchCatalog('refresh')} isPreview={isPreview}
        onClose={() => {setSourcesOpen(false); hubMenuWrapRef.current?.querySelector('button')?.focus();}} />}
      {marketVisible && manualInstallOpen && (
        <ManualInstallDialog
          hubUrl={hubUrl}
          buildHeaders={buildAuthedHeaders}
          operations={hubOperations}
          observe={recordIncomingHubOperation}
          refresh={() => void fetchCatalog('refresh')}
          onAuthExpired={clearAuthSession}
          isPreview={isPreview}
          hostBusy={hasActiveHostLifecycleOp}
          onClose={() => {
            setManualInstallOpen(false);
            hubMenuWrapRef.current?.querySelector('button')?.focus();
          }}
        />
      )}
      {marketVisible && aboutOpen && (
        <HubAboutDialog
          apiUrl={hubUrl('api/hub-update')}
          buildHeaders={buildAuthedHeaders}
          onAuthExpired={clearAuthSession}
          isPreview={isPreview}
          onClose={() => setAboutOpen(false)}
        />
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
            const report = diagnosticsSnapshot?.report;
            return (
              <div className="hg-diagnostics-wrap" data-testid="hg-diagnostics-modal">
                <div className="hg-modal-info-box" style={{ padding: '10px 12px', fontSize: 12.5 }}>
                  {report?.reviewNotice ||
                    '本诊断快照按允许字段白名单实时生成（默认不包含日志），严禁采集密码、Token、Cookie、私钥或 /nas/pool0 用户业务文件。文件仅保存在当前设备本地；公开分享前请先预览并复核。'}
                </div>

                <div className="hg-diagnostics-controls">
                  <label
                    className="hg-check-label hg-diagnostics-toggle"
                    htmlFor="hg-diag-include-logs"
                  >
                    <input
                      id="hg-diag-include-logs"
                      type="checkbox"
                      className="hg-check-input"
                      checked={diagnosticsIncludeLogs}
                      disabled={diagnosticsLoading}
                      onChange={(e) => {
                        const next = e.target.checked;
                        setDiagnosticsIncludeLogs(next);
                        void loadDiagnosticsSnapshot(next);
                      }}
                    />
                    <span className="hg-check-box" aria-hidden="true">
                      {diagnosticsIncludeLogs ? '✓' : ''}
                    </span>
                    <span>附带受管服务最近 60 分钟警告/错误日志（默认关闭，导出前二次脱敏）</span>
                  </label>
                  <button
                    type="button"
                    className="hg-btn hg-btn-glass hg-btn-sm"
                    disabled={diagnosticsLoading}
                    onClick={() => void loadDiagnosticsSnapshot(diagnosticsIncludeLogs)}
                  >
                    <HyperGlassIcon
                      name={diagnosticsLoading ? 'spinner' : 'refresh'}
                      size={14}
                      className={diagnosticsLoading ? 'hg-spin' : ''}
                    />
                    <span>{diagnosticsLoading ? '生成中…' : '重新生成'}</span>
                  </button>
                </div>

                {diagnosticsError && (
                  <div className="hg-modal-danger-box" role="alert">
                    {diagnosticsError}
                  </div>
                )}

                {diagnosticsLoading && !diagnosticsSnapshot ? (
                  <div style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '12px 0' }}>
                    <HyperGlassIcon name="spinner" size={18} className="hg-spin" />
                    <span>正在按白名单采集只读诊断信息…</span>
                  </div>
                ) : diagnosticsSnapshot && report ? (
                  <>
                    <div className="hg-diagnostics-meta tabular-nums">
                      <span>Schema v{report.schemaVersion}</span>
                      <span>体积 {formatDiagnosticsBytes(diagnosticsSnapshot.bytes)} / 512 KiB</span>
                      <span>状态：{Object.entries(report.sectionStatus).map(([k, v]) => `${k}=${v}`).join(' · ')}</span>
                      {report.truncated && (
                        <span style={{ color: 'var(--status-warn-text)', fontWeight: 600 }}>
                          已按安全上限裁剪：{report.truncationReasons.join(', ')}
                        </span>
                      )}
                    </div>
                    <pre
                      className="hg-diagnostics-preview"
                      data-testid="hg-diagnostics-preview"
                    >
                      {diagnosticsSnapshot.text}
                    </pre>
                  </>
                ) : null}
              </div>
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
            const clearingCache = resolveEffectiveBusyAction(pkg.id) === 'cache';
            const st = info.storage;
            return (
              <div className="hg-plugin-info-wrap" data-testid={`hg-plugin-info-modal-${pkg.id}`}>
                <div className="hg-plugin-info-list">
                  <PluginRequirements id={pkg.id} official={pkg.sourceId === 'official' || (!pkg.sourceId && info.signatureStatus === 'official')} extension={info.extension || pkg.extension} />
                  <div className="hg-plugin-info-row">
                    <span>插件名称 / ID</span>
                    <strong className="tabular-nums">
                      {info.name}（{info.id}）
                    </strong>
                  </div>
                  <div className="hg-plugin-info-row">
                    {info.marketPackageAvailable === false ? (
                      <><span>当前版本</span><strong className="tabular-nums">{info.installedVersion}</strong></>
                    ) : (
                      <><span>当前版本 / 仓库版本</span><strong className="tabular-nums">{info.installedVersion || '未安装'} / {info.version}</strong></>
                    )}
                  </div>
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
                      {info.serviceStatus} · 端口 {info.port}
                    </strong>
                  </div>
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

                {info.managed && st ? (
                  <div className="hg-storage-accordion">
                    <button
                      type="button"
                      className="hg-storage-toggle"
                      data-testid={`hg-storage-toggle-${pkg.id}`}
                      aria-expanded={storageExpanded}
                      onClick={() => setStorageExpanded((prev) => !prev)}
                    >
                      <span>
                        <strong>存储占用</strong>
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
                        <div className="hg-storage-item">
                          <div>
                            <strong>插件本体</strong>
                          </div>
                          <span className="tabular-nums">{formatStorageBytes(st.appBytes)}</span>
                        </div>
                        <div className="hg-storage-item">
                          <div>
                            <strong>用户数据（配置与状态）</strong>
                          </div>
                          <span className="tabular-nums">{formatStorageBytes(st.dataBytes)}</span>
                        </div>
                        <div className="hg-storage-item">
                          <div>
                            <strong>缓存</strong>
                          </div>
                          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                            <span className="tabular-nums">{formatStorageBytes(st.cacheBytes)}</span>
                            <button
                              type="button"
                              className="hg-btn hg-btn-glass hg-btn-sm"
                              data-testid={`hg-clear-cache-btn-${pkg.id}`}
                              disabled={!info.canClearCache || clearingCache || st.cacheBytes <= 0 || isPreview}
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
                          </div>
                        </div>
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

          const cleanOptions = getUninstallCleanOptions(pkg.id);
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
                    <label
                      key={opt.mode}
                      htmlFor={radioId}
                      style={{
                        position: 'relative',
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
                        cursor: isModalBusy ? 'not-allowed' : 'pointer',
                        fontSize: 13,
                        lineHeight: 1.45,
                      }}
                    >
                      <input
                        id={radioId}
                        type="radio"
                        name={`uninstall-clean-mode-${pkg.id}`}
                        value={opt.mode}
                        checked={selected}
                        disabled={isModalBusy}
                        onChange={() => setUninstallCleanMode(opt.mode)}
                        className="hg-check-input"
                      />
                      <span className="hg-radio-box" aria-hidden="true">
                        <span className="hg-radio-dot" />
                      </span>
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
                    </label>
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
                  disabled={diagnosticsLoading}
                  onClick={onRequestClose}
                >
                  关闭
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-glass"
                  disabled={diagnosticsLoading || !diagnosticsSnapshot}
                  onClick={() => void handleCopyDiagnostics()}
                >
                  <HyperGlassIcon name="copy" size={15} />
                  <span>复制内容</span>
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-primary"
                  data-testid="hg-diagnostics-download-btn"
                  disabled={diagnosticsLoading || !diagnosticsSnapshot}
                  onClick={handleDownloadDiagnostics}
                >
                  <HyperGlassIcon name="download-install" size={15} />
                  <span>下载诊断文件 (.json)</span>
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

      {/* Toast Notification Banner (fallback when #toastBanner is not in host HTML) */}
      {toastMessage &&
        (typeof document === 'undefined' || !document.getElementById('toastBanner')) && (
          <div className="hg-toast-banner" role="status" aria-live="polite">
            <HyperGlassIcon name="shield-check" size={18} />
            <span>{toastMessage}</span>
          </div>
        )}
    </div>
  );
};

export function App(): React.ReactElement {
  return (
    <ThemeProvider>
      <HubStoreScreen />
    </ThemeProvider>
  );
}

export default App;
