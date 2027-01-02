import React from 'react';
import { HyperGlassCheckbox } from '../../../../frontend/src/components/HyperGlassCheckbox';
import type {
  NvrBatchDeviceOutcome,
  NvrDiscoveredCamera,
  NvrOnvifCredentials,
} from '../lib/nvrState';

export interface NvrCameraDiscoveryPaneProps {
  discoverError: string | null;
  busy: boolean;
  activeDiscoverMode: 'lan' | 'range' | null;
  ipRange: string;
  setIpRange: (value: string) => void;
  ipRangeInputRef: React.RefObject<HTMLInputElement | null>;
  handleDiscover: (scanMode: 'lan' | 'range') => Promise<void>;
  devices: NvrDiscoveredCamera[];
  lastScannedHosts: number;
  selectedDevices: NvrDiscoveredCamera[];
  selectedIds: string[];
  batchOutcomes: Record<string, NvrBatchDeviceOutcome>;
  expandedCredIds: string[];
  perDeviceCreds: Record<string, NvrOnvifCredentials>;
  setPerDeviceCreds: React.Dispatch<React.SetStateAction<Record<string, NvrOnvifCredentials>>>;
  sharedCreds: NvrOnvifCredentials;
  setSharedCreds: React.Dispatch<React.SetStateAction<NvrOnvifCredentials>>;
  useBatchAction: boolean;
  hasScanned: boolean;
  lastScanMode: 'lan' | 'range' | null;
  toggleSelectDevice: (deviceId: string, nextChecked: boolean) => void;
  toggleExpandDeviceCreds: (deviceId: string) => void;
  onSwitchManual: () => void;
}

export const NvrCameraDiscoveryPane: React.FC<NvrCameraDiscoveryPaneProps> = ({
  discoverError,
  busy,
  activeDiscoverMode,
  ipRange,
  setIpRange,
  ipRangeInputRef,
  handleDiscover,
  devices,
  lastScannedHosts,
  selectedDevices,
  selectedIds,
  batchOutcomes,
  expandedCredIds,
  perDeviceCreds,
  setPerDeviceCreds,
  sharedCreds,
  setSharedCreds,
  useBatchAction,
  hasScanned,
  lastScanMode,
  toggleSelectDevice,
  toggleExpandDeviceCreds,
  onSwitchManual,
}) => {
  return (
    <div className="hg-nvr-form" data-testid="nvr-onvif-discover-panel">
      {discoverError ? (
        <div className="hg-nvr-banner is-error" role="alert" data-testid="nvr-onvif-error">
          {discoverError}
        </div>
      ) : null}

      <div className="hg-nvr-form-section">
        <h4 className="hg-nvr-section-subtitle">局域网自动发现与 IP 段扫描</h4>
        <div className="hg-nvr-discover-bar">
          <button
            type="button"
            className="hg-btn hg-btn-primary"
            onClick={() => void handleDiscover('lan')}
            disabled={busy}
            data-testid="nvr-onvif-lan-scan-btn"
          >
            {activeDiscoverMode === 'lan' ? '正在扫描局域网…' : '扫描局域网（ONVIF）'}
          </button>
          <div className="hg-nvr-discover-range">
            <input
              ref={ipRangeInputRef}
              type="text"
              className="hg-text-input"
              aria-label="局域网 IPv4 扫描范围"
              placeholder="IP 段，如 192.168.31.100-150 或 192.168.31.0/24"
              value={ipRange}
              onChange={(e) => setIpRange(e.target.value)}
              disabled={busy}
              data-testid="nvr-onvif-ip-range-input"
            />
            <button
              type="button"
              className="hg-btn"
              onClick={() => void handleDiscover('range')}
              disabled={busy}
              data-testid="nvr-onvif-range-scan-btn"
            >
              {activeDiscoverMode === 'range' ? '扫描中…' : '扫描 IP 段'}
            </button>
          </div>
        </div>
        <p className="hg-field-hint">
          优先通过 WS-Discovery 组播自动发现同网段 ONVIF 摄像机；若跨子网或组播受限，可输入不超过 254 台主机的内网 RFC1918 IP 段进行扫描。
        </p>
      </div>

      {devices.length > 0 ? (
        <div className="hg-nvr-form-section">
          <div className="hg-nvr-section-head-row">
            <h4 className="hg-nvr-section-subtitle">
              已发现 {devices.length} 台 ONVIF 设备
              {lastScannedHosts > 0 ? `（共扫描 ${lastScannedHosts} 个主机）` : ''}
            </h4>
            <span className="hg-field-hint">
              已选 {selectedDevices.length} 台
            </span>
          </div>
          <div className="hg-nvr-device-list" data-testid="nvr-onvif-device-list">
            {devices.map((dev) => {
              const outcome = batchOutcomes[dev.id];
              const isSavedInBatch = outcome?.status === 'saved';
              const checked = !isSavedInBatch && selectedIds.includes(dev.id);
              const credsExpanded = expandedCredIds.includes(dev.id);
              const customCreds = perDeviceCreds[dev.id] ?? { username: '', password: '' };
              const displayTitle = dev.name || `ONVIF ${dev.ip}`;
              const showPerDeviceCreds =
                checked &&
                (useBatchAction ||
                  Boolean(customCreds.username || customCreds.password));
              const subtitleParts = [
                dev.manufacturer,
                dev.model && dev.model !== dev.name ? dev.model : '',
                `${dev.ip}:${dev.port}`,
              ].filter(Boolean);
              return (
                <div
                  key={dev.id}
                  className={`hg-nvr-device-card${checked ? ' is-selected' : ''}`}
                  data-testid="nvr-onvif-device-item"
                >
                  <div className="hg-nvr-device-row">
                    <div className="hg-nvr-device-main">
                      <HyperGlassCheckbox
                        id={`nvr-onvif-dev-${dev.ip}-${dev.port}`}
                        checked={checked}
                        onChange={(nextChecked) => toggleSelectDevice(dev.id, nextChecked)}
                        className="hg-nvr-device-check"
                        label={
                          <span className="hg-nvr-device-info">
                            <span className="hg-nvr-device-title">{displayTitle}</span>
                            <span className="hg-nvr-device-meta hg-tabular-nums">
                              {subtitleParts.join(' · ')}
                            </span>
                          </span>
                        }
                        disabled={busy || isSavedInBatch}
                      />
                    </div>
                    <div className="hg-nvr-device-badges">
                      <span className="hg-nvr-device-badge">
                        {dev.source === 'ip-scan' ? 'IP 段扫描' : 'WS-Discovery'}
                      </span>
                      {dev.alreadyAdded ? (
                        <span
                          className="hg-nvr-device-badge is-added"
                          data-testid="nvr-onvif-already-added-badge"
                        >
                          已添加{dev.existingCameraName ? `（${dev.existingCameraName}）` : ''}
                        </span>
                      ) : null}
                      {outcome?.status === 'saved' ? (
                        <span className="hg-nvr-device-badge is-success">{outcome.message || '已添加'}</span>
                      ) : null}
                      {outcome?.status === 'error' ? (
                        <span className="hg-nvr-device-badge is-error">{outcome.message || '失败'}</span>
                      ) : null}
                      {showPerDeviceCreds ? (
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          onClick={() => toggleExpandDeviceCreds(dev.id)}
                          disabled={busy}
                        >
                          {credsExpanded ? '收起独立凭据' : '独立凭据'}
                        </button>
                      ) : null}
                    </div>
                  </div>

                  {showPerDeviceCreds && credsExpanded ? (
                    <div className="hg-nvr-per-device-creds hg-wb-grid-2">
                      <div>
                        <label className="hg-field-label" htmlFor={`nvr-onvif-user-${dev.ip}`}>
                          独立用户名（留空使用统一凭据）
                        </label>
                        <input
                          id={`nvr-onvif-user-${dev.ip}`}
                          type="text"
                          className="hg-text-input"
                          placeholder={sharedCreds.username || 'admin'}
                          value={customCreds.username}
                          onChange={(e) =>
                            setPerDeviceCreds((prev) => ({
                              ...prev,
                              [dev.id]: { ...customCreds, username: e.target.value },
                            }))
                          }
                          disabled={busy}
                        />
                      </div>
                      <div>
                        <label className="hg-field-label" htmlFor={`nvr-onvif-pass-${dev.ip}`}>
                          独立密码
                        </label>
                        <input
                          id={`nvr-onvif-pass-${dev.ip}`}
                          type="password"
                          className="hg-text-input"
                          placeholder="留空使用统一密码"
                          value={customCreds.password}
                          onChange={(e) =>
                            setPerDeviceCreds((prev) => ({
                              ...prev,
                              [dev.id]: { ...customCreds, password: e.target.value },
                            }))
                          }
                          disabled={busy}
                        />
                      </div>
                    </div>
                  ) : null}
                </div>
              );
            })}
          </div>
        </div>
      ) : hasScanned ? (
        <div className="hg-nvr-discover-empty" data-testid="nvr-onvif-empty-state">
          <strong>未发现可用的 ONVIF 摄像机</strong>
          <span>
            {lastScanMode === 'lan'
              ? '当前局域网未收到 ONVIF 组播应答。请确认摄像机已开启 ONVIF 功能，或尝试输入私有 IPv4 网段进行单播扫描，也可直接切换手动填写 RTSP 地址。'
              : '指定 IP 段内未检测到 ONVIF 服务端口。请核对摄像机 IP 与端口，或切换手动填写 RTSP 地址。'}
          </span>
          <div className="hg-nvr-actions-row">
            <button
              type="button"
              className="hg-btn hg-btn-sm"
              onClick={() => ipRangeInputRef.current?.focus()}
            >
              输入 IP 段扫描
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-sm"
              onClick={() => onSwitchManual()}
            >
              手动配置 RTSP
            </button>
          </div>
        </div>
      ) : (
        <div className="hg-nvr-discover-empty">
          <span>点击上方「扫描局域网（ONVIF）」自动查找同网段摄像机，或输入局域网 IP 段进行扫描。</span>
        </div>
      )}

      {devices.length > 0 ? (
        <div className="hg-nvr-form-section">
          <h4 className="hg-nvr-section-subtitle">
            {selectedDevices.length > 1 ? '统一 ONVIF 凭据（可选独立覆盖）' : 'ONVIF 登录凭据'}
          </h4>
          <div className="hg-wb-grid-2">
            <div>
              <label className="hg-field-label" htmlFor="nvr-onvif-username">
                ONVIF 用户名
              </label>
              <input
                id="nvr-onvif-username"
                type="text"
                className="hg-text-input"
                placeholder="admin（免认证设备可留空）"
                value={sharedCreds.username}
                onChange={(e) => setSharedCreds((prev) => ({ ...prev, username: e.target.value }))}
                disabled={busy}
                data-testid="nvr-onvif-username-input"
              />
            </div>
            <div>
              <label className="hg-field-label" htmlFor="nvr-onvif-password">
                ONVIF 密码
              </label>
              <input
                id="nvr-onvif-password"
                type="password"
                className="hg-text-input"
                placeholder="无密码可留空"
                value={sharedCreds.password}
                onChange={(e) => setSharedCreds((prev) => ({ ...prev, password: e.target.value }))}
                disabled={busy}
                data-testid="nvr-onvif-password-input"
              />
            </div>
          </div>
          <p className="hg-field-hint">
            凭据仅用于通过 ONVIF Profile S 获取主/子码流 RTSP 地址，并在你确认保存时写入本机私有凭据库，不会被记录到日志。
          </p>
        </div>
      ) : null}
    </div>
  );
};
