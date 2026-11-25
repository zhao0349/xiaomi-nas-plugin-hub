import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  buildHubResourceUrl,
  buildLanLoginPayload,
  detectRuntimeCapabilities,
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
  formatUninstallSuccessToast,
  getUninstallCleanOptions,
  type CatalogPackage,
  type CatalogPayload,
  type PluginCleanMode,
} from './lib/pluginCardState';
import { HyperGlassIcon } from './components/HyperGlassIcon';
import { ThemeProvider, ThemeSwitch } from './components/ThemeProvider';
import { SegmentedControl, type SegmentedOption } from './components/SegmentedControl';
import { ModalStackHost } from './components/ModalStack';
import { PluginCard } from './components/PluginCard';

interface UninstallModalPayload {
  pkg: CatalogPackage;
}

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
  const [requiresLanLogin, setRequiresLanLogin] = useState<boolean>(false);
  const [lanUserId, setLanUserId] = useState<string>('u10001');
  const [lanAdminToken, setLanAdminToken] = useState<string>('');
  const [lanLoginBusy, setLanLoginBusy] = useState<boolean>(false);
  const [lanLoginError, setLanLoginError] = useState<string | null>(null);

  const [activeCategory, setActiveCategory] = useState<string>('all');
  const [searchQuery, setSearchQuery] = useState<string>('');
  const [busyByPluginId, setBusyByPluginId] = useState<Record<string, 'install' | 'uninstall'>>({});
  const [toastMessage, setToastMessage] = useState<string | null>(null);
  const toastTimerRef = useRef<number | null>(null);

  const [modalState, setModalState] = useState<ModalStackState<UninstallModalPayload>>(
    () => createModalStackState<UninstallModalPayload>(),
  );
  const [uninstallCleanMode, setUninstallCleanMode] = useState<PluginCleanMode>('none');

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
      setSessionToken('');
      setCsrfToken('');
      setModalState(createModalStackState<UninstallModalPayload>());
      setUninstallCleanMode('none');
      setRequiresLanLogin(true);
      if (message !== undefined) {
        setErrorMessage(message);
      }
    },
    [hubPrefix],
  );

  const fetchCatalog = useCallback(
    async (isBackgroundRefresh = false, overrideSessionToken?: string) => {
      const reqSeq = ++catalogSeqRef.current;
      catalogAbortRef.current?.abort();
      const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
      catalogAbortRef.current = controller;

      if (isBackgroundRefresh) {
        setRefreshing(true);
      } else {
        setLoading(true);
      }
      setErrorMessage(null);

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
          error?: string;
        } | null;

        if (reqSeq !== catalogSeqRef.current) {
          return;
        }

        if (resp.status === 401) {
          clearAuthSession(body?.error || '需要验证管理员身份以访问插件中心');
          return;
        }

        if (!resp.ok || !body?.ok || !body.catalog) {
          throw new Error(body?.error || `无法加载插件目录 (${resp.status})`);
        }

        setRequiresLanLogin(false);
        setCatalog(body.catalog);
        setIsPreview(Boolean(body.preview));
      } catch (err) {
        if (controller?.signal.aborted || reqSeq !== catalogSeqRef.current) {
          return;
        }
        const msg = err instanceof Error ? err.message : '加载插件目录失败';
        setErrorMessage(msg);
        if (isBackgroundRefresh) {
          showToast(msg);
        }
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
    void fetchCatalog(false);
    return () => {
      catalogSeqRef.current += 1;
      catalogAbortRef.current?.abort();
      catalogAbortRef.current = null;
    };
  }, [fetchCatalog]);

  const handleLanLogin = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const loginPayload = buildLanLoginPayload(lanUserId, lanAdminToken);
    if (!loginPayload) {
      setLanLoginError('请输入 NAS 管理员账号 ID 与管理令牌');
      return;
    }

    setLanLoginBusy(true);
    setLanLoginError(null);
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

      if (!resp.ok || !body?.ok || !body.sessionToken || !body.csrfToken) {
        let errMsg = body?.error || '登录验证失败，请核对账号白名单与管理令牌';
        if (
          body?.errorCode === 'LOGIN_RATE_LIMITED' &&
          body?.rateLimitScope === 'global' &&
          !errMsg.includes('小米')
        ) {
          errMsg += '（也可直接从小米智能存储 App 进入插件中心）';
        }
        throw new Error(errMsg);
      }

      document
        .querySelector('meta[name="session-token"]')
        ?.setAttribute('content', body.sessionToken);
      document
        .querySelector('meta[name="csrf-token"]')
        ?.setAttribute('content', body.csrfToken);
      try {
        window.sessionStorage.setItem(getStorageKey('session', hubPrefix), body.sessionToken);
        window.sessionStorage.setItem(getStorageKey('csrf', hubPrefix), body.csrfToken);
      } catch {
        // Ignore storage errors
      }
      sessionTokenRef.current = body.sessionToken;
      csrfTokenRef.current = body.csrfToken;
      setSessionToken(body.sessionToken);
      setCsrfToken(body.csrfToken);
      setLanAdminToken('');
      setRequiresLanLogin(false);
      showToast('已通过局域网管理认证');
      await fetchCatalog(false, body.sessionToken);
    } catch (err) {
      setLanLoginError(err instanceof Error ? err.message : '认证请求失败');
    } finally {
      setLanLoginBusy(false);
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
        clearAuthSession(outcome.message);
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

  const runPluginMutation = useCallback(
    async (action: 'install' | 'uninstall', pkg: CatalogPackage, cleanMode: PluginCleanMode = 'none') => {
      if (isPreview) {
        showToast('预览模式不会修改真实 NAS 系统');
        return false;
      }

      setBusyByPluginId((prev) => ({ ...prev, [pkg.id]: action }));
      try {
        const headers: Record<string, string> = {
          'Content-Type': 'application/json',
        };
        const activeSession = sessionTokenRef.current || sessionToken;
        const activeCsrf = csrfTokenRef.current || csrfToken;
        if (activeSession) {
          headers['X-Hub-Session'] = activeSession;
        }
        if (activeCsrf) {
          headers['X-CSRF-Token'] = activeCsrf;
        }

        const effectiveCleanMode: PluginCleanMode = action === 'uninstall' ? cleanMode : 'none';
        const resp = await fetch(hubUrl(`api/${action}`), {
          method: 'POST',
          credentials: 'same-origin',
          headers,
          body: JSON.stringify(buildPluginMutationPayload(pkg.id, effectiveCleanMode)),
        });

        const body = (await resp.json().catch(() => null)) as {
          ok?: boolean;
          error?: string;
        } | null;

        if (resp.status === 401) {
          const authMsg = body?.error || '登录会话已失效，请重新验证管理员身份';
          clearAuthSession(authMsg);
          showToast(authMsg);
          return false;
        }

        if (!resp.ok || !body?.ok) {
          throw new Error(body?.error || '操作未完成，请稍后重试');
        }

        showToast(
          action === 'install'
            ? `${pkg.name} 已部署完成`
            : formatUninstallSuccessToast(pkg.name, effectiveCleanMode),
        );
        await fetchCatalog(true);
        return true;
      } catch (err) {
        showToast(err instanceof Error ? err.message : '执行插件操作失败');
        return false;
      } finally {
        setBusyByPluginId((prev) => {
          const next = { ...prev };
          delete next[pkg.id];
          return next;
        });
      }
    },
    [clearAuthSession, csrfToken, fetchCatalog, hubUrl, isPreview, sessionToken, showToast],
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
        payload: { pkg },
      }),
    );
  }, []);

  const handlePopTopModal = useCallback(() => {
    setUninstallCleanMode('none');
    setModalState((prev) => popTopModal(prev));
  }, []);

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

  const topModalEntry = modalState.stack[modalState.stack.length - 1];
  const isModalBusy = Boolean(
    topModalEntry?.payload?.pkg && busyByPluginId[topModalEntry.payload.pkg.id],
  );

  return (
    <div className="hg-app-shell">
      {/* Sticky Top Bar (3-Zone Contract: Brand Wordmark — Metadata Summary — Theme & Refresh Actions) */}
      <header className="hg-topbar">
        <div className="hg-topbar-inner">
          {/* Zone 1: Brand Wordmark */}
          <div className="hg-brand-zone">
            <span className="hg-brand-logo" aria-hidden="true">
              <HyperGlassIcon name="hub-prism" size={20} />
            </span>
            <h1 className="hg-brand-title">小米 NAS 社区插件中心</h1>
          </div>

          {/* Zone 2: Clean Inline Status Summary (Unboxed Typography) */}
          <div className="hg-topbar-meta" aria-live="polite">
            <span className="tabular-nums">
              已安装 {installedCount} / {catalog.packages.length} 款插件
            </span>
            <span className="hg-topbar-sep" aria-hidden="true">·</span>
            <span>ECDSA P-256 签名校验</span>
            <span className="hg-topbar-sep" aria-hidden="true">·</span>
            <span>
              {capabilities.entryMode === 'app-embedded' ? '小米客户端容器' : '局域网直连视图'}
              {isPreview ? '（只读预览）' : ''}
            </span>
          </div>

          {/* Zone 3: Theme Switch + Refresh Action + LAN Logout */}
          <div className="hg-topbar-actions">
            <ThemeSwitch />
            {capabilities.entryMode === 'lan-direct' &&
              !requiresLanLogin &&
              Boolean(sessionToken) &&
              !isPreview && (
                <button
                  id="lanLogoutBtn"
                  type="button"
                  className="hg-btn hg-btn-glass hg-btn-refresh"
                  aria-label="退出登录"
                  onClick={() => void handleLanLogout()}
                >
                  <HyperGlassIcon name="logout" size={15} />
                  <span className="hg-refresh-text">退出登录</span>
                </button>
              )}
            <button
              id="refreshBtn"
              type="button"
              className="hg-btn hg-btn-glass hg-btn-refresh"
              aria-label={refreshing ? '正在刷新状态' : '刷新状态'}
              disabled={loading || refreshing}
              onClick={() => void fetchCatalog(true)}
            >
              <HyperGlassIcon
                name={refreshing ? 'spinner' : 'refresh'}
                size={15}
                className={refreshing ? 'hg-spin' : ''}
              />
              <span className="hg-refresh-text">{refreshing ? '正在刷新…' : '刷新状态'}</span>
            </button>
          </div>
        </div>
      </header>

      <main className="hg-main">
        {/* Single-Line Official App Coexistence Attribution Bar (§7.1) */}
        <section className="hg-coexistence-bar" aria-label="官方应用共存归属说明">
          <div className="hg-coexistence-left">
            <span className="hg-coexistence-icon" aria-hidden="true">
              <HyperGlassIcon name="coexistence-rings" size={16} />
            </span>
            <span className="hg-coexistence-label">官方市场管理：</span>
            <span id="officialAppList" className="hg-coexistence-apps">
              {catalog.officialApps.length > 0
                ? `${catalog.officialApps.map((app) => app.name).join('、')}（只读保留，请前往小米官方应用市场管理）`
                : '未检测到其它已安装官方应用（官方应用安装与更新完全独立保留）'}
            </span>
          </div>
        </section>

        {/* Direct LAN Authentication Form when accessed without App CGI session */}
        {requiresLanLogin ? (
          <section className="hg-lan-auth-card" aria-label="局域网管理员认证">
            <h2 className="hg-modal-title">局域网直连管理员验证</h2>
            <p className="hg-plugin-summary">
              当前通过浏览器直连访问，请验证白名单内的 NAS 管理员账号 ID 与插件中心管理令牌（
              <code>/data/plugin/plugin-hub/admin-token</code>）。
            </p>
            <form onSubmit={(e) => void handleLanLogin(e)} style={{ marginTop: 16 }}>
              <div style={{ marginBottom: 12 }}>
                <label htmlFor="lan-user-id" className="hg-field-label">
                  管理员账号 ID（Owner User ID）
                </label>
                <input
                  id="lan-user-id"
                  type="text"
                  className="hg-text-input"
                  value={lanUserId}
                  onChange={(e) => setLanUserId(e.target.value)}
                  placeholder="例如 u10001"
                  autoComplete="username"
                />
              </div>
              <div style={{ marginBottom: 16 }}>
                <label htmlFor="lan-admin-token" className="hg-field-label">
                  插件中心管理令牌（Admin Token）
                </label>
                <input
                  id="lan-admin-token"
                  type="password"
                  className="hg-text-input"
                  value={lanAdminToken}
                  onChange={(e) => setLanAdminToken(e.target.value)}
                  placeholder="请输入 admin-token 文件内容"
                  autoComplete="current-password"
                />
              </div>
              {lanLoginError && (
                <p style={{ color: 'var(--status-danger-text)', fontSize: 13, marginBottom: 12 }}>
                  {lanLoginError}
                </p>
              )}
              <button
                type="submit"
                className="hg-btn hg-btn-primary hg-btn-full"
                disabled={lanLoginBusy}
              >
                {lanLoginBusy ? '正在验证身份…' : '验证并进入插件中心'}
              </button>
            </form>
          </section>
        ) : (
          <>
            {/* Filter & Search Toolbar */}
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
                  onClick={() => void fetchCatalog(false)}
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
                  {filteredPackages.map((pkg) => (
                    <PluginCard
                      key={pkg.id}
                      pkg={pkg}
                      iconUrl={safeHubIconUrl(pkg.icon)}
                      busyAction={busyByPluginId[pkg.id] ?? null}
                      onInstallOrUpdate={(target) => void runPluginMutation('install', target)}
                      onRequestUninstall={handleRequestUninstall}
                      onOpenPlugin={(target) => void handleOpenPlugin(target)}
                    />
                  ))}
                </div>
              </section>
            )}
          </>
        )}
      </main>

      {/* 3-Zone Multi-Layer ModalStack for Uninstall Confirmation (§3.3) */}
      <ModalStackHost
        stack={modalState.stack}
        lastRestoredTriggerId={modalState.lastRestoredTriggerId}
        onPopTop={handlePopTopModal}
        busy={isModalBusy}
        renderBody={({ entry }) => {
          const pkg = entry.payload?.pkg;
          if (!pkg) {
            return null;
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
                        style={{ marginTop: 3, flexShrink: 0 }}
                      />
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
          const pkg = entry.payload?.pkg;
          if (!pkg) {
            return null;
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
