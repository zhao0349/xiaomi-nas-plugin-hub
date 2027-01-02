import React from 'react';
import { HyperGlassIcon } from '../../../../frontend/src/components/HyperGlassIcon';
import { ProgressBar } from '../../../../frontend/src/components/ProgressBar';
import type { UpsPolicySyncState } from '../runtime/types';
import type { UpsPanelModel } from '../state/hardwareModels';

export interface UpsProtectionPanelProps {
  placement: 'top-promoted' | 'normal';
  upsModel: UpsPanelModel;
  upsStale: boolean;
  basePath: string;
  upsPolicySyncState: UpsPolicySyncState;
  upsMutating: boolean;
  liveError: string | null;
  onTogglePolicy: (nextEnabled: boolean) => void;
  onResync: () => void;
}

export const UpsProtectionPanel: React.FC<UpsProtectionPanelProps> = ({
  placement,
  upsModel,
  upsStale,
  basePath,
  upsPolicySyncState,
  upsMutating,
  liveError,
  onTogglePolicy,
  onResync,
}) => (
  <section
    id="upsPanel"
    data-placement={placement}
    data-case={upsModel.caseKind}
    className={`hg-dm-panel hg-ups-panel hg-ups-tone-${upsModel.tone}${
      upsModel.promotedToTop ? ' is-promoted' : ''
    }`}
    aria-label="UPS 断电保护与电源监控"
  >
    <div className="hg-dm-panel-head">
      <div className="hg-dm-panel-title-wrap">
        <span className={`hg-dm-section-icon hg-tone-${upsModel.tone}`} aria-hidden="true">
          <HyperGlassIcon name="ups-power" size={18} />
        </span>
        <div>
          <h2 className="hg-dm-panel-title">NAS 供电与 UPS 保护</h2>
        </div>
      </div>
      <span
        id="upsBadge"
        className={`hg-dm-status-pill hg-pill-${upsModel.tone} tabular-nums`}
      >
        {upsModel.badgeLabel}
      </span>
    </div>

    <div className="hg-ups-body">
      <div className="hg-ups-status-col">
        <div id="upsPowerState" className="hg-ups-headline tabular-nums">
          {upsModel.headline}
        </div>
        <div id="upsTimerState" className="hg-ups-desc">
          {upsModel.description}
          {upsStale && basePath.startsWith('/plugin/') && '也可从局域网 Hub 打开设备管家查看实时读数。'}
        </div>

        <div id="upsDevicePower" className="hg-ups-desc">NAS 工作模式 · {upsModel.devicePowerText}</div>
        <div className="hg-ups-dimensions">
          <div className="hg-ups-dim-item">
            <span className="hg-ups-dim-label">NAS 供电来源</span>
            <strong className="hg-ups-dim-val tabular-nums">{upsModel.supplyText}</strong>
          </div>
          <div className="hg-ups-dim-item">
            <span className="hg-ups-dim-label">外接 UPS 连接</span>
            <strong className="hg-ups-dim-val tabular-nums">{upsModel.connectionText}</strong>
          </div>
          <div className="hg-ups-dim-item">
            <span className="hg-ups-dim-label">外接 UPS 健康</span>
            <strong className="hg-ups-dim-val tabular-nums">{upsModel.healthText}</strong>
          </div>
        </div>
      </div>

      {/* Policy Toggle Control Card */}
      <div className="hg-ups-control-col">
        <label className="hg-ups-switch-label" htmlFor="upsPolicyToggle">
          <div className="hg-ups-switch-copy">
            <span className="hg-ups-switch-title">
              设备管家关机策略 · {upsModel.policyText}
            </span>
            <span className="hg-ups-switch-note">
              {upsPolicySyncState === 'submitting'
                ? '正在提交策略变更…'
                : upsPolicySyncState === 'reconciling'
                  ? '策略提交结果待确认，正在向服务端对账…'
                  : upsPolicySyncState === 'unconfirmed'
                    ? '策略状态待确认（对账失败，请点击下方重新同步确认服务端生效状态）'
                    : upsModel.policyOffNotice}
            </span>
          </div>
          {upsModel.toggleChecked !== null && (
            <span className="hg-ups-switch-control">
              <input
                id="upsPolicyToggle"
                type="checkbox"
                role="switch"
                className="hg-ups-checkbox"
                checked={upsModel.toggleChecked}
                disabled={upsModel.toggleDisabled || upsMutating || Boolean(liveError)}
                onChange={(e) => onTogglePolicy(e.target.checked)}
              />
              <span className="hg-ups-slider" aria-hidden="true" />
            </span>
          )}
        </label>
        {upsPolicySyncState === 'unconfirmed' && (
          <div id="upsSyncUnconfirmedBanner" className="hg-ups-unconfirmed-banner" role="alert">
            <span>上次策略提交结果未确认（对账请求失败），请同步服务端最新策略状态。</span>
            <button
              id="upsResyncBtn"
              type="button"
              className="hg-btn hg-btn-glass"
              onClick={onResync}
            >
              重新同步状态
            </button>
          </div>
        )}
      </div>
    </div>

    {/* Type C Countdown ProgressBar placed full-width below both columns */}
    {upsModel.countdownBar && (
      <div className="hg-ups-countdown-box">
        <ProgressBar
          model={upsModel.countdownBar}
          ariaLabel="设备管家关机倒计时进度"
          showHeader
        />
      </div>
    )}
  </section>
);
