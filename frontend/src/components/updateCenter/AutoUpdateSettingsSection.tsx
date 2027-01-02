import {
  autoUpdateHistoryStatusMeta,
  formatAutoUpdateTimestamp,
  formatVersionTransition,
  type AutoUpdateConfig,
} from '../../lib/autoUpdateState';
import type { UpdateCenterSnapshot } from '../../lib/updateCenterState';
import { HyperGlassCheckbox } from '../HyperGlassCheckbox';

export interface AutoUpdateSettingsSectionProps {
  autoState: UpdateCenterSnapshot['auto'] | null;
  autoConfig: AutoUpdateConfig;
  autoDisabled: boolean;
  autoError: string;
  onUpdateAutoConfig: (patch: Partial<AutoUpdateConfig>) => Promise<void>;
}

export function AutoUpdateSettingsSection({
  autoState,
  autoConfig,
  autoDisabled,
  autoError,
  onUpdateAutoConfig,
}: AutoUpdateSettingsSectionProps) {
  return (
    <>
      <div className="hg-uc-auto-switches">
        <label className="hg-ups-switch-label hg-uc-switch-row" htmlFor="hub-auto-update-switch">
          <span className="hg-ups-switch-copy">
            <span className="hg-ups-switch-title">自动更新 Hub</span>
            <span className="hg-ups-switch-note">识别设备空闲时段后，不定期检查并自动更新 Hub 稳定版</span>
          </span>
          <span className="hg-ups-switch-control">
            <input
              id="hub-auto-update-switch"
              data-testid="hub-auto-update-switch"
              type="checkbox"
              role="switch"
              aria-label="自动更新 Hub"
              className="hg-ups-checkbox"
              checked={autoConfig.autoUpdateHub}
              disabled={autoDisabled}
              onChange={(e) => void onUpdateAutoConfig({ autoUpdateHub: e.target.checked })}
            />
            <span className="hg-ups-slider" aria-hidden="true" />
          </span>
        </label>

        <label className="hg-ups-switch-label hg-uc-switch-row" htmlFor="plugin-auto-update-switch">
          <span className="hg-ups-switch-copy">
            <span className="hg-ups-switch-title">自动更新插件</span>
            <span className="hg-ups-switch-note">设备与插件空闲时自动升级兼容版本，默认仅更新内置第一方源（已忽略项会自动跳过）</span>
          </span>
          <span className="hg-ups-switch-control">
            <input
              id="plugin-auto-update-switch"
              data-testid="plugin-auto-update-switch"
              type="checkbox"
              role="switch"
              aria-label="自动更新插件"
              className="hg-ups-checkbox"
              checked={autoConfig.autoUpdatePlugins}
              disabled={autoDisabled}
              onChange={(e) => void onUpdateAutoConfig({ autoUpdatePlugins: e.target.checked })}
            />
            <span className="hg-ups-slider" aria-hidden="true" />
          </span>
        </label>

        {autoConfig.autoUpdatePlugins && (
          <div className="hg-uc-auto-sub">
            <HyperGlassCheckbox
              id="plugin-auto-update-third-party"
              testId="plugin-auto-update-third-party"
              checked={autoConfig.includeThirdPartySources}
              disabled={autoDisabled}
              onChange={(checked) => void onUpdateAutoConfig({ includeThirdPartySources: checked })}
              label={(
                <span className="hg-uc-auto-sub-label">
                  <strong>允许自动更新第三方软件源插件</strong>
                  <span>仅包含已启用且公钥已信任的订阅源；不兼容或已忽略的版本仍会跳过</span>
                </span>
              )}
            />
          </div>
        )}
      </div>

      {autoError && <div className="hg-uc-error" role="alert">{autoError}</div>}

      {autoState && (
        <>
          <div className="hg-uc-auto-card">
            <div className="hg-uc-auto-section-title">智能空闲调度状态</div>
            <dl className="hg-uc-auto-meta">
              <dt>识别空闲时段</dt>
              <dd className="tabular-nums">
                {autoState.idleProfile.windowLabel}
                {autoState.idleProfile.learning
                  ? `（学习中 ${autoState.idleProfile.sampleHours}/${autoState.idleProfile.requiredSampleHours} 小时）`
                  : `（已学习 ${autoState.idleProfile.sampleHours} 小时）`}
              </dd>
              <dt>当前空闲状态</dt>
              <dd>
                {autoState.idleProfile.currentlyIdle
                  ? '当前满足系统空闲条件'
                  : autoState.idleProfile.idleReason || '暂未进入空闲更新窗口'}
              </dd>
              <dt>上次自动检查</dt>
              <dd className="tabular-nums">{formatAutoUpdateTimestamp(autoState.lastCheckAt)}</dd>
              <dt>下次预计检查</dt>
              <dd className="tabular-nums">{formatAutoUpdateTimestamp(autoState.nextCheckAt)}</dd>
            </dl>
          </div>

          {autoState.pausedTargets.length > 0 && (
            <div className="hg-uc-auto-card hg-uc-auto-paused">
              <div className="hg-uc-auto-section-title">已暂停自动重试的版本</div>
              <ul>
                {autoState.pausedTargets.map((item) => (
                  <li key={item.targetKey}>
                    <strong>{item.targetName}</strong>
                    <span className="tabular-nums"> {item.version}</span>
                    <span>：{item.reason}</span>
                  </li>
                ))}
              </ul>
            </div>
          )}

          <div className="hg-uc-auto-card hg-uc-auto-history">
            <div className="hg-uc-auto-section-title">最近自动更新记录</div>
            {autoState.history.length === 0 ? (
              <p className="hg-uc-auto-empty">暂无自动更新或跳过记录</p>
            ) : (
              <ul>
                {autoState.history.map((item, idx) => {
                  const meta = autoUpdateHistoryStatusMeta(item.status);
                  return (
                    <li key={`${item.timestamp}-${item.targetId}-${idx}`}>
                      <div className="hg-uc-history-head">
                        <span className="hg-uc-history-name">
                          {item.targetName}
                          <small className="tabular-nums">
                            {' '}
                            {formatVersionTransition(item.fromVersion, item.toVersion)}
                          </small>
                        </span>
                        <span className={`hg-uc-history-badge is-${meta.tone}`}>
                          {meta.label}
                        </span>
                      </div>
                      <div className="hg-uc-history-meta">
                        <span className="tabular-nums">{formatAutoUpdateTimestamp(item.timestamp)}</span>
                        {item.reason && <span> · {item.reason}</span>}
                      </div>
                    </li>
                  );
                })}
              </ul>
            )}
          </div>
        </>
      )}
    </>
  );
}
