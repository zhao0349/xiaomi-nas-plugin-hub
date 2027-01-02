import React, { useEffect, useRef, useState } from 'react';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';
import { HyperGlassNumberInput } from '../../components/HyperGlassNumberInput';
import { HyperGlassSwitch } from '../../components/HyperGlassSwitch';
import { PreferenceGroup, PreferenceRow } from '../../components/PreferenceGroup';
import { useToast } from '../../components/NotificationCenterProvider';
import { ProgressBar } from '../../components/ProgressBar';
import {
  scheduleFocusFirstInvalidField,
  useFormValidation,
} from '../../lib/useFormValidation';
import { mibeeNvrBinary } from '../../../../adapters/nvr/spec.json';
import {
  DEFAULT_NVR_ALERTS_CONFIG,
  formatDurationHms,
  formatStorageCapacity,
  type NvrAlertsConfig,
  type NvrEngineState,
  type NvrStatePayload,
  type NvrStorageState,
} from '../../lib/nvrState';
import { buildEndpointUrl, workbenchApiPost, type WorkbenchRuntimeContext } from '../../lib/workbenchClient';
import { NvrTimeZonePicker } from './NvrTimeZonePicker';

const engineSource = mibeeNvrBinary.sourceBuild;
const upstreamSourceUrl = `${engineSource.repository.replace(/\.git$/, '')}/archive/${engineSource.commit}.tar.gz`;

export interface NvrStorageEngineViewProps {
  state: NvrStatePayload;
  runtimeCtx: WorkbenchRuntimeContext | null;
  selectedRecordingDir: string;
  onSelectFolderClick: () => void;
  onStorageSaved: (storage: NvrStorageState) => void;
  onEngineUpdated: (engine: NvrEngineState) => void;
  onAlertsSaved?: (alerts: NvrAlertsConfig) => void;
}

function invalidStorageInteger(text: string, min: number, max: number): boolean {
  const value = Number(text);
  return !Number.isInteger(value) || value < min || value > max;
}

export const NvrStorageEngineView: React.FC<NvrStorageEngineViewProps> = ({
  state,
  runtimeCtx,
  selectedRecordingDir,
  onSelectFolderClick,
  onStorageSaved,
  onEngineUpdated,
  onAlertsSaved,
}) => {
  const [retentionDays, setRetentionDays] = useState<string>(() =>
    String(state.storage.retentionDays || 30),
  );
  const [diskThreshold, setDiskThreshold] = useState<string>(() =>
    String(state.storage.diskThresholdPercent || 85),
  );
  const [maxArchiveGb, setMaxArchiveGb] = useState<string>(() =>
    state.storage.maxArchiveGb ? String(state.storage.maxArchiveGb) : '0',
  );
  const savedSeconds = state.storage.segmentSeconds ?? 30;
  const savedZone = state.storage.deviceTimeZone || state.deviceTimeZone || '';
  const [segmentSeconds, setSegmentSeconds] = useState(String(savedSeconds));
  const [deviceTimeZone, setDeviceTimeZone] = useState(savedZone);
  const [savingStorage, setSavingStorage] = useState(false);
  const [engineBusy, setEngineBusy] = useState<string | null>(null);
  const formRef = useRef<HTMLFormElement | null>(null);
  const validation = useFormValidation<'recordingDir' | 'retentionDays' | 'diskThreshold' | 'maxArchiveGb' | 'segmentSeconds'>();
  const { clearFieldError } = validation;

  const savedAlerts = state.alerts ?? DEFAULT_NVR_ALERTS_CONFIG;
  const [alertEnabled, setAlertEnabled] = useState<boolean>(savedAlerts.enabled);
  const [alertEngineExit, setAlertEngineExit] = useState<boolean>(savedAlerts.engineExit);
  const [alertCameraOffline, setAlertCameraOffline] = useState<boolean>(savedAlerts.cameraOffline);
  const [alertMotionDetected, setAlertMotionDetected] = useState<boolean>(savedAlerts.motionDetected);
  const [alertStorageQuota, setAlertStorageQuota] = useState<boolean>(savedAlerts.storageQuota);
  const [alertCooldown, setAlertCooldown] = useState<string>(String(savedAlerts.cooldownMinutes || 5));
  const [alertWebhookUrl, setAlertWebhookUrl] = useState<string>(savedAlerts.webhookUrl || '');
  const [savingAlerts, setSavingAlerts] = useState<boolean>(false);
  const [alertError, setAlertError] = useState<string | null>(null);
  const toast = useToast();

  useEffect(() => {
    setRetentionDays(String(state.storage.retentionDays || 30));
    setDiskThreshold(String(state.storage.diskThresholdPercent || 85));
    setMaxArchiveGb(state.storage.maxArchiveGb ? String(state.storage.maxArchiveGb) : '0');
  }, [state.storage.retentionDays, state.storage.diskThresholdPercent, state.storage.maxArchiveGb]);
  useEffect(() => { setSegmentSeconds(String(savedSeconds)); }, [savedSeconds]);
  useEffect(() => { setDeviceTimeZone(savedZone); }, [savedZone]);
  useEffect(() => {
    if (selectedRecordingDir.trim()) {
      clearFieldError('recordingDir');
    }
  }, [selectedRecordingDir, clearFieldError]);
  useEffect(() => {
    const next = state.alerts ?? DEFAULT_NVR_ALERTS_CONFIG;
    setAlertEnabled(next.enabled);
    setAlertEngineExit(next.engineExit);
    setAlertCameraOffline(next.cameraOffline);
    setAlertMotionDetected(next.motionDetected);
    setAlertStorageQuota(next.storageQuota);
    setAlertCooldown(String(next.cooldownMinutes || 5));
    setAlertWebhookUrl(next.webhookUrl || '');
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Keyed on individual alert scalar fields so unchanged polls do not clobber local form state.
  }, [
    state.alerts?.enabled,
    state.alerts?.engineExit,
    state.alerts?.cameraOffline,
    state.alerts?.motionDetected,
    state.alerts?.storageQuota,
    state.alerts?.cooldownMinutes,
    state.alerts?.webhookUrl,
  ]);

  const poolTotal = state.storage.poolTotalBytes ?? 0;
  const poolFree = state.storage.poolFreeBytes ?? 0;
  const poolUsed = Math.max(0, poolTotal - poolFree);
  const usedPercent =
    poolTotal > 0 ? Math.max(0, Math.min(100, Math.round((poolUsed / poolTotal) * 100))) : 0;

  const retentionInvalid = invalidStorageInteger(retentionDays, 1, 3650);
  const thresholdInvalid = invalidStorageInteger(diskThreshold, 50, 99);
  const maxGbInvalid = invalidStorageInteger(maxArchiveGb, 0, 100000);
  const segmentInvalid = invalidStorageInteger(segmentSeconds, 30, 600);
  const cooldownInvalid = invalidStorageInteger(alertCooldown, 1, 1440);
  const retentionError = '保留天数需为 1 至 3650 之间的整数';
  const thresholdError = '磁盘清理阈值需为 50 至 99 之间的整数';
  const maxGbError = '录像库空间上限需为 0 至 100000 之间的整数 GiB（0 表示不限制）';
  const segmentError = '原片目标时长须为 30 到 600 之间的整数秒';
  const formErrorId = React.useId();
  const activeBannerError =
    validation.activeError ??
    (validation.submitted
      ? retentionInvalid
        ? retentionError
        : thresholdInvalid
          ? thresholdError
          : maxGbInvalid
            ? maxGbError
            : segmentInvalid
              ? segmentError
              : null
      : null);

  const handleSaveStorage = async (e: React.FormEvent) => {
    e.preventDefault();
    validation.setFieldErrors({}, null, false);
    const dir = selectedRecordingDir;
    const ret = Number(retentionDays);
    const thr = Number(diskThreshold);
    const maxGb = Number(maxArchiveGb);
    const seconds = Number(segmentSeconds);
    if (!dir.trim()) {
      const msg = '请先选择专用录像目录';
      validation.setFieldErrors({ recordingDir: msg }, null, true);
      scheduleFocusFirstInvalidField(() => formRef.current);
      return;
    }
    if (retentionInvalid) {
      validation.setFieldErrors({ retentionDays: retentionError }, null, true);
      scheduleFocusFirstInvalidField(() => formRef.current);
      return;
    }
    if (thresholdInvalid) {
      validation.setFieldErrors({ diskThreshold: thresholdError }, null, true);
      scheduleFocusFirstInvalidField(() => formRef.current);
      return;
    }
    if (maxGbInvalid) {
      validation.setFieldErrors({ maxArchiveGb: maxGbError }, null, true);
      scheduleFocusFirstInvalidField(() => formRef.current);
      return;
    }
    if (segmentInvalid) {
      validation.setFieldErrors({ segmentSeconds: segmentError }, null, true);
      scheduleFocusFirstInvalidField(() => formRef.current);
      return;
    }
    if (!deviceTimeZone) {
      validation.setFormError('请选择录像时区');
      return;
    }
    const config = {
      recordingDir: dir,
      retentionDays: ret,
      diskThresholdPercent: thr,
      maxArchiveGb: maxGb > 0 ? maxGb : 0,
      segmentSeconds: seconds,
      deviceTimeZone,
    };
    if (!runtimeCtx) {
      validation.setFormError('未获取到服务端上下文');
      return;
    }
    setSavingStorage(true);
    try {
      const res = await workbenchApiPost<{ storage?: NvrStorageState }>(
        runtimeCtx,
        '/api/storage/config',
        config,
        { timeoutMs: 60_000 },
      );
      if (!res.ok || !res.data?.storage) {
        validation.setFormError(res.error || '保存存储设置失败');
        return;
      }
      onStorageSaved(res.data.storage);
      toast('录像存储策略已保存，引擎将在需要时自动重载生效');
    } finally {
      setSavingStorage(false);
    }
  };

  const handleSaveAlerts = async (e: React.FormEvent) => {
    e.preventDefault();
    setAlertError(null);
    if (cooldownInvalid) {
      setAlertError('冷却时间需为 1 至 1440 分钟之间的整数');
      return;
    }
    if (!runtimeCtx) {
      setAlertError('未获取到服务端上下文');
      return;
    }
    setSavingAlerts(true);
    try {
      const res = await workbenchApiPost<{ alerts?: NvrAlertsConfig }>(
        runtimeCtx,
        '/api/alerts/config',
        {
          enabled: alertEnabled,
          engineExit: alertEngineExit,
          cameraOffline: alertCameraOffline,
          motionDetected: alertMotionDetected,
          storageQuota: alertStorageQuota,
          cooldownMinutes: Number(alertCooldown),
          webhookUrl: alertWebhookUrl.trim(),
        },
        { timeoutMs: 15_000 },
      );
      if (!res.ok || !res.data?.alerts) {
        setAlertError(res.error || '保存告警设置失败');
        return;
      }
      onAlertsSaved?.(res.data.alerts);
      toast('NVR 告警与 Webhook 设置已保存');
    } finally {
      setSavingAlerts(false);
    }
  };

  const handleEngineAction = async (action: 'start' | 'restart' | 'stop') => {
    validation.setFormError(null);
    if (!runtimeCtx) {
      validation.setFormError('未获取到服务端上下文');
      return;
    }
    setEngineBusy(action);
    try {
      const res = await workbenchApiPost<{ engine?: NvrEngineState }>(
        runtimeCtx,
        '/api/engine/action',
        { action },
        { timeoutMs: 60_000 },
      );
      if (!res.ok || !res.data?.engine) {
        validation.setFormError(res.error || '引擎操作失败');
        return;
      }
      onEngineUpdated(res.data.engine);
      toast(`录像引擎已${action === 'stop' ? '停止' : action === 'restart' ? '重启' : '启动'}`);
    } finally {
      setEngineBusy(null);
    }
  };

  const engineBadge = (() => {
    switch (state.engine.status) {
      case 'running':
        return { cls: 'hg-pill-ok', label: '运行中' };
      case 'starting':
        return { cls: 'hg-pill-warn', label: '启动/恢复中' };
      case 'failed':
        return { cls: 'hg-pill-danger', label: '异常' };
      default:
        return { cls: 'hg-pill-neutral', label: '已停止' };
    }
  })();

  return (
    <div className="hg-nvr-storage-layout" data-testid="nvr-storage-engine-view">
      {activeBannerError ? (
        <div id={formErrorId} className="hg-nvr-banner is-error" role="alert">
          {activeBannerError}
        </div>
      ) : null}
      <div className="hg-wb-grid-2">
        <form ref={formRef} className="hg-dm-panel" noValidate onSubmit={(e) => void handleSaveStorage(e)}>
          <div className="hg-dm-panel-head">
            <div className="hg-dm-panel-title-wrap">
              <span className="hg-dm-section-icon">
                <HyperGlassIcon name="folder" size={18} />
              </span>
              <h2 className="hg-dm-panel-title">专用录像存储策略</h2>
            </div>
          </div>

          <div className="hg-nvr-form">
            <div>
              <label className="hg-field-label" htmlFor="nvr-recording-dir">
                专用录像库目录
              </label>
              <div className="hg-nvr-dir-row">
                <input
                  id="nvr-recording-dir"
                  type="text"
                  readOnly
                  className="hg-text-input hg-tabular-nums"
                  placeholder="尚未选择（须使用专用空目录或已有 NVR 库）"
                  value={selectedRecordingDir}
                  {...validation.getFieldAriaProps('recordingDir', {
                    errorId: formErrorId,
                    displayedError: activeBannerError,
                  })}
                  data-testid="nvr-storage-dir-input"
                />
                <button
                  id="nvr-browse-storage-dir-btn"
                  type="button"
                  className="hg-btn"
                  onClick={onSelectFolderClick}
                  data-testid="nvr-browse-storage-dir-btn"
                >
                  浏览目录
                </button>
              </div>
              <p className="hg-field-hint">
                请勿选择已有个人照片/资料的目录；新库需为空目录（可在浏览器弹窗中新建子目录）。
              </p>
            </div>

            <div className="hg-wb-grid-2">
              <div>
                <label className="hg-field-label" htmlFor="nvr-retention-days">
                  最长保留天数（1–3650）
                </label>
                <HyperGlassNumberInput
                  id="nvr-retention-days"
                  {...validation.getFieldAriaProps('retentionDays', {
                    errorId: formErrorId,
                    externalError: retentionInvalid ? retentionError : null,
                    displayedError: activeBannerError,
                  })}
                  required
                  stepperLabel="保留天数"
                  min={1}
                  max={3650}
                  unit="天"
                  value={retentionDays}
                  onChange={(nextVal) => {
                    setRetentionDays(nextVal);
                    validation.clearFieldError('retentionDays');
                  }}
                />
              </div>
              <div>
                <label className="hg-field-label" htmlFor="nvr-disk-threshold">
                  存储池容量上限（50–99%）
                </label>
                <HyperGlassNumberInput
                  id="nvr-disk-threshold"
                  {...validation.getFieldAriaProps('diskThreshold', {
                    errorId: formErrorId,
                    externalError: thresholdInvalid ? thresholdError : null,
                    displayedError: activeBannerError,
                  })}
                  required
                  stepperLabel="容量上限"
                  min={50}
                  max={99}
                  unit="%"
                  value={diskThreshold}
                  onChange={(nextVal) => {
                    setDiskThreshold(nextVal);
                    validation.clearFieldError('diskThreshold');
                  }}
                />
              </div>
            </div>

            <div className="hg-wb-grid-2">
              <div>
                <label className="hg-field-label" htmlFor="nvr-max-archive-gb">
                  录像库空间上限（0–100000 GiB，0 为不限制）
                </label>
                <HyperGlassNumberInput
                  id="nvr-max-archive-gb"
                  {...validation.getFieldAriaProps('maxArchiveGb', {
                    errorId: formErrorId,
                    externalError: maxGbInvalid ? maxGbError : null,
                    displayedError: activeBannerError,
                  })}
                  stepperLabel="录像库上限"
                  min={0}
                  max={100000}
                  step={10}
                  unit="GiB"
                  value={maxArchiveGb}
                  onChange={(nextVal) => {
                    setMaxArchiveGb(nextVal);
                    validation.clearFieldError('maxArchiveGb');
                  }}
                />
              </div>
              <div>
                <label className="hg-field-label" htmlFor="nvr-segment-seconds">原片目标时长（30–600 秒）</label>
                <HyperGlassNumberInput id="nvr-segment-seconds" stepperLabel="原片时长" min={30} max={600} step={1} unit="秒"
                  {...validation.getFieldAriaProps('segmentSeconds', {
                    errorId: formErrorId,
                    externalError: segmentInvalid ? segmentError : null,
                    displayedError: activeBannerError,
                  })}
                  required value={segmentSeconds} onChange={(nextVal) => {
                    setSegmentSeconds(nextVal);
                    validation.clearFieldError('segmentSeconds');
                  }} />
              </div>
            </div>
            <div>
              <NvrTimeZonePicker
                value={deviceTimeZone}
                onChange={(nextZone) => {
                  setDeviceTimeZone(nextZone);
                  validation.clearFieldError();
                }}
                ctx={runtimeCtx}
              />
            </div>
            {state.storage.maxArchiveGb ? (
              <p className="hg-field-hint hg-tabular-nums" data-testid="nvr-quota-usage-hint">
                当前录像库上限：{state.storage.maxArchiveGb} GiB（已用 {formatStorageCapacity(state.storage.recordingsBytes)}，超限时优先清理最早的已封口录像，同时保留磁盘安全阈值 {state.storage.diskThresholdPercent}% 作为兜底）。
              </p>
            ) : null}
            {poolTotal > 0 ? (
              <div>
                <p className="hg-field-hint hg-tabular-nums">
                  存储池可用 {formatStorageCapacity(poolFree)} / {formatStorageCapacity(poolTotal)}（NVR 库{' '}
                  {formatStorageCapacity(state.storage.recordingsBytes)}）
                </p>
                <ProgressBar
                  ariaLabel="NAS 存储池已用空间"
                  showHeader
                  spec={{
                    kind: 'capacity',
                    percent: usedPercent,
                    resourceKind: 'storage',
                    warnThreshold: Math.min(85, Number(diskThreshold) || 85),
                    dangerThreshold: Math.max(90, Number(diskThreshold) || 90),
                  }}
                />
              </div>
            ) : null}

            <dl className="hg-nvr-kv-grid hg-tabular-nums" data-testid="nvr-archive-status">
              <div><dt>原片目录布局</dt><dd>{state.storage.archiveLayoutAvailable ? '相机 / 日期 / 小时，文件名含起止时间' : '当前引擎使用原有目录布局'}</dd></div>
            </dl>
            {state.storage.archiveLayoutAvailable ? (
              <div className="hg-nvr-notice-box">
                <strong>原片可直接查找和复制：</strong>
                <span>新录像使用可读名称。摄像头改名只影响后续原片，历史文件保留原名。</span>
                {state.cameras.filter((camera) => camera.archiveDirectory).map((camera) => (
                  <span key={camera.id}>{camera.name}：{camera.archiveDirectory}</span>
                ))}
              </div>
            ) : <p className="hg-field-hint">尚未启用人类可读原片布局；现有录像仍可按日期浏览和保存。</p>}
            <p className="hg-field-hint">原片在封口后进入历史列表，实际切分会受关键帧、停止和重连影响。</p>
            <p className="hg-field-hint">{state.storage.diskThresholdNotice}</p>

            <div className="hg-nvr-actions-row">
              <button
                type="submit"
                className="hg-btn hg-btn-primary"
                disabled={savingStorage}
                data-testid="nvr-save-storage-btn"
              >
                {savingStorage ? '保存中…' : '保存存储策略'}
              </button>
            </div>
          </div>
        </form>

        <section className="hg-dm-panel">
          <div className="hg-dm-panel-head">
            <div className="hg-dm-panel-title-wrap">
              <span className="hg-dm-section-icon">
                <HyperGlassIcon name="camera-video" size={18} />
              </span>
              <h2 className="hg-dm-panel-title">MiBeeNvr 引擎与宿主机能力</h2>
            </div>
            <span className={`hg-dm-status-pill ${engineBadge.cls}`} data-testid="nvr-engine-status-pill">
              {engineBadge.label}
            </span>
          </div>

          <dl className="hg-nvr-kv-grid hg-tabular-nums">
            <div>
              <dt>引擎版本</dt>
              <dd>{state.engine.version || '未知'}</dd>
            </div>
            <div>
              <dt>进程 PID</dt>
              <dd>{state.engine.pid ?? '—'}</dd>
            </div>
            <div>
              <dt>已运行时长</dt>
              <dd>{state.engine.status === 'running' ? formatDurationHms(state.engine.uptimeSec) : '—'}</dd>
            </div>
            <div>
              <dt>内存 / CPU</dt>
              <dd>
                {formatStorageCapacity(state.engine.rssBytes)}
                {state.engine.cpuPercent !== null ? ` · ${state.engine.cpuPercent.toFixed(1)}%` : ''}
              </dd>
            </div>
            <div>
              <dt>录像总段数</dt>
              <dd>{state.engine.recordingCount ?? '—'}</dd>
            </div>
            <div>
              <dt>音频转码（FFmpeg）</dt>
              <dd>{state.capabilities.hasFfmpeg ? '可用' : '未就绪'}</dd>
            </div>
          </dl>

          <div className="hg-nvr-actions-row">
            <a className="hg-btn hg-btn-sm" href={upstreamSourceUrl} target="_blank" rel="noopener noreferrer">
              下载引擎原版源码
            </a>
            {runtimeCtx && (
              <a className="hg-btn hg-btn-sm"
                href={buildEndpointUrl(runtimeCtx.basePath, '/assets/mibee-source-and-licenses.zip', runtimeCtx.assetBase)}
                download="mibee-source-and-licenses.zip">
                下载本版补丁、构建脚本和许可证
              </a>
            )}
          </div>

          {state.engine.lastError ? (
            <div className="hg-nvr-banner is-error">引擎错误：{state.engine.lastError}</div>
          ) : null}

          <div className="hg-nvr-actions-row">
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              disabled={engineBusy !== null || state.engine.status === 'running'}
              onClick={() => void handleEngineAction('start')}
              data-testid="nvr-engine-start-btn"
            >
              {engineBusy === 'start' ? '启动中…' : '启动引擎'}
            </button>
            <button
              type="button"
              className="hg-btn"
              disabled={engineBusy !== null || state.engine.status === 'stopped'}
              onClick={() => void handleEngineAction('restart')}
              data-testid="nvr-engine-restart-btn"
            >
              {engineBusy === 'restart' ? '重启中…' : '重启引擎'}
            </button>
            <button
              type="button"
              className="hg-btn"
              disabled={engineBusy !== null || state.engine.status === 'stopped'}
              onClick={() => void handleEngineAction('stop')}
              data-testid="nvr-engine-stop-btn"
            >
              {engineBusy === 'stop' ? '停止中…' : '停止引擎'}
            </button>
          </div>

          <div className="hg-nvr-notice-box">
            <strong>设备管理边界：</strong>
            <span>{state.capabilities.officialIpcNotice}</span>
          </div>
        </section>
      </div>

      <form className="hg-dm-panel" noValidate onSubmit={(e) => void handleSaveAlerts(e)} data-testid="nvr-alerts-panel">
        <div className="hg-dm-panel-head">
          <div className="hg-dm-panel-title-wrap">
            <span className="hg-dm-section-icon">
              <HyperGlassIcon name="bell" size={18} />
            </span>
            <h2 className="hg-dm-panel-title">异常告警与 Webhook 推送</h2>
          </div>
          <span className={`hg-dm-status-pill ${alertEnabled ? 'hg-pill-ok' : 'hg-pill-neutral'}`}>
            {alertEnabled ? '已启用' : '已关闭'}
          </span>
        </div>

        {alertError ? (
          <div className="hg-nvr-banner is-error" role="alert" data-testid="nvr-alerts-error">
            {alertError}
          </div>
        ) : null}

        <div className="hg-nvr-form">
          <PreferenceGroup recessed>
            <PreferenceRow
              htmlFor="nvr-alert-enabled"
              title="启用 NVR Hub 通知中心告警"
              description="开启后，以下勾选的录像与摄像机异常事件会实时推送至全局通知中心"
              control={(
                <HyperGlassSwitch
                  id="nvr-alert-enabled"
                  ariaLabel="启用 NVR Hub 通知中心告警"
                  checked={alertEnabled}
                  onChange={setAlertEnabled}
                />
              )}
            />
            <PreferenceRow
              htmlFor="nvr-alert-engine-exit"
              disabled={!alertEnabled}
              title="录像引擎意外退出 / 自动恢复"
              control={(
                <HyperGlassSwitch
                  id="nvr-alert-engine-exit"
                  ariaLabel="录像引擎意外退出 / 自动恢复"
                  checked={alertEngineExit}
                  disabled={!alertEnabled}
                  onChange={setAlertEngineExit}
                />
              )}
            />
            <PreferenceRow
              htmlFor="nvr-alert-camera-offline"
              disabled={!alertEnabled}
              title="摄像机长时间离线 / 重新上线"
              control={(
                <HyperGlassSwitch
                  id="nvr-alert-camera-offline"
                  ariaLabel="摄像机长时间离线 / 重新上线"
                  checked={alertCameraOffline}
                  disabled={!alertEnabled}
                  onChange={setAlertCameraOffline}
                />
              )}
            />
            <PreferenceRow
              htmlFor="nvr-alert-motion"
              disabled={!alertEnabled}
              title="移动侦测触发事件"
              control={(
                <HyperGlassSwitch
                  id="nvr-alert-motion"
                  ariaLabel="移动侦测触发事件"
                  checked={alertMotionDetected}
                  disabled={!alertEnabled}
                  onChange={setAlertMotionDetected}
                />
              )}
            />
            <PreferenceRow
              htmlFor="nvr-alert-storage-quota"
              disabled={!alertEnabled}
              title="录像配额 / 过期清理通知"
              control={(
                <HyperGlassSwitch
                  id="nvr-alert-storage-quota"
                  ariaLabel="录像配额 / 过期清理通知"
                  checked={alertStorageQuota}
                  disabled={!alertEnabled}
                  onChange={setAlertStorageQuota}
                />
              )}
            />
          </PreferenceGroup>

          <div className="hg-wb-grid-2">
            <div>
              <label className="hg-field-label" htmlFor="nvr-alert-cooldown">
                告警冷却时间（1–1440 分钟）
              </label>
              <HyperGlassNumberInput
                id="nvr-alert-cooldown"
                stepperLabel="冷却时间"
                min={1}
                max={1440}
                unit="分钟"
                aria-invalid={cooldownInvalid || undefined}
                value={alertCooldown}
                onChange={setAlertCooldown}
              />
            </div>
            <div>
              <label className="hg-field-label" htmlFor="nvr-alert-webhook">
                Webhook 回调地址（可选，http / https）
              </label>
              <input
                id="nvr-alert-webhook"
                type="url"
                className="hg-text-input"
                placeholder="https://hooks.example.com/nvr-alerts"
                value={alertWebhookUrl}
                onChange={(e) => setAlertWebhookUrl(e.target.value)}
                data-testid="nvr-alert-webhook-input"
              />
            </div>
          </div>
          <p className="hg-field-hint">
            告警将优先写入 Hub 通知中心；若填写 Webhook，将以 JSON POST 方式同步推送。出于安全限制，系统禁止回环、链路本地及云元数据地址，且推送内容永不包含 RTSP 凭据或原始流地址。
          </p>

          <div className="hg-nvr-actions-row">
            <button
              type="submit"
              className="hg-btn hg-btn-primary"
              disabled={savingAlerts}
              data-testid="nvr-save-alerts-btn"
            >
              {savingAlerts ? '保存中…' : '保存告警设置'}
            </button>
          </div>
        </div>
      </form>
    </div>
  );
};
