import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import App from '../../frontend/src/App';
import { DeviceManagerApp } from '../../frontend/src/DeviceManagerApp';
import { ThemeProvider, ThemeSwitch } from '../../frontend/src/components/ThemeProvider';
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
import { syncDemoWorkbenchContexts } from './runtime/installDemoRuntime';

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

export interface DemoAppProps {
  router: DemoBackendRouter;
  externalNotice?: string | null;
}

export const DemoApp: React.FC<DemoAppProps> = ({ router, externalNotice }) => {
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
      }, 2800);
    }
  }, []);

  useEffect(() => {
    if (externalNotice) {
      showToast(externalNotice);
    }
  }, [externalNotice, showToast]);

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

        {notice ? (
          <div className="demo-toast" role="status" data-testid="demo-toast">
            {notice}
          </div>
        ) : null}
      </div>
    </ThemeProvider>
  );
};
