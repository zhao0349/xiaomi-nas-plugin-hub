import React, { useEffect, useState } from 'react';
import { HyperGlassIcon, type HyperGlassIconName } from '../components/HyperGlassIcon';
import { ThemeSwitch } from '../components/ThemeProvider';
import {
  resolveInitialWorkbenchExecutionMode,
  type ManagedM5cPluginId,
  type WorkbenchExecutionMode,
} from '../lib/m5cWorkbenches';
import { CloudSyncWorkbench } from './CloudSyncWorkbench';
import { DockerWorkbench } from './DockerWorkbench';
import { DownloadWorkbench } from './DownloadWorkbench';
import { PcBackupWorkbench } from './PcBackupWorkbench';
import { WebdavWorkbench } from './WebdavWorkbench';

export interface M5cWorkbenchTabMeta {
  id: ManagedM5cPluginId;
  label: string;
  subtitle: string;
  icon: HyperGlassIconName;
  port: number;
}

export const M5C_WORKBENCH_TABS: readonly M5cWorkbenchTabMeta[] = [
  {
    id: 'dockerctl',
    label: 'Docker 容器管理',
    subtitle: '容器生命周期 · 镜像排序 · Compose 编排与日志审计',
    icon: 'docker-box',
    port: 9302,
  },
  {
    id: 'pcbackup',
    label: 'PC 增量备份',
    subtitle: '跨端源目录防呆 · 增量快照 · Type B 完成确认进度条',
    icon: 'pc-sync',
    port: 9303,
  },
  {
    id: 'webdav',
    label: 'WebDAV 同步',
    subtitle: '多连接配置 · 同步方向动态路径对调 · 双层弹窗目录树',
    icon: 'webdav-lock',
    port: 18120,
  },
  {
    id: 'qbittorrent',
    label: 'qBittorrent 下载',
    subtitle: 'BT/PT 磁力种子队列 · 1-Tap 状态筛选 · 步进限速控制',
    icon: 'plugin-download',
    port: 18122,
  },
  {
    id: 'motrix',
    label: 'Motrix 下载',
    subtitle: 'Aria2 多线程 RPC · HyperGlass 双主题桥接 · 分片校验',
    icon: 'plugin-download',
    port: 8080,
  },
  {
    id: '115sync',
    label: '115 云备份',
    subtitle: 'App ID 先验后存 · 扫码静区 · 账号隔离 · 双级原地退出确认',
    icon: 'plugin-backup',
    port: 18115,
  },
  {
    id: 'aliyundrivesync',
    label: '阿里云盘备份',
    subtitle: 'App ID 先验后存 · 扫码静区 · 账号隔离 · 异常分流恢复',
    icon: 'plugin-backup',
    port: 18117,
  },
] as const;

export interface M5cWorkbenchHostProps {
  activePluginId: ManagedM5cPluginId;
  isHubPreview?: boolean;
  initialExecutionMode?: WorkbenchExecutionMode;
  onSelectPluginId: (pluginId: ManagedM5cPluginId) => void;
  onReturnToMarket: () => void;
}

export const M5cWorkbenchHost: React.FC<M5cWorkbenchHostProps> = ({
  activePluginId,
  isHubPreview = false,
  initialExecutionMode,
  onSelectPluginId,
  onReturnToMarket,
}) => {
  const [executionMode, setExecutionMode] = useState<WorkbenchExecutionMode>(() =>
    initialExecutionMode ??
    resolveInitialWorkbenchExecutionMode({
      isHubPreview,
      search: typeof window !== 'undefined' ? window.location.search : '',
    }),
  );

  useEffect(() => {
    if (isHubPreview && initialExecutionMode === undefined) {
      setExecutionMode('demo');
    }
  }, [initialExecutionMode, isHubPreview]);

  const currentMeta =
    M5C_WORKBENCH_TABS.find((item) => item.id === activePluginId) ?? M5C_WORKBENCH_TABS[0];

  return (
    <div
      className="hg-app-shell"
      data-testid="m5c-workbench-host"
      data-execution-mode={executionMode}
    >
      {/* Sticky Topbar matching HyperGlass 3-Zone Contract */}
      <header className="hg-topbar">
        <div className="hg-topbar-inner">
          <div className="hg-brand-zone" style={{ gap: 10 }}>
            <button
              type="button"
              className="hg-btn hg-btn-glass hg-btn-sm"
              onClick={onReturnToMarket}
              data-testid="m5c-return-market-btn"
            >
              <HyperGlassIcon name="arrow-left" size={15} />
              <span>返回插件市场</span>
            </button>
            <span className="hg-brand-logo" aria-hidden="true">
              <HyperGlassIcon name={currentMeta.icon} size={18} />
            </span>
            <h1 className="hg-brand-title" data-testid="m5c-workbench-title">
              {currentMeta.label}
            </h1>
          </div>

          <div className="hg-topbar-meta">
            <span>{currentMeta.subtitle}</span>
            <span className="hg-topbar-sep" aria-hidden="true">
              ·
            </span>
            <span className="hg-tabular-nums">受管端口 {currentMeta.port}</span>
            <span className="hg-topbar-sep" aria-hidden="true">
              ·
            </span>
            <span data-testid="m5c-topbar-mode-label">
              {executionMode === 'demo' ? '交互演示沙箱（非真实设备状态）' : '真实设备模式'}
            </span>
          </div>

          <div className="hg-topbar-actions">
            <ThemeSwitch />
          </div>
        </div>
      </header>

      <main className="hg-main">
        {/* Explicit Runtime Mode Boundary Banner (PR #29 Review Item 1) */}
        <div
          className={executionMode === 'demo' ? 'hg-modal-danger-box' : 'hg-modal-info-box'}
          role="region"
          aria-label="工作台运行模式边界说明"
          data-testid="m5c-execution-mode-banner"
          style={{
            display: 'flex',
            flexWrap: 'wrap',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 12,
            marginBottom: 14,
          }}
        >
          <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
            <strong data-testid="m5c-execution-mode-heading">
              {executionMode === 'demo'
                ? '交互演示模式 · 非真实 NAS 设备状态'
                : '真实设备模式 · 严格按服务端响应更新状态'}
            </strong>
            <span style={{ fontSize: 12.5, color: 'var(--text-secondary)' }}>
              {executionMode === 'demo'
                ? '当前界面处于前端状态机演示沙箱，所有操作仅在浏览器内存中模拟流转，不会实际执行文件备份、账号清理、容器部署或真实扫码授权。'
                : '当前禁止前端静默回退到假成功状态；当对应插件后端 API 尚未就绪或不可达时，所有写操作将明确提示未完成并保持原状态不变。'}
            </span>
          </div>
          <button
            type="button"
            className="hg-btn hg-btn-sm hg-btn-glass"
            onClick={() =>
              setExecutionMode((prev) => (prev === 'live' ? 'demo' : 'live'))
            }
            data-testid="m5c-toggle-execution-mode-btn"
          >
            {executionMode === 'demo' ? '切换至真实设备模式' : '切换至交互演示沙箱'}
          </button>
        </div>

        {/* Workbench Switcher Strip for M5c Plugins */}
        <nav
          className="hg-m5c-switcher-bar"
          aria-label="M5c 插件工作台切换"
          data-testid="m5c-workbench-switcher"
        >
          {M5C_WORKBENCH_TABS.map((tab) => {
            const isActive = tab.id === activePluginId;
            return (
              <button
                key={tab.id}
                type="button"
                className={`hg-btn hg-btn-sm ${isActive ? 'hg-btn-primary' : 'hg-btn-ghost'}`}
                onClick={() => onSelectPluginId(tab.id)}
                data-testid={`m5c-switch-${tab.id}`}
              >
                <HyperGlassIcon name={tab.icon} size={14} />
                <span>{tab.label}</span>
              </button>
            );
          })}
        </nav>

        {/* Active Workbench View (keyed by pluginId + executionMode to strictly isolate demo vs live state) */}
        {activePluginId === 'dockerctl' ? (
          <DockerWorkbench
            key={`dockerctl-${executionMode}`}
            executionMode={executionMode}
          />
        ) : null}
        {activePluginId === 'pcbackup' ? (
          <PcBackupWorkbench
            key={`pcbackup-${executionMode}`}
            executionMode={executionMode}
          />
        ) : null}
        {activePluginId === 'webdav' ? (
          <WebdavWorkbench
            key={`webdav-${executionMode}`}
            executionMode={executionMode}
          />
        ) : null}
        {activePluginId === 'qbittorrent' ? (
          <DownloadWorkbench
            key={`qbittorrent-${executionMode}`}
            providerId="qbittorrent"
            executionMode={executionMode}
          />
        ) : null}
        {activePluginId === 'motrix' ? (
          <DownloadWorkbench
            key={`motrix-${executionMode}`}
            providerId="motrix"
            executionMode={executionMode}
          />
        ) : null}
        {activePluginId === '115sync' ? (
          <CloudSyncWorkbench
            key={`115sync-${executionMode}`}
            providerId="115sync"
            executionMode={executionMode}
          />
        ) : null}
        {activePluginId === 'aliyundrivesync' ? (
          <CloudSyncWorkbench
            key={`aliyundrivesync-${executionMode}`}
            providerId="aliyundrivesync"
            executionMode={executionMode}
          />
        ) : null}
      </main>
    </div>
  );
};

