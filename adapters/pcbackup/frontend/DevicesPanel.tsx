import React from 'react';
import { HyperGlassIcon } from '../../../frontend/src/components/HyperGlassIcon';
import {
  formatUnixTime,
  type PcBackupCompanionReleaseInfo,
  type PcBackupDeviceItem,
} from './model';
import { OpenCompanionLink } from './OpenCompanionLink';

export interface DevicesPanelProps {
  devices: readonly PcBackupDeviceItem[];
  deviceDisplayLabels: ReadonlyMap<string, string>;
  companionRelease: PcBackupCompanionReleaseInfo;
  onWindows: boolean;
  loadingStatus: boolean;
  mutationBusy: boolean;
  onOpenPairing: () => void;
  onRefresh: () => void;
  onRequestRevokeDevice: (device: PcBackupDeviceItem) => void;
}

export const DevicesPanel: React.FC<DevicesPanelProps> = ({
  devices,
  deviceDisplayLabels,
  companionRelease,
  onWindows,
  loadingStatus,
  mutationBusy,
  onOpenPairing,
  onRefresh,
  onRequestRevokeDevice,
}) => {
  const companionDownloadUrl = companionRelease.available ? companionRelease.downloadUrl : null;

  return (
    <section className="hg-dm-panel" data-testid="pcbackup-devices-panel">
      <div className="hg-dm-panel-head" style={{ flexWrap: 'wrap', gap: 8 }}>
        <div className="hg-dm-panel-title-wrap">
          <span className="hg-dm-section-icon">
            <HyperGlassIcon name="shield-check" size={18} />
          </span>
          <div>
            <h2 className="hg-dm-panel-title">已配对 Windows 伴侣设备</h2>
          </div>
        </div>
        <div className="hg-wb-actions" style={{ minWidth: 0, maxWidth: '100%', flex: '0 1 auto' }}>
          <button
            id="pcbackup-open-pairing-btn"
            type="button"
            className="hg-btn hg-btn-primary hg-btn-sm"
            onClick={onOpenPairing}
            data-testid="pcbackup-open-pairing-btn"
          >
            <HyperGlassIcon name="plus" size={14} />
            <span>生成配对串</span>
          </button>
          <button
            type="button"
            className="hg-btn hg-btn-sm"
            disabled={loadingStatus || mutationBusy}
            onClick={onRefresh}
            data-testid="pcbackup-refresh-btn"
          >
            <HyperGlassIcon name="refresh" size={14} className={loadingStatus ? 'hg-spin' : ''} />
            <span>{loadingStatus ? '刷新中…' : '刷新'}</span>
          </button>
        </div>
      </div>

      <div
        className="hg-modal-info-box"
        data-testid="pcbackup-companion-release-box"
        style={{ minWidth: 0, overflowWrap: 'anywhere', wordBreak: 'break-word' }}
      >
        <div style={{ display: 'grid', gap: 8, minWidth: 0 }}>
          <strong>Windows 备份伴侣</strong>
          <span>首次使用，请在要备份的 Windows 电脑上解压便携包并运行 <code>xiaomi-pcbackup-companion.exe</code>。0.2.0 起，首次运行后即可从该电脑的网页打开伴侣。</span>
          {(onWindows || companionDownloadUrl) && (
            <div className="hg-wb-actions">
              {onWindows && <OpenCompanionLink />}
              {companionDownloadUrl && (
                <a
                  className="hg-btn hg-btn-sm"
                  href={companionDownloadUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  title={companionRelease.filename || undefined}
                >
                  <HyperGlassIcon name="download-install" size={14} />
                  下载 Windows 便携包
                </a>
              )}
            </div>
          )}
          {companionDownloadUrl ? (
            <small>
              版本 {companionRelease.version}（{companionRelease.arch}）· 项目 P-256 签名，未作 Authenticode 签名 · SHA-256：<code>{companionRelease.sha256}</code>
            </small>
          ) : (
            <small>
              当前 NAS 未提供下载。请从项目 Release 获取对应版本的 Windows x64 便携包（测试包见 CI 产物），核对签名和 ZIP 摘要后再运行。
            </small>
          )}
        </div>
      </div>

      <div className="hg-dm-docker-list" data-testid="pcbackup-devices-list">
        {devices.length === 0 ? (
          <div className="hg-dm-empty-box" data-testid="pcbackup-no-devices">
            暂未配对任何 Windows 电脑。请先点击右上角「生成配对串」，并在 Windows 伴侣客户端中粘贴配对并授权要备份的本机目录。
          </div>
        ) : (
          devices.map((dev) => {
            const sources = Array.isArray(dev.authorizedSources) ? dev.authorizedSources : [];
            return (
              <div
                key={dev.deviceId}
                className="hg-dm-drive-card"
                data-testid={`pcbackup-device-${dev.deviceId}`}
              >
                <div className="hg-dm-drive-head" style={{ flexWrap: 'wrap' }}>
                  <div className="hg-dm-drive-title-group" style={{ flex: '1 1 200px', minWidth: 0 }}>
                    <span className="hg-dm-drive-dev">
                      {deviceDisplayLabels.get(dev.deviceId) ?? dev.deviceName}
                    </span>
                    <span className="hg-dm-drive-meta">
                      v{dev.clientVersion}
                    </span>
                  </div>
                  <div className="hg-wb-actions" style={{ minWidth: 0, maxWidth: '100%', flex: '0 1 auto' }}>
                    <span
                      className={`hg-dm-status-pill ${
                        dev.revoked
                          ? 'hg-pill-danger'
                          : dev.online
                            ? 'hg-pill-ok'
                            : 'hg-pill-neutral'
                      }`}
                    >
                      {dev.revoked ? '已吊销' : dev.online ? '在线' : '离线'}
                    </span>
                    {!dev.revoked ? (
                      <button
                        type="button"
                        className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                        disabled={mutationBusy}
                        onClick={() => onRequestRevokeDevice(dev)}
                        data-testid={`pcbackup-revoke-device-${dev.deviceId}`}
                      >
                        吊销授权
                      </button>
                    ) : null}
                  </div>
                </div>

                <div className="hg-dm-drive-meta">
                  <span>最近心跳：{formatUnixTime(dev.lastSeenAt)}</span>
                  <span>·</span>
                  <span>本机已授权目录：{sources.filter((s) => !s.revoked).length} 个</span>
                </div>

                {sources.length > 0 ? (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                    {sources.map((src) => (
                      <div
                        key={src.sourceId}
                        className="hg-route-summary-box"
                        style={{ padding: '8px 10px' }}
                      >
                        <div className="hg-route-summary-row" style={{ flexWrap: 'wrap' }}>
                          <strong>{src.displayName}</strong>
                          <span
                            className={`hg-dm-status-pill ${
                              src.revoked
                                ? 'hg-pill-danger'
                                : src.available
                                  ? 'hg-pill-ok'
                                  : 'hg-pill-warn'
                            }`}
                          >
                            {src.revoked ? '本机已撤销' : src.available ? '已就绪' : '磁盘/目录不可用'}
                          </span>
                        </div>
                        <span
                          className="hg-info-code"
                          style={{ textAlign: 'left', overflowWrap: 'anywhere', wordBreak: 'break-all' }}
                        >
                          {src.displayPath}
                        </span>
                      </div>
                    ))}
                  </div>
                ) : (
                  <div style={{ fontSize: 12.5, color: 'var(--text-muted)' }}>
                    该电脑尚未上报已授权的本机目录，请先在 Windows 伴侣中添加文件夹，再创建任务。
                  </div>
                )}
              </div>
            );
          })
        )}
      </div>
    </section>
  );
};
