import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import App from '../../frontend/src/App';
import { DeviceManagerApp } from '../../frontend/src/DeviceManagerApp';
import { ThemeProvider, ThemeSwitch } from '../../frontend/src/components/ThemeProvider';
import { ToastBanner } from '../../frontend/src/components/ToastBanner';
import { HyperGlassModal } from '../../frontend/src/components/HyperGlassModal';
import {
  TOAST_AUTO_DISMISS_MS,
  type GlobalToastHost,
  type ToastOptions,
  type ToastTone,
} from '../../frontend/src/lib/notificationCenter';
import { formatOpenModeLabel } from '../../frontend/src/lib/webApps';
import { CloudSyncWorkbench } from '../../frontend/src/workbenches/CloudSyncWorkbench';
import { DockerWorkbench } from '../../frontend/src/workbenches/DockerWorkbench';
import { DownloadWorkbench } from '../../frontend/src/workbenches/DownloadWorkbench';
import { MiCloudBackupWorkbench } from '../../frontend/src/workbenches/MiCloudBackupWorkbench';
import { NvrWorkbench } from '../../frontend/src/workbenches/NvrWorkbench';
import { PcBackupWorkbench } from '../../frontend/src/workbenches/PcBackupWorkbench';
import { SongloftWorkbench } from '../../frontend/src/workbenches/SongloftWorkbench';
import { WebdavWorkbench } from '../../frontend/src/workbenches/WebdavWorkbench';
import { WorkbenchShell, type StandaloneWorkbenchMeta } from '../../frontend/src/workbenches/WorkbenchShell';
import type { DeveloperModeState } from '../../frontend/src/lib/developerModeState';
import type { DemoBackendRouter } from './mocks/router';
import { parseHashRoute, DEMO_ROUTE_NAV_ITEMS, type DemoRouteId } from './routes';
import {
  resolveDemoImageDataUrl,
  restoreDemoHubSession,
  syncDemoWorkbenchContexts,
  type DemoWebAppPreview,
} from './runtime/installDemoRuntime';
import { HUB_ICON_DATA_URL, PLUGIN_ICON_DATA_URLS } from './shims/demoAssets';

export { parseHashRoute, type DemoRouteId } from './routes';

const WORKBENCH_METAS: Record<Exclude<DemoRouteId, 'market' | 'devicemanager'>, StandaloneWorkbenchMeta> = {
  dockerctl: { pluginId: 'dockerctl', label: 'Docker 容器管理', icon: 'docker-box', port: 9302 },
  nvr: { pluginId: 'nvr', label: '摄像头录像', icon: 'camera-video', port: 18124 },
  songloft: { pluginId: 'songloft', label: '小爱点歌台', icon: 'plugin-media', port: 18127 },
  pcbackup: { pluginId: 'pcbackup', label: 'PC 增量备份', icon: 'pc-sync', port: 9303 },
  webdav: { pluginId: 'webdav', label: 'WebDAV 文件桥', icon: 'webdav-lock', port: 18120 },
  qbittorrent: { pluginId: 'qbittorrent', label: 'qBittorrent 下载', icon: 'plugin-download', port: 18122 },
  motrix: { pluginId: 'motrix', label: 'Motrix 下载', icon: 'plugin-download', iconFile: 'icon.png', port: 18123 },
  '115sync': { pluginId: '115sync', label: '115 云备份', icon: 'plugin-backup', port: 18115 },
  aliyundrivesync: { pluginId: 'aliyundrivesync', label: '阿里云盘备份', icon: 'plugin-backup', port: 18117 },
  micloudbackup: { pluginId: 'micloudbackup', label: '小米云备份', icon: 'plugin-backup', port: 18128 },
};

function detectDemoMode(): 'online' | 'offline' {
  if (typeof document === 'undefined') return 'online';
  const mode = document.documentElement.dataset.demoMode || document.body?.dataset.demoMode;
  if (mode === 'offline') return 'offline';
  if (typeof window !== 'undefined' && window.location?.protocol === 'file:') {
    return 'offline';
  }
  return 'online';
}

export interface DemoNoticeEvent {
  id: number;
  message: string;
}

export interface DemoAppProps {
  router: DemoBackendRouter;
  externalNotice?: DemoNoticeEvent | null;
  webAppPreview?: DemoWebAppPreview | null;
  onCloseWebAppPreview?: () => void;
}

export const DemoApp: React.FC<DemoAppProps> = ({
  router,
  externalNotice,
  webAppPreview,
  onCloseWebAppPreview,
}) => {
  const [route, setRoute] = useState<DemoRouteId>(() =>
    typeof window !== 'undefined' ? parseHashRoute(window.location.hash) : 'market',
  );
  const [resetEpoch, setResetEpoch] = useState(0);
  const [devModeState, setDevModeState] = useState<DeveloperModeState>(() =>
    router.hubStore.getDeveloperModeState(),
  );
  useEffect(() => {
    setDevModeState(router.hubStore.getDeveloperModeState());
    return router.hubStore.subscribeDeveloperMode((nextState) => {
      setDevModeState(nextState);
    });
  }, [router]);
  const [collapsed, setCollapsed] = useState(() =>
    typeof window !== 'undefined' && typeof window.matchMedia === 'function'
      ? window.matchMedia('(max-width: 360px)').matches
      : false,
  );
  const manualCollapseRef = useRef(false);
  const [fallbackToast, setFallbackToast] = useState<{
    message: string | null;
    tone: ToastTone;
    key: number;
  }>({
    message: null,
    tone: 'info',
    key: 0,
  });
  const fallbackTimerRef = useRef<number | null>(null);
  const pendingResetToastRef = useRef<string | null>(null);
  const demoMode = useMemo(() => detectDemoMode(), []);

  const dismissFallbackToast = useCallback(() => {
    if (fallbackTimerRef.current !== null && typeof window !== 'undefined') {
      window.clearTimeout(fallbackTimerRef.current);
      fallbackTimerRef.current = null;
    }
    setFallbackToast((prev) => (prev.message === null ? prev : { ...prev, message: null }));
  }, []);

  const dispatchUnifiedToast = useCallback(
    (message: string, options?: ToastOptions) => {
      const clean = String(message ?? '').trim();
      if (!clean) {
        return;
      }
      const tone: ToastTone = options?.tone ?? 'info';
      if (typeof window !== 'undefined') {
        const globalToast = (window as unknown as GlobalToastHost).__hgShowToast;
        if (typeof globalToast === 'function') {
          dismissFallbackToast();
          globalToast(clean, options);
          return;
        }
        if (fallbackTimerRef.current !== null) {
          window.clearTimeout(fallbackTimerRef.current);
        }
        fallbackTimerRef.current = window.setTimeout(() => {
          fallbackTimerRef.current = null;
          setFallbackToast((prev) => (prev.message === null ? prev : { ...prev, message: null }));
        }, TOAST_AUTO_DISMISS_MS);
      }
      setFallbackToast((prev) => ({ message: clean, tone, key: prev.key + 1 }));
    },
    [dismissFallbackToast],
  );

  useEffect(() => {
    if (externalNotice?.message) {
      dispatchUnifiedToast(externalNotice.message);
    }
  }, [externalNotice?.id, externalNotice?.message, dispatchUnifiedToast]);

  useEffect(() => {
    if (pendingResetToastRef.current) {
      const msg = pendingResetToastRef.current;
      pendingResetToastRef.current = null;
      dispatchUnifiedToast(msg);
    }
  }, [resetEpoch, dispatchUnifiedToast]);

  useEffect(() => {
    if (typeof document === 'undefined') return;
    let title = '小米 NAS 社区插件中心 · 交互演示';
    let href = HUB_ICON_DATA_URL;
    let type = 'image/png';
    if (route === 'devicemanager') {
      title = '设备管家 · 交互演示';
      href = PLUGIN_ICON_DATA_URLS.devicemanager ?? HUB_ICON_DATA_URL;
      type = 'image/svg+xml';
    } else if (route !== 'market') {
      const meta = WORKBENCH_METAS[route];
      title = `${meta.label} · 交互演示`;
      href = PLUGIN_ICON_DATA_URLS[meta.pluginId] ?? HUB_ICON_DATA_URL;
      type = meta.pluginId === 'motrix' ? 'image/png' : 'image/svg+xml';
    }
    document.title = title;
    let iconLink = document.querySelector('link[rel~="icon"]') as HTMLLinkElement | null;
    if (!iconLink && document.head) {
      iconLink = document.createElement('link');
      iconLink.rel = 'icon';
      document.head.appendChild(iconLink);
    }
    if (iconLink) {
      iconLink.type = type;
      iconLink.href = href;
    }
  }, [route]);

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
      return undefined;
    }
    const mql = window.matchMedia('(max-width: 360px)');
    const handleChange = (event: MediaQueryListEvent) => {
      if (!manualCollapseRef.current) {
        setCollapsed(event.matches);
      }
    };
    if (!manualCollapseRef.current) {
      setCollapsed(mql.matches);
    }
    if (typeof mql.addEventListener === 'function') {
      mql.addEventListener('change', handleChange);
      return () => mql.removeEventListener('change', handleChange);
    }
    mql.addListener(handleChange);
    return () => mql.removeListener(handleChange);
  }, []);

  useEffect(() => {
    if (typeof window === 'undefined') return undefined;
    if (!window.location.hash) {
      window.history.replaceState(null, '', '#/market');
    }
    const onHashChange = () => {
      setRoute(parseHashRoute(window.location.hash));
    };
    window.addEventListener('hashchange', onHashChange);
    return () => {
      window.removeEventListener('hashchange', onHashChange);
      if (fallbackTimerRef.current !== null) {
        window.clearTimeout(fallbackTimerRef.current);
      }
    };
  }, []);

  const navigateTo = useCallback((next: DemoRouteId) => {
    if (typeof window !== 'undefined') {
      const targetHash = `#/${next}`;
      if (window.location.hash !== targetHash) {
        window.location.hash = targetHash;
      }
    }
    setRoute(next);
  }, []);

  const handleReset = () => {
    router.reset();
    restoreDemoHubSession();
    syncDemoWorkbenchContexts();
    pendingResetToastRef.current = '已恢复全部默认演示数据';
    setResetEpoch((n) => n + 1);
  };

  const renderActiveStage = () => {
    const viewKey = `${route}:${resetEpoch}`;
    if (route === 'market') {
      return <App key={viewKey} />;
    }
    if (route === 'devicemanager') {
      return (
        <DeviceManagerApp
          key={viewKey}
          context={{
            basePath: '/demo/devicemanager',
            session: 'demo-dm-session',
            csrf: 'demo-dm-csrf',
            onReturn: () => navigateTo('market'),
          }}
        />
      );
    }
    const meta = WORKBENCH_METAS[route];
    const renderWorkbench = () => {
      switch (route) {
        case 'dockerctl':
          return <DockerWorkbench />;
        case 'nvr':
          return <NvrWorkbench />;
        case 'songloft':
          return <SongloftWorkbench />;
        case 'pcbackup':
          return <PcBackupWorkbench />;
        case 'webdav':
          return <WebdavWorkbench />;
        case 'qbittorrent':
        case 'motrix':
          return <DownloadWorkbench providerId={route} />;
        case '115sync':
        case 'aliyundrivesync':
          return <CloudSyncWorkbench providerId={route} />;
        case 'micloudbackup':
          return <MiCloudBackupWorkbench />;
      }
    };
    return (
      <WorkbenchShell key={viewKey} meta={meta} onReturn={() => navigateTo('market')}>
        {renderWorkbench()}
      </WorkbenchShell>
    );
  };

  return (
    <ThemeProvider>
      <div className="demo-root" data-testid="demo-root" data-demo-mode={demoMode}>
        {!collapsed ? (
          <nav className="demo-bar" aria-label="演示视图切换栏" data-testid="demo-toolbar">
            <div className="demo-bar-meta">
              <span className="demo-badge" data-testid="demo-mode-badge">
                {demoMode === 'offline' ? '离线交互体验包 · 本地运行' : '在线交互演示 · 内存沙箱'}
              </span>
            </div>

            <div className="demo-bar-nav" role="navigation" aria-label="插件视图快捷导航">
              {DEMO_ROUTE_NAV_ITEMS.map((item) => {
                const active = route === item.id;
                return (
                  <button
                    key={item.id}
                    type="button"
                    className={`demo-route-chip${active ? ' is-active' : ''}`}
                    aria-current={active ? 'page' : undefined}
                    data-demo-nav={item.id}
                    onClick={() => navigateTo(item.id)}
                  >
                    {item.label}
                  </button>
                );
              })}
            </div>

            <div className="demo-bar-actions">
              <ThemeSwitch />
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                data-testid="demo-reset-btn"
                onClick={handleReset}
              >
                重置数据
              </button>
              {demoMode === 'online' ? (
                <a
                  className="hg-btn hg-btn-sm hg-btn-primary"
                  href="./xiaomi-nas-plugin-hub-demo-offline.zip"
                  download="xiaomi-nas-plugin-hub-demo-offline.zip"
                  data-testid="demo-download-offline-btn"
                >
                  下载离线体验包
                </a>
              ) : null}
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                data-testid="demo-collapse-btn"
                onClick={() => {
                  manualCollapseRef.current = true;
                  setCollapsed(true);
                }}
              >
                收起
              </button>
            </div>
          </nav>
        ) : (
          <button
            type="button"
            className="hg-btn hg-btn-glass hg-btn-sm demo-bar-pill"
            data-testid="demo-expand-btn"
            onClick={() => {
              manualCollapseRef.current = true;
              setCollapsed(false);
            }}
          >
            展开演示导航
          </button>
        )}

        <div className="demo-stage" data-testid={`demo-stage-${route}`}>
          {renderActiveStage()}
        </div>

        {route === 'market' && devModeState === 'PENDING' ? (
          <button
            type="button"
            className="hg-btn hg-btn-primary hg-btn-sm demo-ssh-approve-pill"
            data-testid="demo-approve-dev-mode-btn"
            onClick={() => {
              router.hubStore.approveDeveloperModeForDemo();
              dispatchUnifiedToast(
                '演示模式：已模拟 root SSH 批准开发者模式，请点击弹窗内「刷新状态」同步。',
              );
            }}
          >
            模拟 SSH 批准（开发模式）
          </button>
        ) : null}

        <HyperGlassModal
          isOpen={Boolean(webAppPreview)}
          modalId="demo-webapp-preview"
          dialogTestId="demo-webapp-preview-dialog"
          closeTestId="demo-preview-close-btn"
          closeAriaLabel="关闭模拟预览"
          onClose={() => onCloseWebAppPreview?.()}
          title={
            webAppPreview ? (
              <span className="demo-preview-title-wrap">
                <img
                  className="demo-preview-icon"
                  src={resolveDemoImageDataUrl(
                    webAppPreview.card?.iconUrl || 'catalog/icons/dockerctl.png',
                    {
                      hubIconDataUrl: HUB_ICON_DATA_URL,
                      pluginIconDataUrls: PLUGIN_ICON_DATA_URLS,
                      resolveWebAppIcon: (key) => router.hubStore.getWebAppIconDataUrl(key),
                    },
                  )}
                  alt=""
                />
                <span className="demo-preview-title-row">
                  <span>模拟打开「{webAppPreview.title}」</span>
                  <span className="demo-preview-badge">
                    {webAppPreview.channel === 'proxy'
                      ? '内嵌反代预览 · :443 同源反代'
                      : '局域网直连 · 独立端口'}
                  </span>
                </span>
              </span>
            ) : (
              '模拟预览'
            )
          }
          subtitle={webAppPreview?.card?.summary || '自定义 Docker / 本地 Web 应用入口'}
          footer={
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              data-testid="demo-preview-confirm-close-btn"
              onClick={() => onCloseWebAppPreview?.()}
            >
              关闭
            </button>
          }
        >
          {webAppPreview ? (
            <div className="demo-preview-body">
              <div className="demo-preview-chrome">
                <span className="demo-preview-status-pill">200 OK</span>
                <code className="demo-preview-url">{webAppPreview.simulatedRealUrl}</code>
              </div>

              <div className="hg-modal-info-box">
                <strong>当前为浏览器内存沙箱演示</strong>
                ：演示站没有运行宿主机 <code>127.0.0.1</code> Docker 容器与本地反向代理网关，因此在此展示实机跳转预览。部署到真实小米 NAS 后，点击该按钮将直接在新标签页打开对应的 Web 应用。
              </div>

              <dl className="demo-preview-meta">
                {webAppPreview.key ? (
                  <>
                    <dt>原生入口键</dt>
                    <dd>
                      <code>{webAppPreview.key}</code>
                    </dd>
                  </>
                ) : null}
                <dt>宿主机回环目标</dt>
                <dd>
                  <code>{webAppPreview.targetUrl}</code>
                </dd>
                {webAppPreview.openMode ? (
                  <>
                    <dt>接入模式</dt>
                    <dd>{formatOpenModeLabel(webAppPreview.openMode)}</dd>
                  </>
                ) : null}
                <dt>实机访问地址</dt>
                <dd>
                  <code>{webAppPreview.simulatedRealUrl}</code>
                </dd>
              </dl>
            </div>
          ) : null}
        </HyperGlassModal>

        <ToastBanner
          message={fallbackToast.message}
          toastKey={fallbackToast.key}
          tone={fallbackToast.tone}
          onDismiss={dismissFallbackToast}
        />
      </div>
    </ThemeProvider>
  );
};
