import React from 'react';
import { HyperGlassCheckbox } from '../../../../frontend/src/components/HyperGlassCheckbox';
import { HyperGlassIcon } from '../../../../frontend/src/components/HyperGlassIcon';
import { HyperGlassNumberInput } from '../../../../frontend/src/components/HyperGlassNumberInput';
import type {
  ActiveAlertItem,
  AlertEventItem,
  AlertRulesConfig,
} from '../state/hardwareModels';
import { formatWallClockTime } from '../state/pollingAndFormat';

export interface HardwareAlertsPanelProps {
  activeAlerts: ActiveAlertItem[];
  recentAlertEvents: AlertEventItem[];
  alertRulesOpen: boolean;
  onToggleAlertRules: () => void;
  alertDraft: AlertRulesConfig;
  onAlertDraftChange: (updater: (prev: AlertRulesConfig) => AlertRulesConfig) => void;
  alertSaving: boolean;
  onSaveAlertRules: () => void;
}

export const HardwareAlertsPanel: React.FC<HardwareAlertsPanelProps> = ({
  activeAlerts,
  recentAlertEvents,
  alertRulesOpen,
  onToggleAlertRules,
  alertDraft,
  onAlertDraftChange,
  alertSaving,
  onSaveAlertRules,
}) => (
  <section className="hg-dm-panel" aria-label="硬件告警规则与主动通知">
    <div className="hg-dm-panel-head">
      <div className="hg-dm-panel-title-wrap">
        <span className="hg-dm-section-icon" aria-hidden="true">
          <HyperGlassIcon name="thermometer" size={18} />
        </span>
        <div>
          <h2 className="hg-dm-panel-title">硬件告警规则与 Hub 通知</h2>
        </div>
      </div>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
        <span id="alertStatusMeta" className="hg-dm-cache-tag tabular-nums">
          {activeAlerts.length > 0 ? `当前 ${activeAlerts.length} 项活跃告警` : '所有监控阈值正常'}
        </span>
        <button
          type="button"
          id="alertRulesToggle"
          className="hg-dm-btn-sm"
          aria-expanded={alertRulesOpen}
          onClick={onToggleAlertRules}
        >
          {alertRulesOpen ? '收起告警规则' : '配置告警规则'}
        </button>
      </div>
    </div>

    {activeAlerts.length > 0 && (
      <div className="hg-dm-alert-banners" role="alert">
        {activeAlerts.map((al) => (
          <div
            key={al.key}
            className={`hg-dm-alert-banner ${al.severity === 'critical' ? 'is-critical' : 'is-warning'}`}
          >
            <strong>{al.title}</strong>
            <span className="tabular-nums">{al.detail}</span>
          </div>
        ))}
      </div>
    )}

    {alertRulesOpen && (
      <div id="alertRulesPanel" className="hg-dm-subpanel" style={{ marginTop: 0 }}>
        <div className="hg-dm-config-grid">
          {(
            [
              { key: 'driveTemp', label: '硬盘温度 (°C)', min: 20, max: 100 },
              { key: 'sensorTemp', label: '系统温度传感器 (°C)', min: 30, max: 120 },
              { key: 'badSectors', label: '坏道扇区总数', min: 1, max: 100000 },
              { key: 'storageUsage', label: '/nas/pool0 存储占用 (%)', min: 10, max: 100 },
            ] as const
          ).map(({ key, label, min, max }) => {
            const r = alertDraft.rules[key];
            return (
              <div key={key} className="hg-dm-config-card">
                <div className="hg-dm-config-row">
                  <HyperGlassCheckbox
                    id={`alert-${key}-en`}
                    checked={r.enabled}
                    label={<strong>{label}</strong>}
                    onChange={(checked) => {
                      onAlertDraftChange((prev) => ({
                        ...prev,
                        rules: { ...prev.rules, [key]: { ...prev.rules[key], enabled: checked } },
                      }));
                    }}
                  />
                </div>
                <div className="hg-dm-config-row">
                  <label htmlFor={`alert-${key}-warn`}>警告阈值</label>
                  <HyperGlassNumberInput
                    id={`alert-${key}-warn`}
                    aria-label={`${label}警告阈值`}
                    min={min}
                    max={max}
                    value={r.warn}
                    onChange={(raw) => {
                      onAlertDraftChange((prev) => ({
                        ...prev,
                        rules: { ...prev.rules, [key]: { ...prev.rules[key], warn: Number(raw) } },
                      }));
                    }}
                  />
                </div>
                <div className="hg-dm-config-row">
                  <label htmlFor={`alert-${key}-crit`}>严重阈值</label>
                  <HyperGlassNumberInput
                    id={`alert-${key}-crit`}
                    aria-label={`${label}严重阈值`}
                    min={min}
                    max={max}
                    value={r.critical}
                    onChange={(raw) => {
                      onAlertDraftChange((prev) => ({
                        ...prev,
                        rules: { ...prev.rules, [key]: { ...prev.rules[key], critical: Number(raw) } },
                      }));
                    }}
                  />
                </div>
              </div>
            );
          })}
        </div>

        <div className="hg-dm-config-card">
          <div className="hg-dm-config-row">
            <HyperGlassCheckbox
              id="alert-smartHealth-en"
              checked={alertDraft.rules.smartHealth.enabled}
              label={<strong>SMART 整体健康检测失败即刻告警</strong>}
              onChange={(checked) => {
                onAlertDraftChange((prev) => ({
                  ...prev,
                  rules: { ...prev.rules, smartHealth: { enabled: checked } },
                }));
              }}
            />
          </div>
          <div className="hg-dm-config-row">
            <label htmlFor="alert-cooldown-sec">同规则告警冷却窗口（秒，60–86400）</label>
            <HyperGlassNumberInput
              id="alert-cooldown-sec"
              aria-label="同规则告警冷却窗口"
              min={60}
              max={86400}
              value={alertDraft.cooldownSec}
              onChange={(raw) => {
                onAlertDraftChange((prev) => ({ ...prev, cooldownSec: Math.round(Number(raw) || 60) }));
              }}
            />
          </div>
          <div className="hg-dm-config-row">
            <HyperGlassCheckbox
              id="alert-webhook-en"
              checked={alertDraft.webhook.enabled}
              label="启用外部 Webhook 通知（仅支持 HTTP/HTTPS）"
              onChange={(checked) => {
                onAlertDraftChange((prev) => ({
                  ...prev,
                  webhook: { ...prev.webhook, enabled: checked },
                }));
              }}
            />
          </div>
          <div className="hg-dm-config-row">
            <label htmlFor="alert-webhook-url">Webhook 地址</label>
            <input
              id="alert-webhook-url"
              type="url"
              placeholder="https://example.com/webhook"
              className="hg-dm-input hg-dm-input-url"
              value={alertDraft.webhook.url}
              onChange={(e) => {
                onAlertDraftChange((prev) => ({
                  ...prev,
                  webhook: { ...prev.webhook, url: e.target.value },
                }));
              }}
            />
          </div>
        </div>

        <div className="hg-dm-drive-actions">
          <button
            type="button"
            id="saveAlertRulesBtn"
            className="hg-dm-btn-sm is-primary"
            disabled={alertSaving}
            onClick={onSaveAlertRules}
          >
            {alertSaving ? '正在保存…' : '保存告警规则'}
          </button>
        </div>
      </div>
    )}

    {recentAlertEvents.length > 0 && (
      <div className="hg-dm-test-history tabular-nums" style={{ marginTop: 10 }}>
        <strong>近期告警记录</strong>
        {recentAlertEvents.slice(0, 5).map((ev) => (
          <div key={ev.id} className="hg-dm-test-history-row">
            <span>{ev.title} — {ev.detail}</span>
            <span>{formatWallClockTime(ev.timestampMs, true)}</span>
          </div>
        ))}
      </div>
    )}
  </section>
);
