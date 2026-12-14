import { useCallback, useEffect, useRef, useState } from 'react';
import marketIcon from '../../../assets/icons/hub-store.svg?inline';
import {
  autoUpdateHistoryStatusMeta,
  formatAutoUpdateSummary,
  formatAutoUpdateTimestamp,
  formatVersionTransition,
  type AutoUpdateConfig,
  type AutoUpdateStatusPayload,
} from '../lib/autoUpdateState';
import { HyperGlassCheckbox } from './HyperGlassCheckbox';
import { HyperGlassIcon } from './HyperGlassIcon';
import { HyperGlassModal } from './HyperGlassModal';

interface HubUpdate {
  currentVersion: string;
  latestVersion?: string;
  status: 'idle' | 'no_release' | 'up_to_date' | 'available' | 'installing' | 'succeeded' | 'failed';
  message?: string;
}

interface Props {
  apiUrl: string;
  buildHeaders: (json?: boolean, csrf?: boolean) => Record<string, string>;
  onAuthExpired: (message: string) => void;
  onClose: () => void;
}

const author = 'zhao0349';
const authorUrl = `https://github.com/${author}`;
const project = 'xiaomi-nas-plugin-hub';
type Action = 'status' | 'check' | 'install';

function updateMessage(update: HubUpdate | null): string {
  switch (update?.status) {
    case 'available': return `发现新版本 ${update.latestVersion}`;
    case 'up_to_date': return '未发现更新';
    case 'no_release': return '未发现更新。暂无可获取的公开稳定版。';
    case 'installing': return update.message || '正在安装更新，服务重启后会自动连接。';
    case 'succeeded': return `已更新至 ${update.currentVersion}`;
    case 'failed': return update.message || '更新失败，请重新检查。';
    default: return '';
  }
}

export function HubAboutDialog({ apiUrl, buildHeaders, onAuthExpired, onClose }: Props) {
  const [update, setUpdate] = useState<HubUpdate | null>(null);
  const [busy, setBusy] = useState<Action | null>('status');
  const [error, setError] = useState('');
  const [watching, setWatching] = useState(false);
  const [autoState, setAutoState] = useState<AutoUpdateStatusPayload | null>(null);
  const [autoSaving, setAutoSaving] = useState(false);
  const [autoError, setAutoError] = useState('');
  const [detailsOpen, setDetailsOpen] = useState(false);
  const lifetime = useRef<AbortController | null>(null);

  const loadAutoStatus = useCallback(async (signal: AbortSignal) => {
    try {
      const response = await fetch(`${apiUrl}/auto`, {
        method: 'GET',
        headers: buildHeaders(false, false),
        credentials: 'same-origin',
        cache: 'no-store',
        signal,
      });
      if (response.status === 401) {
        if (!signal.aborted) onAuthExpired('登录会话已失效，请重新登录。');
        return;
      }
      const result = await response.json().catch(() => null);
      if (signal.aborted) return;
      if (!response.ok || !result?.ok) {
        throw new Error(result?.error || `读取自动更新设置失败（HTTP ${response.status}）`);
      }
      setAutoState(result as AutoUpdateStatusPayload);
      setAutoError('');
    } catch (err) {
      if (!signal.aborted) {
        setAutoError(err instanceof Error ? err.message : '无法读取自动更新设置。');
      }
    }
  }, [apiUrl, buildHeaders, onAuthExpired]);

  const request = useCallback(async (action: Action, signal: AbortSignal, version?: string) => {
    const write = action !== 'status';
    const response = await fetch(write ? `${apiUrl}/${action}` : apiUrl, {
      method: write ? 'POST' : 'GET',
      headers: buildHeaders(write, write),
      credentials: 'same-origin',
      cache: 'no-store',
      body: write ? JSON.stringify(version ? { version } : {}) : undefined,
      signal,
    });
    if (response.status === 401) {
      if (!signal.aborted) onAuthExpired('登录会话已失效，请重新登录。');
      return;
    }
    const result = await response.json().catch(() => null);
    if (signal.aborted) return;
    if (!response.ok || !result?.ok) {
      // A proxy may briefly replace the install response while Hub restarts.
      if (action === 'install' && result === null && [502, 503, 504].includes(response.status)) {
        setWatching(true);
        return;
      }
      throw new Error(result?.error || `Hub 请求失败（HTTP ${response.status}）`);
    }
    // A saved release lookup should never offer an install before a fresh check in this dialog.
    const cachedCheck = action === 'status' && ['available', 'up_to_date', 'no_release'].includes(result.status);
    setUpdate(cachedCheck ? { currentVersion: result.currentVersion, status: 'idle' } : result);
    setError('');
    setWatching(result.status === 'installing');
    return result as HubUpdate;
  }, [apiUrl, buildHeaders, onAuthExpired]);

  useEffect(() => {
    const controller = new AbortController();
    lifetime.current = controller;
    void loadAutoStatus(controller.signal);
    request('status', controller.signal).catch((err: Error) => {
      if (!controller.signal.aborted) setError(err.message);
    }).finally(() => {
      if (!controller.signal.aborted) setBusy(null);
    });
    return () => controller.abort();
  }, [loadAutoStatus, request]);

  useEffect(() => {
    if (!watching) return;
    const controller = new AbortController();
    let timer: number;
    const poll = async () => {
      try {
        const result = await request('status', controller.signal);
        if (result?.status !== 'installing') {
          if (lifetime.current) {
            void loadAutoStatus(lifetime.current.signal);
          }
          return;
        }
      } catch {
        if (!controller.signal.aborted) setError('暂时无法连接 Hub，正在重新连接…');
      }
      if (!controller.signal.aborted) timer = window.setTimeout(poll, 2000);
    };
    timer = window.setTimeout(poll, 1500);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [loadAutoStatus, request, watching]);

  const canInstall = !error && update?.status === 'available' && Boolean(update.latestVersion);
  const action = canInstall ? 'install' : 'check';
  const runAction = async () => {
    const signal = lifetime.current?.signal;
    if (!signal || busy || watching) return;
    setBusy(action);
    setError('');
    try {
      await request(action, signal, canInstall ? update?.latestVersion : undefined);
      void loadAutoStatus(signal);
    } catch (err) {
      if (signal.aborted) return;
      if (action === 'install' && err instanceof TypeError) {
        setWatching(true);
      } else {
        setError(err instanceof Error ? err.message : '更新请求失败，请重试。');
      }
    } finally {
      if (!signal.aborted) setBusy(null);
    }
  };

  const updateAutoSetting = async (patch: Partial<AutoUpdateConfig>) => {
    const signal = lifetime.current?.signal;
    if (!signal || autoSaving) return;
    setAutoSaving(true);
    setAutoError('');
    try {
      const response = await fetch(`${apiUrl}/auto`, {
        method: 'POST',
        headers: buildHeaders(true, true),
        credentials: 'same-origin',
        cache: 'no-store',
        body: JSON.stringify(patch),
        signal,
      });
      if (response.status === 401) {
        if (!signal.aborted) onAuthExpired('登录会话已失效，请重新登录。');
        return;
      }
      const result = await response.json().catch(() => null);
      if (signal.aborted) return;
      if (!response.ok || !result?.ok) {
        throw new Error(result?.error || `保存自动更新设置失败（HTTP ${response.status}）`);
      }
      setAutoState(result as AutoUpdateStatusPayload);
    } catch (err) {
      if (!signal.aborted) {
        setAutoError(err instanceof Error ? err.message : '保存自动更新设置失败。');
      }
    } finally {
      if (!signal.aborted) setAutoSaving(false);
    }
  };

  const active = Boolean(busy) || watching;
  const message = error || (watching && update?.status !== 'installing' ? '正在重新连接 Hub…' : updateMessage(update));
  const autoConfig: AutoUpdateConfig = autoState?.config ?? {
    autoUpdateHub: false,
    autoUpdatePlugins: false,
    includeThirdPartySources: false,
  };
  const autoSummary = formatAutoUpdateSummary(autoState);
  const autoDisabled = autoSaving || !autoState;

  return (
    <HyperGlassModal
      isOpen
      modalId="hub-about"
      triggerElementId="hubMoreMenuBtn"
      closeButtonAutoFocus
      ariaLabel="关于 Xiaomi NAS Plugin Hub"
      closeAriaLabel="关闭关于"
      onClose={onClose}
      title={
        <span className="hub-about-identity">
          <img src={marketIcon} width={54} height={54} alt="" />
          <span>Xiaomi NAS Plugin Hub
            <small>{update ? `当前 Hub 版本 ${update.currentVersion}` : busy ? '正在读取 Hub 版本…' : 'Hub 版本暂不可用'}</small>
          </span>
        </span>
      }
    >
      <dl className="hub-about-details">
        <dt>作者</dt>
        <dd>
          <a href={authorUrl} target="_blank" rel="noopener noreferrer">
            <span>{author}</span><HyperGlassIcon name="open-external" size={13} />
          </a>
        </dd>
        <dt>开源地址</dt>
        <dd>
          <a href={`${authorUrl}/${project}`} target="_blank" rel="noopener noreferrer">
            <span>github.com/<wbr />{author}/<wbr />{project}</span><HyperGlassIcon name="open-external" size={13} />
          </a>
        </dd>
        <dt>开源协议</dt>
        <dd><code>GPL-v3-only</code></dd>
      </dl>
      <div className="hub-about-update">
        <div>
          <span className="hub-about-label">Hub 更新</span>
          <div role="status" className={(!watching && error) || update?.status === 'failed' ? 'hub-about-error' : undefined}>
            {busy !== 'check' && message}
          </div>
        </div>
        <button type="button" className={`hg-btn ${canInstall ? 'hg-btn-primary' : 'hg-btn-glass'}`}
          disabled={active} onClick={() => void runAction()}>
          <HyperGlassIcon name={active ? 'spinner' : canInstall ? 'download-install' : 'refresh'} size={15} className={active ? 'hg-spin' : undefined} />
          {watching || busy === 'install' ? '安装中…' : busy === 'check' ? '检查中…' : canInstall ? '一键安装' : '检查更新'}
        </button>
      </div>

      <div className="hub-about-auto" data-testid="hub-about-auto">
        <div className="hub-about-auto-switches">
          <label className="hg-ups-switch-label hub-about-switch-row" htmlFor="hub-auto-update-switch">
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
                onChange={(e) => void updateAutoSetting({ autoUpdateHub: e.target.checked })}
              />
              <span className="hg-ups-slider" aria-hidden="true" />
            </span>
          </label>

          <label className="hg-ups-switch-label hub-about-switch-row" htmlFor="plugin-auto-update-switch">
            <span className="hg-ups-switch-copy">
              <span className="hg-ups-switch-title">自动更新插件</span>
              <span className="hg-ups-switch-note">设备与插件空闲时自动升级兼容版本，默认仅更新内置第一方源</span>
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
                onChange={(e) => void updateAutoSetting({ autoUpdatePlugins: e.target.checked })}
              />
              <span className="hg-ups-slider" aria-hidden="true" />
            </span>
          </label>

          {autoConfig.autoUpdatePlugins && (
            <div className="hub-about-auto-sub">
              <HyperGlassCheckbox
                id="plugin-auto-update-third-party"
                testId="plugin-auto-update-third-party"
                checked={autoConfig.includeThirdPartySources}
                disabled={autoDisabled}
                onChange={(checked) => void updateAutoSetting({ includeThirdPartySources: checked })}
                label={(
                  <span className="hub-about-auto-sub-label">
                    <strong>允许自动更新第三方软件源插件</strong>
                    <span>仅包含已启用且公钥已信任的订阅源；不兼容或需清理数据的版本仍会跳过</span>
                  </span>
                )}
              />
            </div>
          )}
        </div>

        {(autoError || autoState) && (
          <div className="hub-about-auto-summary" role="status">
            {autoError ? (
              <div className="hub-about-error">{autoError}</div>
            ) : (
              <>
                <div>{autoSummary.idleHint}</div>
                {autoSummary.outcomeHint && (
                  <div className="hub-about-auto-outcome">{autoSummary.outcomeHint}</div>
                )}
              </>
            )}
          </div>
        )}

        {autoState && (
          <div className="hub-about-auto-details-wrap">
            <button
              type="button"
              className="hg-btn hg-btn-glass hub-about-auto-toggle-btn"
              data-testid="hub-auto-update-details-toggle"
              aria-expanded={detailsOpen}
              onClick={() => setDetailsOpen((prev) => !prev)}
            >
              <HyperGlassIcon name={detailsOpen ? 'chevron-down' : 'chevron-right'} size={14} />
              <span>{detailsOpen ? '收起详细信息' : '查看详细信息'}</span>
            </button>

            {detailsOpen && (
              <div className="hub-about-auto-details" data-testid="hub-auto-update-details">
                <dl className="hub-about-auto-meta">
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

                {autoState.pausedTargets.length > 0 && (
                  <div className="hub-about-auto-paused">
                    <div className="hub-about-auto-section-title">已暂停自动重试的版本</div>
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

                <div className="hub-about-auto-history">
                  <div className="hub-about-auto-section-title">最近自动更新记录</div>
                  {autoState.history.length === 0 ? (
                    <p className="hub-about-auto-empty">暂无自动更新或跳过记录</p>
                  ) : (
                    <ul>
                      {autoState.history.map((item, idx) => {
                        const meta = autoUpdateHistoryStatusMeta(item.status);
                        return (
                          <li key={`${item.timestamp}-${item.targetId}-${idx}`}>
                            <div className="hub-about-history-head">
                              <span className="hub-about-history-name">
                                {item.targetName}
                                <small className="tabular-nums">
                                  {' '}
                                  {formatVersionTransition(item.fromVersion, item.toVersion)}
                                </small>
                              </span>
                              <span className={`hub-about-history-badge is-${meta.tone}`}>
                                {meta.label}
                              </span>
                            </div>
                            <div className="hub-about-history-meta">
                              <span className="tabular-nums">{formatAutoUpdateTimestamp(item.timestamp)}</span>
                              {item.reason && <span> · {item.reason}</span>}
                            </div>
                          </li>
                        );
                      })}
                    </ul>
                  )}
                </div>
              </div>
            )}
          </div>
        )}
      </div>
    </HyperGlassModal>
  );
}
