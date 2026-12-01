import React, { useEffect, useMemo, useRef, useState } from 'react';
import { HyperGlassIcon, type HyperGlassIconName } from '../components/HyperGlassIcon';
import { useDesktopScrollViewport } from '../components/useDesktopScrollViewport';
import { detectFrontendHostChannel, formatHostChannelLabel } from '../lib/navigation';
import {
  resolveInitialWorkbenchExecutionMode,
  type ManagedM5cPluginId,
  type WorkbenchExecutionMode,
} from '../lib/m5cWorkbenches';
import { CloudSyncWorkbench } from './CloudSyncWorkbench';
import { DockerWorkbench } from './DockerWorkbench';
import { DownloadWorkbench } from './DownloadWorkbench';
import { NvrWorkbench } from './NvrWorkbench';
import { PcBackupWorkbench } from './PcBackupWorkbench';
import { WebdavWorkbench } from './WebdavWorkbench';
import { resolveWorkbenchBrandIconUrl } from './WorkbenchShell';

export interface M5cPluginWorkbenchMeta {
  id: ManagedM5cPluginId;
  label: string;
  icon: HyperGlassIconName;
  port: number;
}

export const M5C_PLUGIN_METADATA: readonly M5cPluginWorkbenchMeta[] = [
  {
    id: 'nvr',
    label: '摄像头录像',
    icon: 'camera-video',
    port: 18124,
  },
  {
    id: 'dockerctl',
    label: 'Docker 容器管理',
    icon: 'docker-box',
    port: 9302,
  },
  {
    id: 'pcbackup',
    label: 'PC 增量备份',
    icon: 'pc-sync',
    port: 9303,
  },
  {
    id: 'webdav',
    label: 'WebDAV 同步',
    icon: 'webdav-lock',
    port: 18120,
  },
  {
    id: 'qbittorrent',
    label: 'qBittorrent 下载',
    icon: 'plugin-download',
    port: 18122,
  },
  {
    id: 'motrix',
    label: 'Motrix 下载',
    icon: 'plugin-download',
    port: 18123,
  },
  {
    id: '115sync',
    label: '115 云备份',
    icon: 'plugin-backup',
    port: 18115,
  },
  {
    id: 'aliyundrivesync',
    label: '阿里云盘备份',
    icon: 'plugin-backup',
    port: 18117,
  },
] as const;

export interface M5cWorkbenchHostProps {
  activePluginId: ManagedM5cPluginId;
  isHubPreview?: boolean;
  initialExecutionMode?: WorkbenchExecutionMode;
  onReturnToMarket: () => void;
}

export const M5cWorkbenchHost: React.FC<M5cWorkbenchHostProps> = ({
  activePluginId,
  isHubPreview = false,
  initialExecutionMode,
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

  const hostChannel = useMemo(() => detectFrontendHostChannel(), []);
  const shellRef = useRef<HTMLDivElement | null>(null);
  useDesktopScrollViewport(hostChannel, shellRef);

  const currentMeta =
    M5C_PLUGIN_METADATA.find((item) => item.id === activePluginId) ?? M5C_PLUGIN_METADATA[0];

  return (
    <div
      ref={shellRef}
      className="hg-app-shell"
      data-host-channel={hostChannel}
      data-hg-scroll-container={hostChannel === 'desktop_micro_app' ? 'true' : undefined}
      data-testid="m5c-workbench-host"
      data-execution-mode={executionMode}
    >
      {/* Sticky Topbar */}
      <header className="hg-topbar">
        <div className="hg-topbar-inner">
          <div className="hg-brand-zone">
            <button
              type="button"
              className="hg-btn hg-btn-glass hg-btn-sm hg-btn-return"
              aria-label="返回插件市场"
              onClick={onReturnToMarket}
              data-return-to-market="true"
              data-testid="m5c-return-market-btn"
            >
              <HyperGlassIcon name="arrow-left" size={15} />
              <span>
                返回<span className="hg-topbar-btn-label">插件市场</span>
              </span>
            </button>
            <img
              className="hg-brand-logo"
              src={resolveWorkbenchBrandIconUrl(currentMeta.id)}
              alt=""
            />
            <h1 className="hg-brand-title" data-testid="m5c-workbench-title">
              {currentMeta.label}
            </h1>
          </div>
        </div>
      </header>

      <main className="hg-main">
        <div className="hg-status-strip" role="status" data-testid="workbench-status-strip">
          <span className="hg-status-chip hg-tabular-nums">受管端口：{currentMeta.port}</span>
          <span className="hg-status-chip">通道：{formatHostChannelLabel(hostChannel)}</span>
          <span className="hg-status-chip" data-testid="m5c-topbar-mode-label">
            {executionMode === 'demo' ? '交互演示沙箱' : '真实设备模式'}
          </span>
        </div>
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

        {/* Active Independent Plugin View (each plugin is strictly isolated with only '返回插件市场') */}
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
        {activePluginId === 'nvr' ? (
          <NvrWorkbench key={`nvr-${executionMode}`} executionMode={executionMode} />
        ) : null}
      </main>
    </div>
  );
};

