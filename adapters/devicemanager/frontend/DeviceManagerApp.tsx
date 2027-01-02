import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { HyperGlassIcon } from '../../../frontend/src/components/HyperGlassIcon';
import { NotificationBell } from '../../../frontend/src/components/NotificationBell';
import {
  NotificationCenterProvider,
  NotificationToastHost,
  useToast,
} from '../../../frontend/src/components/NotificationCenterProvider';
import { SkipLink } from '../../../frontend/src/components/SkipLink';
import { ThemeProvider, useTheme } from '../../../frontend/src/components/ThemeProvider';
import { useDesktopScrollViewport } from '../../../frontend/src/components/useDesktopScrollViewport';
import {
  WorkbenchErrorState,
  type WorkbenchLoadStatus,
} from '../../../frontend/src/components/WorkbenchErrorState';
import { detectFrontendHostChannel } from '../../../frontend/src/lib/navigation';
import { DockerContainersPanel } from './components/DockerContainersPanel';
import { HardwareAlertsPanel } from './components/HardwareAlertsPanel';
import { InteractiveChart } from './components/InteractiveChart';
import { SmartDrivesPanel, type PendingWakeConfirm } from './components/SmartDrivesPanel';
import { TelemetryBentoGrid } from './components/TelemetryBentoGrid';
import { UpsMonitorConnection } from './components/UpsMonitorConnection';
import { UpsProtectionPanel } from './components/UpsProtectionPanel';
import {
  buildApiUrl,
  createDeviceManagerRuntimeController,
  receiveUps,
  resolveDeviceManagerBasePath,
  resolveDeviceManagerMarketPath,
  resolveMetaToken,
  selectUpsReading,
} from './runtime/controller';
import type {
  DetailsSnapshotPayload,
  DeviceManagerMountContext,
  DeviceManagerRuntimeController,
  LiveSnapshotPayload,
  UpsObservation,
  UpsPolicySyncState,
} from './runtime/types';
import type { HistoryMetricKey, HistoryPoint } from './state/chartGeometry';
import {
  createDefaultAlertRules,
  createDefaultSmartSchedule,
  deriveDockerContainerModel,
  deriveDockerHeaderLabel,
  deriveDrivesHeaderLabel,
  deriveSmartDriveModel,
  deriveUpsPanelModel,
  type AlertRulesConfig,
  type AlertsPayload,
  type SmartScheduleConfig,
  type SmartTestsPayload,
} from './state/hardwareModels';
import { formatUptimeZh, formatWallClockTime } from './state/pollingAndFormat';

const EMPTY_HISTORY_POINTS: ReadonlyArray<HistoryPoint> = [];

export const DeviceManagerWorkbench: React.FC<{
  context?: DeviceManagerMountContext;
}> = ({ context }) => {
  const { resolvedTheme } = useTheme();
  const basePath = useMemo(
    () => resolveDeviceManagerBasePath(context?.basePath, context?.shadowHost),
    [context?.basePath, context?.shadowHost],
  );
  const sessionToken = useMemo(
    () => resolveMetaToken('session-token', context?.session, context?.shadowHost),
    [context?.session, context?.shadowHost],
  );
  const csrfToken = useMemo(
    () => resolveMetaToken('csrf-token', context?.csrf, context?.shadowHost),
    [context?.csrf, context?.shadowHost],
  );

  const [{ live, readings }, setSnapshots] = useState(() => {
    const live = context?.initialLive ?? null;
    return { live, readings: receiveUps({}, 'live', live?.ups, live?.ups?.sampledAtMs, performance.now()) };
  });
  const [details, setDetails] = useState<DetailsSnapshotPayload | null>(
    () => context?.initialDetails ?? null,
  );
  const setLive = useCallback((update: (prev: LiveSnapshotPayload | null) => LiveSnapshotPayload | null) => {
    const now = performance.now();
    setSnapshots(prev => {
      const live = update(prev.live);
      return { live, readings: receiveUps(prev.readings, 'live', live?.ups, live?.ups?.sampledAtMs, now) };
    });
  }, []);
  const acceptObservation = useCallback((source: 'watch' | 'monitor', next: UpsObservation | null) => {
    const now = performance.now();
    setSnapshots(prev => ({ ...prev, readings: next
      ? receiveUps(prev.readings, source, next.ups, next.sampledAtMs, now)
      : { live: prev.readings.live } })); // policy changes invalidate both observation channels
  }, []);
  const onWatch = useCallback((next: UpsObservation | null) => acceptObservation('watch', next), [acceptObservation]);
  const onMonitor = useCallback((next: UpsObservation) => acceptObservation('monitor', next), [acceptObservation]);
  const [activeMetric, setActiveMetric] = useState<HistoryMetricKey>('cpuPercent');
  const [refreshing, setRefreshing] = useState<boolean>(false);
  const [upsMutating, setUpsMutating] = useState<boolean>(false);
  const [upsPolicySyncState, setUpsPolicySyncState] = useState<UpsPolicySyncState>(
    () => context?.initialPolicySyncState ?? 'idle',
  );
  const [liveError, setLiveError] = useState<string | null>(null);
  const [detailsError, setDetailsError] = useState<string | null>(null);
  const [loadStatus, setLoadStatus] = useState<WorkbenchLoadStatus>(() =>
    context?.initialLive ? 'ready' : 'loading',
  );
  const [pageHidden, setPageHidden] = useState<boolean>(() =>
    typeof document !== 'undefined' ? Boolean(document.hidden) : false,
  );
  const [smartActionBusy, setSmartActionBusy] = useState<Record<string, boolean>>({});
  const [pendingWakeConfirm, setPendingWakeConfirm] = useState<PendingWakeConfirm | null>(null);
  const [schedulerOpen, setSchedulerOpen] = useState<boolean>(false);
  const [scheduleDraft, setScheduleDraft] = useState<SmartScheduleConfig>(() =>
    createDefaultSmartSchedule(),
  );
  const [scheduleDirty, setScheduleDirty] = useState<boolean>(false);
  const [scheduleSaving, setScheduleSaving] = useState<boolean>(false);
  const [alertRulesOpen, setAlertRulesOpen] = useState<boolean>(false);
  const [alertDraft, setAlertDraft] = useState<AlertRulesConfig>(() =>
    createDefaultAlertRules(),
  );
  const [alertDirty, setAlertDirty] = useState<boolean>(false);
  const [alertSaving, setAlertSaving] = useState<boolean>(false);

  const controllerRef = useRef<DeviceManagerRuntimeController | null>(null);
  const showToast = useToast();

  // Sync resolved theme to ShadowRoot host element and .dm-shell when embedded in Hub Store
  useEffect(() => {
    const shadowTarget = context?.shadowHost;
    if (!shadowTarget) {
      return;
    }
    const hostEl =
      'host' in shadowTarget && shadowTarget.host instanceof HTMLElement
        ? shadowTarget.host
        : shadowTarget instanceof HTMLElement
          ? shadowTarget
          : null;
    if (hostEl) {
      hostEl.setAttribute('data-theme', resolvedTheme);
    }
    if ('querySelector' in shadowTarget && typeof shadowTarget.querySelector === 'function') {
      const innerShell = shadowTarget.querySelector('.dm-shell');
      if (innerShell instanceof HTMLElement) {
        innerShell.setAttribute('data-theme', resolvedTheme);
      }
    }
  }, [context?.shadowHost, resolvedTheme]);

  // Dual-Channel Polling Lifecycle (2s /api/live, 15s /api/details) + visibilitychange pause
  const shellRef = useRef<HTMLDivElement | null>(null);
  const hostChannel = useMemo(() => detectFrontendHostChannel(), []);
  useDesktopScrollViewport(hostChannel, shellRef);

  useEffect(() => {
    const ctrl = createDeviceManagerRuntimeController({
      basePath,
      sessionToken,
      csrfToken,
      assetBase: context?.assetBase,
      onLiveUpdate: (nextLive) => {
        setLive(nextLive);
        setLoadStatus('ready');
      },
      onUpsObservation: onWatch,
      onDetailsUpdate: (nextDetails) => setDetails(nextDetails),
      onToast: showToast,
      onPageHiddenChange: setPageHidden,
      onMutatingChange: setUpsMutating,
      onPolicySyncStateChange: setUpsPolicySyncState,
      onChannelError: (message, channel) => {
        if (channel === 'live') {
          setLiveError(message);
        } else {
          setDetailsError(message);
        }
        if (message) {
          setLoadStatus('error');
        }
      },
    });
    controllerRef.current = ctrl;
    ctrl.start();
    return () => {
      ctrl.stop();
      if (controllerRef.current === ctrl) {
        controllerRef.current = null;
      }
    };
  }, [basePath, context?.assetBase, csrfToken, sessionToken, showToast, onWatch, setLive]);

  const handleManualRefresh = useCallback(async () => {
    if (!controllerRef.current) {
      return;
    }
    setRefreshing(true);
    try {
      await controllerRef.current.refreshAll();
    } finally {
      setRefreshing(false);
    }
  }, []);

  const handleToggleUpsPolicy = useCallback(
    async (nextEnabled: boolean) => {
      if (!controllerRef.current || upsMutating) {
        return;
      }
      await controllerRef.current.toggleUpsPolicy(nextEnabled);
    },
    [upsMutating],
  );

  // Sync draft configs from server details unless user has unsaved local edits
  useEffect(() => {
    if (details?.smartTests?.schedule && !scheduleDirty) {
      setScheduleDraft(details.smartTests.schedule);
    }
  }, [details?.smartTests?.schedule, scheduleDirty]);

  useEffect(() => {
    if (details?.alerts?.rules && !alertDirty) {
      setAlertDraft(details.alerts.rules);
    }
  }, [details?.alerts?.rules, alertDirty]);

  const postAuthenticatedJson = useCallback(
    async (relPath: string, payload: unknown): Promise<{ status: number; ok: boolean; body: Record<string, unknown> | null }> => {
      const headers: Record<string, string> = {
        Accept: 'application/json',
        'Content-Type': 'application/json',
      };
      if (sessionToken) {
        headers['X-DeviceManager-Session'] = sessionToken;
      }
      if (csrfToken) {
        headers['X-CSRF-Token'] = csrfToken;
      }
      const resp = await fetch(buildApiUrl(basePath, relPath, context?.assetBase), {
        method: 'POST',
        credentials: 'same-origin',
        cache: 'no-store',
        headers,
        body: JSON.stringify(payload),
      });
      const body = (await resp.json().catch(() => null)) as Record<string, unknown> | null;
      return { status: resp.status, ok: resp.ok, body };
    },
    [basePath, context?.assetBase, csrfToken, sessionToken],
  );

  const handleSmartTestAction = useCallback(
    async (device: string, action: 'short' | 'long' | 'abort', options?: { confirmWake?: boolean; isStandby?: boolean }) => {
      if (action !== 'abort' && options?.isStandby && !options?.confirmWake) {
        setPendingWakeConfirm({ device, action, powerState: 'standby' });
        return;
      }
      setSmartActionBusy((prev) => ({ ...prev, [device]: true }));
      try {
        const res = await postAuthenticatedJson('api/smart/test', {
          device,
          action,
          ...(action !== 'abort' ? { confirmWake: Boolean(options?.confirmWake) } : {}),
        });
        if (res.status === 409 && res.body?.errorCode === 'STANDBY_CONFIRM_REQUIRED' && action !== 'abort') {
          const ps = res.body?.powerState === 'unknown' ? 'unknown' : 'standby';
          setPendingWakeConfirm({ device, action, powerState: ps });
          showToast(
            String(
              res.body?.error ||
                (ps === 'unknown'
                  ? '目标硬盘电源状态未知，请确认后继续'
                  : '目标硬盘处于休眠状态，请确认唤醒后继续'),
            ),
          );
          return;
        }
        if (!res.ok || res.body?.ok !== true) {
          throw new Error(String(res.body?.error || `SMART 自检操作失败 (${res.status})`));
        }
        setPendingWakeConfirm((prev) => (prev?.device === device ? null : prev));
        if (res.body?.smartTests) {
          const nextSmartTests = res.body.smartTests as SmartTestsPayload;
          setDetails((prev) => (prev ? { ...prev, smartTests: nextSmartTests } : prev));
        }
        showToast(
          action === 'abort'
            ? `已中止 ${device} 的 SMART 自检`
            : `已启动 ${device} SMART ${action === 'short' ? '快速' : '扩展'}自检`,
        );
        void controllerRef.current?.fetchDetails({ force: true });
      } catch (err) {
        showToast(err instanceof Error ? err.message : 'SMART 自检操作失败');
      } finally {
        setSmartActionBusy((prev) => ({ ...prev, [device]: false }));
      }
    },
    [postAuthenticatedJson, showToast],
  );

  const handleSaveSchedule = useCallback(async () => {
    setScheduleSaving(true);
    try {
      const res = await postAuthenticatedJson('api/smart/schedule', {
        quick: scheduleDraft.quick,
        extended: scheduleDraft.extended,
        skipStandby: scheduleDraft.skipStandby,
        devices: scheduleDraft.devices,
      });
      if (!res.ok || res.body?.ok !== true) {
        throw new Error(String(res.body?.error || `保存定时自检计划失败 (${res.status})`));
      }
      setScheduleDirty(false);
      if (res.body?.smartTests) {
        const nextSmartTests = res.body.smartTests as SmartTestsPayload;
        setDetails((prev) => (prev ? { ...prev, smartTests: nextSmartTests } : prev));
      }
      showToast('已保存 SMART 定时自检计划');
    } catch (err) {
      showToast(err instanceof Error ? err.message : '保存定时自检计划失败');
    } finally {
      setScheduleSaving(false);
    }
  }, [postAuthenticatedJson, scheduleDraft, showToast]);

  const handleSaveAlertRules = useCallback(async () => {
    setAlertSaving(true);
    try {
      const res = await postAuthenticatedJson('api/alerts/rules', alertDraft);
      if (!res.ok || res.body?.ok !== true) {
        throw new Error(String(res.body?.error || `保存告警规则失败 (${res.status})`));
      }
      setAlertDirty(false);
      if (res.body?.alerts) {
        const nextAlerts = res.body.alerts as AlertsPayload;
        setDetails((prev) => (prev ? { ...prev, alerts: nextAlerts } : prev));
      }
      showToast('已保存硬件告警规则');
    } catch (err) {
      showToast(err instanceof Error ? err.message : '保存告警规则失败');
    } finally {
      setAlertSaving(false);
    }
  }, [alertDraft, postAuthenticatedJson, showToast]);

  const handleScheduleDraftChange = useCallback(
    (updater: (prev: SmartScheduleConfig) => SmartScheduleConfig) => {
      setScheduleDirty(true);
      setScheduleDraft(updater);
    },
    [],
  );

  const handleAlertDraftChange = useCallback(
    (updater: (prev: AlertRulesConfig) => AlertRulesConfig) => {
      setAlertDirty(true);
      setAlertDraft(updater);
    },
    [],
  );

  const activeSmartTests = details?.smartTests?.active ?? {};
  const smartTestHistory = details?.smartTests?.history ?? [];
  const activeAlerts = live?.alertSummary?.activeAlerts ?? details?.alerts?.activeAlerts ?? [];
  const recentAlertEvents = details?.alerts?.recentEvents ?? [];

  const [, refreshUpsClock] = useState(0);
  const { ups: upsSample, sampledAtMs: upsSampleAt, stale: upsStale, expiresAt } =
    selectUpsReading(readings, Boolean(liveError), performance.now());
  const upsTime = upsSampleAt != null ? formatWallClockTime(upsSampleAt, true) : undefined;
  useEffect(() => {
    if (expiresAt == null) return;
    const timeout = window.setTimeout(() => refreshUpsClock(n => n + 1),
      Math.max(0, Math.ceil(expiresAt - performance.now())));
    return () => window.clearTimeout(timeout);
  }, [expiresAt]);
  const upsModel = deriveUpsPanelModel(upsSample, upsStale, upsTime);

  const driveModels = useMemo(
    () => (details?.drives?.items ?? []).map(deriveSmartDriveModel),
    [details?.drives?.items],
  );

  const containerModels = useMemo(
    () => (details?.docker?.containers ?? []).map(deriveDockerContainerModel),
    [details?.docker?.containers],
  );

  const drivesHeaderLabel = useMemo(
    () => deriveDrivesHeaderLabel(details?.drives?.cachedAtMs, details?.drives?.ttlSec ?? 300),
    [details?.drives?.cachedAtMs, details?.drives?.ttlSec],
  );

  const dockerHeaderLabel = useMemo(
    () =>
      deriveDockerHeaderLabel(
        details?.docker?.cachedAtMs,
        details?.docker?.statsTtlSec ?? 10,
      ),
    [details?.docker?.cachedAtMs, details?.docker?.statsTtlSec],
  );

  const thermalSummary = live?.sensors?.summary;
  const tempItems = (live?.sensors?.temperatures ?? []).filter(
    (item) => typeof item.celsius === 'number' && Number.isFinite(item.celsius),
  );
  const maxTempValue =
    typeof thermalSummary?.maxCelsius === 'number' && Number.isFinite(thermalSummary.maxCelsius)
      ? thermalSummary.maxCelsius
      : tempItems.length > 0
        ? Math.max(...tempItems.map((item) => item.celsius))
        : null;
  const maxTempText = maxTempValue !== null ? `${maxTempValue.toFixed(1)}°C` : '--°C';
  const avgTempValue =
    typeof thermalSummary?.avgCelsius === 'number' && Number.isFinite(thermalSummary.avgCelsius)
      ? thermalSummary.avgCelsius
      : tempItems.length > 0
        ? tempItems.reduce((sum, item) => sum + item.celsius, 0) / tempItems.length
        : null;
  const avgTempText = avgTempValue !== null ? `${avgTempValue.toFixed(1)}°C` : '--°C';
  const fanReadings = live?.sensors?.fans ?? [];

  const handleUpsResync = useCallback(() => {
    void controllerRef.current?.fetchLive({ force: true });
  }, []);

  const upsPanelProps = {
    upsModel,
    upsStale,
    basePath,
    upsPolicySyncState,
    upsMutating,
    liveError,
    onTogglePolicy: (nextEnabled: boolean) => void handleToggleUpsPolicy(nextEnabled),
    onResync: handleUpsResync,
  };

  const shellContent = (
    <>
      <SkipLink />
      {/* Top Bar */}
      <header className="hg-topbar">
        <div className="hg-topbar-inner">
          <div className="hg-brand-zone">
            {typeof context?.onReturn === 'function' && (
              <button
                id="returnToMarket"
                type="button"
                className="hg-btn hg-btn-glass hg-btn-return"
                aria-label="返回插件市场"
                onClick={() => context.onReturn?.()}
              >
                <HyperGlassIcon name="arrow-left" size={15} />
                <span>
                  返回<span className="hg-topbar-btn-label">插件市场</span>
                </span>
              </button>
            )}
            <img
              className="hg-brand-logo"
              src={buildApiUrl(basePath, 'icon.svg', context?.assetBase)}
              alt=""
            />
            <h1 className="hg-brand-title">小米 NAS 设备管家</h1>
          </div>

          <div className="hg-topbar-actions">
            <button
              id="refreshBtn"
              type="button"
              className="hg-btn hg-btn-glass hg-btn-refresh"
              aria-label={refreshing ? '正在刷新全部监控数据' : '刷新全部监控数据'}
              disabled={refreshing}
              onClick={() => void handleManualRefresh()}
            >
              <HyperGlassIcon
                name={refreshing ? 'spinner' : 'refresh'}
                size={15}
                className={refreshing ? 'hg-spin' : ''}
              />
              <span className="hg-refresh-text">{refreshing ? '正在刷新…' : '刷新全部'}</span>
            </button>
            <NotificationBell />
          </div>
        </div>
      </header>

      <main id="main-content" tabIndex={-1} className="hg-main hg-dm-main">
        {(liveError || detailsError) && (
          <WorkbenchErrorState
            id="channelErrorBanner"
            variant="inline"
            message={`${liveError || detailsError}${liveError && upsSample?.available && !upsStale ? ' · UPS 仍在更新' : ''}`}
            onRetry={() => void handleManualRefresh()}
            retrying={refreshing}
            retryLabel="重试刷新"
            retryingLabel="正在刷新…"
            retryTestId="dm-channel-error-retry-btn"
          />
        )}
        <section
          id="hostMeta"
          className="hg-status-strip hg-dm-status-strip tabular-nums"
          aria-label="设备运行状态"
          aria-live="polite"
          data-testid="dm-status-strip"
        >
          <span className="hg-status-chip">主机：{live?.hostname || 'Xiaomi-NAS'}</span>
          <span className="hg-status-chip">内核：{live?.kernel || 'Linux'}</span>
          <span className="hg-status-chip">已运行：{formatUptimeZh(live?.uptimeSec)}</span>
          <span id="updatedAtBadge" className="hg-status-chip hg-dm-freshness-tag">
            {liveError
              ? `整机指标暂停更新 · ${live?.updatedAt ? `上次更新于 ${live.updatedAt}` : '等待重新连接'}`
              : live?.updatedAt ? `整机指标更新于 ${live.updatedAt}` : '正在同步整机指标…'}
          </span>
        </section>
        {/* Dynamic Top-Promotion: Render UPS Panel ABOVE overview grid when on battery or UNHEALTH */}
        {upsModel.promotedToTop && (
          <UpsProtectionPanel placement="top-promoted" {...upsPanelProps} />
        )}

        <TelemetryBentoGrid
          live={live}
          liveError={liveError}
          loadStatus={loadStatus}
          maxTempText={maxTempText}
          avgTempText={avgTempText}
          fanCount={fanReadings.length}
        />

        {/* Normal State: Render UPS Panel BELOW overview grid when on AC Adapter and HEALTH */}
        {!upsModel.promotedToTop && (
          <UpsProtectionPanel placement="normal" {...upsPanelProps} />
        )}
        {(hostChannel === 'desktop_micro_app' || hostChannel === 'lan_browser') && (
          <UpsMonitorConnection
            desktop={hostChannel === 'desktop_micro_app'}
            apiRoot={buildApiUrl(basePath, 'api/ups', context?.assetBase)}
            sessionToken={sessionToken}
            csrfToken={csrfToken}
            hidden={pageHidden}
            onReading={onMonitor}
          />
        )}

        {/* 24-Hour Historical Trend Interactive Chart */}
        <section className="hg-dm-panel" aria-label="24 小时历史趋势">
          <div className="hg-dm-panel-head">
            <div className="hg-dm-panel-title-wrap">
              <span className="hg-dm-section-icon" aria-hidden="true">
                <HyperGlassIcon name="plugin-monitoring" size={18} />
              </span>
              <div>
                <h2 className="hg-dm-panel-title">24 小时历史趋势</h2>
              </div>
            </div>
            <span id="historyMeta" className="hg-dm-cache-tag tabular-nums">
              每分钟记录 1 个采样点（最多保留 {details?.history?.maxPoints ?? 1440} 点）
            </span>
          </div>

          <InteractiveChart
            points={details?.history?.points ?? EMPTY_HISTORY_POINTS}
            activeMetric={activeMetric}
            onMetricChange={setActiveMetric}
            intervalSec={details?.history?.intervalSec ?? 60}
            maxPoints={details?.history?.maxPoints ?? 1440}
          />
        </section>

        <SmartDrivesPanel
          details={details}
          driveModels={driveModels}
          drivesHeaderLabel={drivesHeaderLabel}
          activeSmartTests={activeSmartTests}
          smartTestHistory={smartTestHistory}
          smartActionBusy={smartActionBusy}
          pendingWakeConfirm={pendingWakeConfirm}
          onDismissWakeConfirm={() => setPendingWakeConfirm(null)}
          onSmartTestAction={(device, action, options) =>
            void handleSmartTestAction(device, action, options)
          }
          schedulerOpen={schedulerOpen}
          onToggleScheduler={() => setSchedulerOpen((v) => !v)}
          scheduleDraft={scheduleDraft}
          onScheduleDraftChange={handleScheduleDraftChange}
          scheduleSaving={scheduleSaving}
          onSaveSchedule={() => void handleSaveSchedule()}
        />

        {/* Hardware Temperatures & Cooling Fans */}
        <section className="hg-dm-panel" aria-label="硬件温度与风扇转速">
          <div className="hg-dm-panel-head">
            <div className="hg-dm-panel-title-wrap">
              <span className="hg-dm-section-icon" aria-hidden="true">
                <HyperGlassIcon name="cooling-fan" size={18} />
              </span>
              <div>
                <h2 className="hg-dm-panel-title">硬件温度与风扇转速</h2>
              </div>
            </div>
            <span id="sensorBadge" className="hg-dm-cache-tag tabular-nums">
              最高 {maxTempText} · 平均 {avgTempText}
            </span>
          </div>

          <div className="hg-dm-sensor-columns">
            <div>
              <h3 className="hg-dm-subhead">
                <HyperGlassIcon name="thermometer" size={15} />
                <span>温度探头 ({live?.sensors?.temperatures?.length ?? 0})</span>
              </h3>
              <div id="tempList" className="hg-dm-sensor-list">
                {(live?.sensors?.temperatures ?? []).length === 0 ? (
                  <div className="hg-dm-empty-box">未检测到温度传感器通道</div>
                ) : (
                  (live?.sensors?.temperatures ?? []).map((t, idx) => {
                    const hasCelsius =
                      typeof t.celsius === 'number' && Number.isFinite(t.celsius);
                    const warn = hasCelsius && t.celsius >= 70 && t.celsius < 85;
                    const danger = hasCelsius && t.celsius >= 85;
                    const toneClass = danger
                      ? 'hg-tone-danger'
                      : warn
                        ? 'hg-tone-warn'
                        : 'hg-tone-ok';
                    return (
                      <div
                        key={t.id || `${t.source || 'temp'}:${t.label || 'sensor'}:${idx}`}
                        className="hg-dm-sensor-chip"
                      >
                        <span className="hg-dm-sensor-label">{t.label || t.id || `温度探头 ${idx + 1}`}</span>
                        <strong className={`hg-dm-sensor-val tabular-nums ${toneClass}`}>
                          {hasCelsius ? `${t.celsius.toFixed(1)}°C` : '—'}
                        </strong>
                      </div>
                    );
                  })
                )}
              </div>
            </div>

            <div>
              <h3 className="hg-dm-subhead">
                <HyperGlassIcon name="cooling-fan" size={15} />
                <span>风扇转速</span>
              </h3>
              <div id="fanList" className="hg-dm-sensor-list">
                {fanReadings.length === 0 ? (
                  <div className="hg-dm-empty-box">未获取到风扇转速</div>
                ) : (
                  fanReadings.map((f, idx) => (
                    <div
                      key={f.id || `${f.source || 'fan'}:${f.label || 'fan'}:${idx}`}
                      className="hg-dm-sensor-chip"
                    >
                      <span className="hg-dm-sensor-label">{f.label || f.id || `风扇 ${idx + 1}`}</span>
                      <strong className="hg-dm-sensor-val tabular-nums">{f.rpm} RPM</strong>
                    </div>
                  ))
                )}
              </div>
            </div>
          </div>
        </section>

        <HardwareAlertsPanel
          activeAlerts={activeAlerts}
          recentAlertEvents={recentAlertEvents}
          alertRulesOpen={alertRulesOpen}
          onToggleAlertRules={() => setAlertRulesOpen((v) => !v)}
          alertDraft={alertDraft}
          onAlertDraftChange={handleAlertDraftChange}
          alertSaving={alertSaving}
          onSaveAlertRules={() => void handleSaveAlertRules()}
        />

        <DockerContainersPanel
          details={details}
          containerModels={containerModels}
          dockerHeaderLabel={dockerHeaderLabel}
        />
      </main>
    </>
  );

  return (
    <div
      ref={shellRef}
      className="hg-app-shell hg-dm-workbench"
      data-page-hidden={pageHidden ? 'true' : 'false'}
      data-host-channel={hostChannel}
    >
      {hostChannel === 'desktop_micro_app' ? (
        <div className="hg-desktop-scrollport" data-hg-scroll-container="true">
          {shellContent}
        </div>
      ) : (
        shellContent
      )}

      <NotificationToastHost id="toastBanner" />
    </div>
  );
};

export const DeviceManagerApp: React.FC<{
  context?: DeviceManagerMountContext;
}> = ({ context }) => {
  const basePath = useMemo(
    () => resolveDeviceManagerBasePath(context?.basePath, context?.shadowHost),
    [context?.basePath, context?.shadowHost],
  );
  const marketPath = useMemo(
    () => resolveDeviceManagerMarketPath(context?.marketPath, basePath, context?.shadowHost),
    [context?.marketPath, basePath, context?.shadowHost],
  );
  return (
    <ThemeProvider themeTarget={context?.shadowHost}>
      <NotificationCenterProvider
        ownerPluginId="devicemanager"
        ownerLabel="设备管家"
        hubBasePrefix={marketPath}
        assetBase={context?.assetBase}
        toastElementId="toastBanner"
        registerGlobalToast={!context?.shadowHost}
        renderToast={false}
      >
        <DeviceManagerWorkbench context={context} />
      </NotificationCenterProvider>
    </ThemeProvider>
  );
};

/**
 * Mounts the React HyperGlass DeviceManagerApp inside either the standalone document
 * or an embedded ShadowRoot (such as Hub Store `#managedPluginView`), returning a
 * deterministic `stop()` cleanup function.
 */
export function mountHyperGlassDeviceManager(
  root: Document | ShadowRoot | HTMLElement,
  context: DeviceManagerMountContext = {},
): () => void {
  const container =
    root instanceof HTMLElement
      ? root
      : (root.querySelector('.dm-shell') as HTMLElement | null);

  if (!container) {
    return () => {};
  }

  const shadowHost =
    typeof ShadowRoot !== 'undefined' && root instanceof ShadowRoot ? root : null;

  const reactRoot: Root = createRoot(container);
  reactRoot.render(
    <React.StrictMode>
      <DeviceManagerApp context={{ ...context, shadowHost }} />
    </React.StrictMode>,
  );

  return () => {
    reactRoot.unmount();
  };
}

export function registerGlobalDeviceManagerMount(): void {
  type DmRegistryGlobal = {
    __HyperGlassDeviceManagerMount?: typeof mountHyperGlassDeviceManager;
    XiaomiNasPluginUI?: Record<string, { mount: typeof mountHyperGlassDeviceManager }>;
    rawWindow?: DmRegistryGlobal;
    proxyWindow?: DmRegistryGlobal;
  };
  const targets: Array<DmRegistryGlobal | undefined> = [];
  if (typeof globalThis !== 'undefined') {
    targets.push(globalThis as unknown as DmRegistryGlobal);
  }
  if (typeof window !== 'undefined') {
    const winObj = window as unknown as DmRegistryGlobal;
    targets.push(winObj);
    try {
      if (winObj.rawWindow) targets.push(winObj.rawWindow);
      if (winObj.proxyWindow) targets.push(winObj.proxyWindow);
    } catch {
      // Ignore sandbox bridge getter errors
    }
  }
  const seen = new Set<DmRegistryGlobal>();
  for (const g of targets) {
    if (!g || seen.has(g)) continue;
    seen.add(g);
    try {
      g.__HyperGlassDeviceManagerMount = mountHyperGlassDeviceManager;
      g.XiaomiNasPluginUI = g.XiaomiNasPluginUI ?? {};
      g.XiaomiNasPluginUI.devicemanager = { mount: mountHyperGlassDeviceManager };
    } catch {
      // Ignore read-only global realm errors
    }
  }
}

export default DeviceManagerApp;
