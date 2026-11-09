import React from 'react';
import { HyperGlassIcon, type HyperGlassIconName } from '../components/HyperGlassIcon';
import { ThemeSwitch } from '../components/ThemeProvider';
import { type ManagedM5cPluginId } from '../lib/m5cWorkbenches';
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
    port: 9011,
  },
  {
    id: 'pcbackup',
    label: 'PC 增量备份',
    subtitle: '跨端源目录防呆 · 增量快照 · Type B 完成确认进度条',
    icon: 'pc-sync',
    port: 9012,
  },
  {
    id: 'webdav',
    label: 'WebDAV 同步',
    subtitle: '多连接配置 · 同步方向动态路径对调 · 双层弹窗目录树',
    icon: 'webdav-lock',
    port: 9013,
  },
  {
    id: 'qbittorrent',
    label: 'qBittorrent 下载',
    subtitle: 'BT/PT 磁力种子队列 · 1-Tap 状态筛选 · 步进限速控制',
    icon: 'plugin-download',
    port: 8085,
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
    port: 9015,
  },
  {
    id: 'aliyundrivesync',
    label: '阿里云盘备份',
    subtitle: 'App ID 先验后存 · 扫码静区 · 账号隔离 · 异常分流恢复',
    icon: 'plugin-backup',
    port: 9016,
  },
] as const;

export interface M5cWorkbenchHostProps {
  activePluginId: ManagedM5cPluginId;
  onSelectPluginId: (pluginId: ManagedM5cPluginId) => void;
  onReturnToMarket: () => void;
}

export const M5cWorkbenchHost: React.FC<M5cWorkbenchHostProps> = ({
  activePluginId,
  onSelectPluginId,
  onReturnToMarket,
}) => {
  const currentMeta =
    M5C_WORKBENCH_TABS.find((item) => item.id === activePluginId) ?? M5C_WORKBENCH_TABS[0];

  return (
    <div className="hg-app-shell" data-testid="m5c-workbench-host">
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
          </div>

          <div className="hg-topbar-actions">
            <ThemeSwitch />
          </div>
        </div>
      </header>

      <main className="hg-main">
        {/* Workbench Switcher Strip for M5c Plugins */}
        <nav
          className="hg-coexistence-bar"
          aria-label="M5c 插件工作台切换"
          data-testid="m5c-workbench-switcher"
          style={{ overflowX: 'auto', marginBottom: 18 }}
        >
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 6,
              flexWrap: 'wrap',
              width: '100%',
            }}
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
          </div>
        </nav>

        {/* Active Workbench View */}
        {activePluginId === 'dockerctl' ? <DockerWorkbench /> : null}
        {activePluginId === 'pcbackup' ? <PcBackupWorkbench /> : null}
        {activePluginId === 'webdav' ? <WebdavWorkbench /> : null}
        {activePluginId === 'qbittorrent' ? (
          <DownloadWorkbench key="qbittorrent" providerId="qbittorrent" />
        ) : null}
        {activePluginId === 'motrix' ? (
          <DownloadWorkbench key="motrix" providerId="motrix" />
        ) : null}
        {activePluginId === '115sync' ? (
          <CloudSyncWorkbench key="115sync" providerId="115sync" />
        ) : null}
        {activePluginId === 'aliyundrivesync' ? (
          <CloudSyncWorkbench key="aliyundrivesync" providerId="aliyundrivesync" />
        ) : null}
      </main>
    </div>
  );
};
