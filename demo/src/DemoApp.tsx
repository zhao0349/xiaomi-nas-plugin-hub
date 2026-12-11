import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import App from '../../frontend/src/App';
import { DeviceManagerApp } from '../../frontend/src/DeviceManagerApp';
import { ThemeProvider, ThemeSwitch } from '../../frontend/src/components/ThemeProvider';
import { HyperGlassIcon } from '../../frontend/src/components/HyperGlassIcon';
import { formatOpenModeLabel } from '../../frontend/src/lib/webApps';
import { CloudSyncWorkbench } from '../../frontend/src/workbenches/CloudSyncWorkbench';
import { DockerWorkbench } from '../../frontend/src/workbenches/DockerWorkbench';
import { DownloadWorkbench } from '../../frontend/src/workbenches/DownloadWorkbench';
import { NvrWorkbench } from '../../frontend/src/workbenches/NvrWorkbench';
import { PcBackupWorkbench } from '../../frontend/src/workbenches/PcBackupWorkbench';
import { SongloftWorkbench } from '../../frontend/src/workbenches/SongloftWorkbench';
import { WebdavWorkbench } from '../../frontend/src/workbenches/WebdavWorkbench';
import { WorkbenchShell, type StandaloneWorkbenchMeta } from '../../frontend/src/workbenches/WorkbenchShell';
import type { DemoBackendRouter } from './mocks/router';
import { DEMO_ROUTE_NAV_ITEMS, parseHashRoute, type DemoRouteId } from './routes';
import { resolveDemoImageDataUrl, syncDemoWorkbenchContexts, type DemoWebAppPreview } from './runtime/installDemoRuntime';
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
  const [collapsed, setCollapsed] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const noticeTimerRef = useRef<number | null>(null);
  const demoMode = useMemo(() => detectDemoMode(), []);

  const showToast = useCallback((message: string) => {
    setNotice(message);
    if (typeof window !== 'undefined') {
      if (noticeTimerRef.current !== null) {
        window.clearTimeout(noticeTimerRef.current);
      }
      noticeTimerRef.current = window.setTimeout(() => {
        setNotice(null);
      }, 4200);
    }
  }, []);

  useEffect(() => {
    if (externalNotice?.message) {
      showToast(externalNotice.message);
    }
  }, [externalNotice?.id, externalNotice?.message, showToast]);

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
    if (!webAppPreview || !onCloseWebAppPreview || typeof window === 'undefined') {
      return undefined;
    }
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        onCloseWebAppPreview();
      }
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [webAppPreview, onCloseWebAppPreview]);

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
      if (noticeTimerRef.current !== null) {
        window.clearTimeout(noticeTimerRef.current);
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
    syncDemoWorkbenchContexts();
    setResetEpoch((n) => n + 1);
    showToast('已恢复全部默认演示数据');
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
                onClick={() => setCollapsed(true)}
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
            onClick={() => setCollapsed(false)}
          >
            展开演示导航
          </button>
        )}

        <div className="demo-stage" data-testid={`demo-stage-${route}`}>
          {renderActiveStage()}
        </div>

        {webAppPreview ? (
          <div
            className="demo-preview-backdrop"
            role="presentation"
            onClick={(event) => {
              if (event.target === event.currentTarget) {
                onCloseWebAppPreview?.();
              }
            }}
          >
            <div
              className="demo-preview-dialog"
              role="dialog"
              aria-modal="true"
              aria-labelledby="demo-preview-dialog-title"
              data-testid="demo-webapp-preview-dialog"
            >
              <div className="demo-preview-head">
                <div className="demo-preview-title-wrap">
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
                  <div className="demo-preview-title-copy">
                    <div className="demo-preview-title-row">
                      <h2 id="demo-preview-dialog-title">模拟打开「{webAppPreview.title}」</h2>
                      <span className="demo-preview-badge">
                        {webAppPreview.channel === 'proxy'
                          ? '内嵌反代预览 · :443 同源反代'
                          : '局域网直连 · 独立端口'}
                      </span>
                    </div>
                    <p className="demo-preview-subtitle">
                      {webAppPreview.card?.summary || '自定义 Docker / 本地 Web 应用入口'}
                    </p>
                  </div>
                </div>
                <button
                  type="button"
                  className="hg-btn hg-btn-ghost hg-btn-sm demo-preview-close"
                  aria-label="关闭模拟预览"
                  data-testid="demo-preview-close-btn"
                  onClick={() => onCloseWebAppPreview?.()}
                >
                  <HyperGlassIcon name="close" size={16} />
                </button>
              </div>

              <div className="demo-preview-chrome">
                <span className="demo-preview-status-pill">200 OK</span>
                <code className="demo-preview-url">{webAppPreview.simulatedRealUrl}</code>
              </div>

              <div className="demo-preview-body">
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

              <div className="demo-preview-foot">
                <button
                  type="button"
                  className="hg-btn hg-btn-primary"
                  data-testid="demo-preview-confirm-close-btn"
                  onClick={() => onCloseWebAppPreview?.()}
                >
                  关闭
                </button>
              </div>
            </div>
          </div>
        ) : null}

        {notice ? (
          <div className="demo-toast" role="status" data-testid="demo-toast">
            {notice}
          </div>
        ) : null}
      </div>
    </ThemeProvider>
  );
};
