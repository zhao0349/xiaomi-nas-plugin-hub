export type PollingChannel = 'live' | 'details';

export interface PollingChannelState {
  latestIssuedSeq: number;
  latestAcceptedSeq: number;
  inFlightSeq: number | null;
  invalidatedSeq: number;
}

export interface PollingSequenceState {
  live: PollingChannelState;
  details: PollingChannelState;
}

export function createPollingSequenceTracker(): PollingSequenceState {
  return {
    live: {
      latestIssuedSeq: 0,
      latestAcceptedSeq: 0,
      inFlightSeq: null,
      invalidatedSeq: 0,
    },
    details: {
      latestIssuedSeq: 0,
      latestAcceptedSeq: 0,
      inFlightSeq: null,
      invalidatedSeq: 0,
    },
  };
}

/**
 * Checks whether a periodic poll can be started on `channel` without overlapping
 * an already in-flight request (per-channel backpressure).
 */
export function canStartChannelPoll(
  state: PollingSequenceState,
  channel: PollingChannel,
): boolean {
  return state[channel].inFlightSeq === null;
}

export function issueChannelRequest(
  state: PollingSequenceState,
  channel: PollingChannel,
): { nextState: PollingSequenceState; requestSeq: number } {
  const current = state[channel];
  const requestSeq = current.latestIssuedSeq + 1;
  return {
    requestSeq,
    nextState: {
      ...state,
      [channel]: {
        ...current,
        latestIssuedSeq: requestSeq,
        inFlightSeq: requestSeq,
      },
    },
  };
}

/**
 * Validates whether an incoming polling response should be applied.
 * Per SECURITY_ARCHITECTURE.md §3.4 & UI_UX_DESIGN.md §7.2:
 * - Uses strictly monotonic per-channel request sequence IDs (`responseSeq > latestAcceptedSeq`)
 *   so out-of-order responses never overwrite newer accepted state, regardless of NTP/clock rollback.
 * - Rejects responses invalidated by a concurrent mutation (`responseSeq <= invalidatedSeq`).
 * - Does not discard an older in-flight response merely because a newer request was issued before
 *   any newer response has been accepted, preventing polling starvation when latency > interval.
 */
export function acceptChannelResponse(
  state: PollingSequenceState,
  channel: PollingChannel,
  responseSeq: number,
): { accepted: boolean; nextState: PollingSequenceState } {
  const current = state[channel];
  if (
    responseSeq <= 0 ||
    responseSeq > current.latestIssuedSeq ||
    responseSeq <= current.latestAcceptedSeq ||
    responseSeq <= current.invalidatedSeq
  ) {
    return {
      accepted: false,
      nextState:
        current.inFlightSeq === responseSeq
          ? {
              ...state,
              [channel]: {
                ...current,
                inFlightSeq: null,
              },
            }
          : state,
    };
  }
  return {
    accepted: true,
    nextState: {
      ...state,
      [channel]: {
        ...current,
        latestAcceptedSeq: responseSeq,
        inFlightSeq: current.inFlightSeq === responseSeq ? null : current.inFlightSeq,
      },
    },
  };
}

/**
 * Marks a channel request as settled (cleaning up inFlightSeq on completion or failure).
 */
export function completeChannelRequest(
  state: PollingSequenceState,
  channel: PollingChannel,
  requestSeq: number,
): PollingSequenceState {
  const current = state[channel];
  if (current.inFlightSeq !== requestSeq) {
    return state;
  }
  return {
    ...state,
    [channel]: {
      ...current,
      inFlightSeq: null,
    },
  };
}

/**
 * Invalidates all currently issued/in-flight GET requests on `channel` (e.g., when
 * a POST mutation such as `/api/ups/policy` is submitted or succeeds) so that an earlier
 * in-flight GET snapshot can never overwrite the newer mutation state.
 */
export function invalidateChannelInFlight(
  state: PollingSequenceState,
  channel: PollingChannel,
): PollingSequenceState {
  const current = state[channel];
  const floor = Math.max(current.latestAcceptedSeq, current.latestIssuedSeq);
  return {
    ...state,
    [channel]: {
      ...current,
      latestAcceptedSeq: floor,
      invalidatedSeq: floor,
      inFlightSeq: null,
    },
  };
}

/**
 * Returns true only if `requestSeq` is still the latest active request on `channel`
 * and has not been superseded by a newer accepted response or invalidated by a mutation.
 */
export function shouldReportChannelError(
  state: PollingSequenceState,
  channel: PollingChannel,
  requestSeq: number,
): boolean {
  const current = state[channel];
  return (
    requestSeq === current.latestIssuedSeq &&
    requestSeq > current.latestAcceptedSeq &&
    requestSeq > current.invalidatedSeq
  );
}

export function clampPercent(value: number | null | undefined): number {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return 0;
  }
  return Math.max(0, Math.min(100, Number(value)));
}

export function formatBytes(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined || Number.isNaN(Number(bytes))) {
    return '不可用';
  }
  const units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB'];
  let val = Math.max(0, Number(bytes));
  let idx = 0;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx += 1;
  }
  return idx === 0 ? `${Math.round(val)} B` : `${val.toFixed(idx >= 3 ? 2 : 1)} ${units[idx]}`;
}

export function formatRateBps(bps: number | null | undefined): string {
  if (bps === null || bps === undefined || Number.isNaN(Number(bps))) {
    return '不可用';
  }
  return `${formatBytes(bps)}/s`;
}

export function formatUptimeZh(uptimeSec: number | null | undefined): string {
  if (uptimeSec === null || uptimeSec === undefined || Number.isNaN(Number(uptimeSec))) {
    return '不可用';
  }
  const total = Math.max(0, Math.floor(Number(uptimeSec)));
  const days = Math.floor(total / 86400);
  const hours = Math.floor((total % 86400) / 3600);
  const mins = Math.floor((total % 3600) / 60);
  if (days > 0) {
    return `${days} 天 ${hours} 小时 ${mins} 分`;
  }
  if (hours > 0) {
    return `${hours} 小时 ${mins} 分`;
  }
  return `${mins} 分钟`;
}

export function formatDurationMmSs(sec: number | null | undefined): string {
  if (sec === null || sec === undefined || Number.isNaN(Number(sec))) {
    return '00 分 00 秒';
  }
  const clean = Math.max(0, Math.floor(Number(sec)));
  const mm = String(Math.floor(clean / 60)).padStart(2, '0');
  const ss = String(clean % 60).padStart(2, '0');
  return `${mm} 分 ${ss} 秒`;
}

export function formatWallClockTime(
  ms: number | null | undefined,
  includeSeconds = true,
): string {
  if (ms === null || ms === undefined || Number.isNaN(Number(ms)) || Number(ms) <= 0) {
    return includeSeconds ? '--:--:--' : '--:--';
  }
  const dt = new Date(Number(ms));
  const hh = String(dt.getHours()).padStart(2, '0');
  const mm = String(dt.getMinutes()).padStart(2, '0');
  if (!includeSeconds) {
    return `${hh}:${mm}`;
  }
  const ss = String(dt.getSeconds()).padStart(2, '0');
  return `${hh}:${mm}:${ss}`;
}

export type CapacityResourceKind = 'cpu' | 'memory' | 'storage';

export type ProgressBarSpec =
  | {
      kind: 'capacity';
      percent: number | null | undefined;
      resourceKind?: CapacityResourceKind;
      warnThreshold?: number;
      dangerThreshold?: number;
    }
  | {
      kind: 'task';
      percent: number | null | undefined;
      phase: 'running' | 'confirming' | 'completed' | 'paused' | 'error';
    }
  | {
      kind: 'ups-countdown';
      elapsedSec: number;
      shutdownAfterSec: number;
      remainingSec?: number | null;
    };

export type ProgressBarTone =
  | 'normal'
  | 'primary'
  | 'ok'
  | 'warn'
  | 'danger'
  | 'danger-countdown';

export interface ProgressBarModel {
  kind: ProgressBarSpec['kind'];
  fillPercent: number;
  tone: ProgressBarTone;
  valueLabel: string;
  statusLabel: string | null;
  captionLabel: string | null;
}

/**
 * Tri-Semantic ProgressBar Derivation (UI_UX_DESIGN.md §2.4):
 * - Type A ('capacity'): <75% normal, 75-89% warn, >=90% danger + text label
 * - Type B ('task'): 0-99% primary blue, 100% unconfirmed ('confirming') stays primary blue
 *   with '已传输 100% · 正在确认', server-confirmed ('completed') turns ok green '已完成'
 * - Type C ('ups-countdown'): fills left-to-right by elapsedSec/shutdownAfterSec,
 *   always high-visibility 'danger-countdown' alert tone regardless of 75% threshold
 */
export function deriveProgressBarModel(spec: ProgressBarSpec): ProgressBarModel {
  if (spec.kind === 'capacity') {
    const raw = spec.percent;
    if (raw === null || raw === undefined || Number.isNaN(Number(raw))) {
      return {
        kind: 'capacity',
        fillPercent: 0,
        tone: 'normal',
        valueLabel: '不可用',
        statusLabel: null,
        captionLabel: null,
      };
    }
    const pct = clampPercent(raw);
    const warnAt = spec.warnThreshold ?? 75;
    const dangerAt = spec.dangerThreshold ?? 90;
    const capacityStatusLabels: Record<CapacityResourceKind, { warn: string; danger: string }> = {
      cpu: { warn: '负载偏高', danger: '高负载告警' },
      memory: { warn: '内存占用偏高', danger: '内存即将耗尽' },
      storage: { warn: '存储空间将满', danger: '存储空间告急' },
    };
    const labels = capacityStatusLabels[spec.resourceKind ?? 'cpu'];

    if (pct >= dangerAt) {
      return {
        kind: 'capacity',
        fillPercent: pct,
        tone: 'danger',
        valueLabel: `${pct.toFixed(1)}%`,
        statusLabel: labels.danger,
        captionLabel: null,
      };
    }
    if (pct >= warnAt) {
      return {
        kind: 'capacity',
        fillPercent: pct,
        tone: 'warn',
        valueLabel: `${pct.toFixed(1)}%`,
        statusLabel: labels.warn,
        captionLabel: null,
      };
    }
    return {
      kind: 'capacity',
      fillPercent: pct,
      tone: 'normal',
      valueLabel: `${pct.toFixed(1)}%`,
      statusLabel: null,
      captionLabel: null,
    };
  }

  if (spec.kind === 'task') {
    const pct = clampPercent(spec.percent);
    if (spec.phase === 'completed') {
      return {
        kind: 'task',
        fillPercent: 100,
        tone: 'ok',
        valueLabel: '100%',
        statusLabel: '已完成',
        captionLabel: null,
      };
    }
    if (spec.phase === 'confirming' || (spec.phase === 'running' && pct >= 100)) {
      return {
        kind: 'task',
        fillPercent: 100,
        tone: 'primary',
        valueLabel: '100%',
        statusLabel: '已传输 100% · 正在确认',
        captionLabel: null,
      };
    }
    if (spec.phase === 'error') {
      return {
        kind: 'task',
        fillPercent: pct,
        tone: 'danger',
        valueLabel: `${pct.toFixed(0)}%`,
        statusLabel: '传输异常',
        captionLabel: null,
      };
    }
    if (spec.phase === 'paused') {
      return {
        kind: 'task',
        fillPercent: pct,
        tone: 'warn',
        valueLabel: `${pct.toFixed(0)}%`,
        statusLabel: '已暂停',
        captionLabel: null,
      };
    }
    return {
      kind: 'task',
      fillPercent: pct,
      tone: 'primary',
      valueLabel: `${pct.toFixed(0)}%`,
      statusLabel: '正在执行',
      captionLabel: null,
    };
  }

  // Type C: 'ups-countdown'
  const threshold = Math.max(1, Math.floor(Number(spec.shutdownAfterSec) || 300));
  const rawElapsed = Math.max(0, Math.floor(Number(spec.elapsedSec) || 0));
  const hasExplicitRemaining =
    spec.remainingSec !== null &&
    spec.remainingSec !== undefined &&
    !Number.isNaN(Number(spec.remainingSec));
  const remaining = hasExplicitRemaining
    ? Math.max(0, Math.floor(Number(spec.remainingSec)))
    : Math.max(0, threshold - rawElapsed);
  const elapsed = hasExplicitRemaining
    ? Math.max(rawElapsed, Math.max(0, threshold - remaining))
    : rawElapsed;
  const fillPercent = clampPercent((elapsed / threshold) * 100);

  return {
    kind: 'ups-countdown',
    fillPercent,
    tone: 'danger-countdown',
    valueLabel: `距插件关机复核 ${formatDurationMmSs(remaining)}`,
    statusLabel: '设备管家关机策略',
    captionLabel: `已计时 ${formatDurationMmSs(elapsed)} / ${formatDurationMmSs(threshold)}。到时复核供电和策略，仍满足条件才请求系统关机。`,
  };
}

export interface UpsTimerSnapshot {
  active: boolean;
  elapsedSec: number;
  remainingSec: number | null;
  startedAt: number | null;
  bootId?: string | null;
  shutdownRequest?: 'pending' | 'accepted' | 'failed' | 'unconfirmed' | null;
  retryInSec?: number | null;
}

export interface UpsSnapshot {
  sampleBootMs?: number | null;
  sampledAtMs?: number | null;
  sampleAgeMs?: number | null;
  requestRevision?: number;
  available: boolean;
  state: string | null;
  health: string | null;
  connected?: boolean | null;
  devicePower?: string | null;
  policyEnabled: boolean;
  shutdownAfterSec: number;
  timer?: UpsTimerSnapshot;
}

export type UpsCaseKind =
  | 'unavailable'
  | 'last_sample'
  | 'disconnected'
  | 'normal_adapter'
  | 'adapter_storage_sleep'
  | 'unconfirmed_state'
  | 'case_a_ups_no_policy'
  | 'case_b_ups_pending_timer'
  | 'case_b_ups_countdown'
  | 'shutdown_request'
  | 'case_c_adapter_unhealth';

export interface UpsPanelModel {
  caseKind: UpsCaseKind;
  promotedToTop: boolean;
  tone: 'neutral' | 'ok' | 'warn' | 'danger';
  badgeLabel: string;
  headline: string;
  description: string;
  policyOffNotice: string;
  supplyText: string;
  connectionText: string;
  devicePowerText: string;
  healthText: string;
  policyText: string;
  countdownBar: ProgressBarModel | null;
  toggleDisabled: boolean;
  toggleChecked: boolean | null;
}

const shutdownRequestLabels = {
  pending: '插件正在请求系统关机',
  accepted: '插件已请求系统关机',
  failed: '插件关机请求失败',
  unconfirmed: '插件关机请求结果未确认',
};

export function deriveUpsPanelModel(ups: UpsSnapshot | null | undefined, liveUnavailable = false, sampledAt?: string): UpsPanelModel {
  if (!ups) {
    return {
      caseKind: 'unavailable', promotedToTop: false, tone: 'neutral',
      badgeLabel: liveUnavailable ? '数据非实时' : '等待实时采样',
      headline: liveUnavailable ? '实时采样中断，等待重新连接' : '等待设备管家上报 UPS 状态',
      description: liveUnavailable ? '采样已中断，当前供电及主机是否已关机均无法确认。页面将自动重试。' : '等待服务端确认供电来源、外接 UPS 和关机策略。',
      supplyText: '未知', connectionText: '未知', healthText: '未知', devicePowerText: '未知',
      policyText: '未知', policyOffNotice: '取得服务端策略后可查看或更改设置。',
      toggleDisabled: true, toggleChecked: null, countdownBar: null,
    };
  }
  const state = ups?.state?.trim().toUpperCase();
  const health = ups?.health?.trim().toUpperCase();
  const onBattery = state === 'UPS';
  const onAdapter = state === 'ADAPTER';
  const storageSleeping = ups.devicePower === 'sleep';
  const batteryHeadline = storageSleeping ? 'UPS 电池供电，原厂存储已进入休眠保护' : 'NAS 正由 UPS 电池供电';
  // Older snapshots only contain the firmware's raw supply state.
  const connected = ups?.connected === undefined
    ? (onBattery || onAdapter ? true : state === 'DISABLE' ? false : null)
    : ups.connected;
  const policyEnabled = Boolean(ups?.policyEnabled);
  const shutdownAfterSec = ups?.shutdownAfterSec || 300;
  const timer = ups.timer;
  const request = timer?.shutdownRequest;
  const reviewDue = timer?.active && (timer.remainingSec ?? (shutdownAfterSec - timer.elapsedSec)) <= 0;
  const requestLabel = request ? shutdownRequestLabels[request] : reviewDue ? '插件已到关机复核时间，等待请求结果' : null;
  const devicePowerText = ups?.devicePower === 'sleep' ? '存储休眠保护模式'
    : ups?.devicePower === 'wake' ? '唤醒模式' : '未知';
  const supplyText = onBattery ? 'UPS 电池供电' : onAdapter ? '市电适配器供电'
    : state && state !== 'DISABLE' ? `未知 (${state})` : '未知';
  const unhealthy = connected !== false && health === 'UNHEALTH';
  // The firmware can initialize HEALTH even while it has no UPS connection.
  let healthText = '未知';
  if (connected === false) healthText = '不适用';
  else if (unhealthy) healthText = '异常';
  else if (connected === true && health === 'HEALTH') healthText = '正常';
  else if (health && health !== 'HEALTH') healthText = `未知 (${health})`;

  const common = {
    supplyText,
    connectionText: connected === true ? '已连接' : connected === false ? '未连接' : '未知',
    healthText,
    devicePowerText,
    policyText: policyEnabled ? '已开启' : '未开启',
    policyOffNotice: `开启后，设备管家检测到连续电池供电 ${shutdownAfterSec} 秒会复核并请求关机。关闭开关会清除插件倒计时。原厂固件可提前暂停数据池和磁盘。`,
    toggleDisabled: !ups?.available,
    toggleChecked: policyEnabled,
    countdownBar: null,
  };
  if (liveUnavailable) {
    const remaining = onBattery && policyEnabled && ups.timer?.active ? ups.timer.remainingSec : null;
    let lastReading = '下列状态来自上次成功采样。';
    if (requestLabel) lastReading = `上次采样时，${requestLabel}。`;
    else if (remaining != null) lastReading = `上次采样时，距插件关机复核剩余 ${remaining} 秒。`;
    return {
      ...common, caseKind: 'last_sample', promotedToTop: onBattery || unhealthy || storageSleeping || request === 'accepted', tone: 'warn',
      badgeLabel: '数据非实时', headline: sampledAt ? `最后一次采样 · ${sampledAt}` : '最后一次采样',
      description: `${lastReading}采样已中断，当前供电及主机是否已关机均无法确认。`,
      policyText: `上次${common.policyText}`, policyOffNotice: '连接恢复后可更改策略。',
      toggleDisabled: true,
    };
  }
  // A confirmed request remains known even while firmware supply readings are unavailable.
  if (request === 'accepted') {
    return {
      ...common, caseKind: 'shutdown_request', promotedToTop: true, tone: 'danger',
      badgeLabel: '插件关机请求', headline: shutdownRequestLabels.accepted,
      description: onBattery ? batteryHeadline + '。' : onAdapter ? 'NAS 正由市电适配器供电。' : '当前供电来源未知。',
      policyOffNotice: '系统已接受本次关机请求。恢复市电或关闭插件策略都不会撤销这次请求。',
    };
  }
  if (!ups?.available) {
    return {
      ...common, caseKind: 'unavailable', promotedToTop: false, tone: 'neutral',
      badgeLabel: 'UPS 状态不可用', headline: '尚未取得 UPS 状态',
      description: '等待固件上报供电和连接状态。',
    };
  }
  if (connected === false) {
    return {
      ...common, caseKind: 'disconnected', promotedToTop: false, tone: 'neutral',
      badgeLabel: '外接 UPS 未连接', headline: '固件报告外接 UPS 未连接',
      description: '当前无法从 UPS 确认 NAS 的供电来源。',
    };
  }
  if (onBattery) {
    if (!policyEnabled) {
      return {
        ...common, caseKind: 'case_a_ups_no_policy', promotedToTop: true, tone: unhealthy ? 'danger' : 'warn',
        badgeLabel: 'UPS 电池供电中', headline: batteryHeadline,
        description: '设备管家关机策略未开启。原厂存储保护独立生效。',
      };
    }
    if (requestLabel) {
      const retryIn = timer?.retryInSec;
      let description = batteryHeadline + '。';
      if ((request === 'failed' || request === 'unconfirmed') && retryIn != null) {
        description += retryIn > 0 ? `若仍满足关机条件，${retryIn} 秒后可重试。` : '已到重试时间，等待插件复核供电和策略。';
      }
      return {
        ...common, caseKind: 'shutdown_request', promotedToTop: true, tone: 'danger',
        badgeLabel: '插件关机请求', headline: requestLabel, description,
      };
    }
    if (!ups.timer?.active) {
      return {
        ...common, caseKind: 'case_b_ups_pending_timer', promotedToTop: true, tone: unhealthy ? 'danger' : 'warn',
        badgeLabel: 'UPS 电池供电中', headline: batteryHeadline,
        description: '设备管家关机策略已开启，等待服务端确认倒计时。',
      };
    }
    return {
      ...common, caseKind: 'case_b_ups_countdown', promotedToTop: true, tone: 'danger',
      badgeLabel: '插件关机复核倒计时', headline: batteryHeadline,
      description: '设备管家已开始计时。恢复适配器供电会清除插件倒计时。',
      countdownBar: deriveProgressBarModel({
        kind: 'ups-countdown', elapsedSec: ups.timer.elapsedSec, remainingSec: ups.timer.remainingSec, shutdownAfterSec,
      }),
    };
  }
  if (onAdapter && storageSleeping) {
    return {
      ...common, caseKind: 'adapter_storage_sleep', promotedToTop: true, tone: unhealthy ? 'danger' : 'warn',
      badgeLabel: '原厂存储休眠保护', headline: '市电适配器供电，原厂存储仍处于休眠保护',
      description: unhealthy ? '固件同时报告外接 UPS 健康异常。' : '等待固件上报存储唤醒。',
    };
  }
  if (unhealthy) {
    return {
      ...common, caseKind: 'case_c_adapter_unhealth', promotedToTop: true, tone: 'danger',
      badgeLabel: 'UPS 健康告警', headline: '固件报告外接 UPS 健康异常',
      description: onAdapter ? 'NAS 当前仍为适配器供电，请检查外接 UPS。' : 'NAS 当前供电来源未确认，请检查外接 UPS。',
    };
  }
  if (onAdapter && connected && health === 'HEALTH') {
    return {
      ...common, caseKind: 'normal_adapter', promotedToTop: false, tone: 'ok',
      badgeLabel: '适配器供电', headline: 'NAS 正由市电适配器供电',
      description: '外接 UPS 已连接，固件报告其健康状态正常。',
    };
  }
  return {
    ...common, caseKind: 'unconfirmed_state', promotedToTop: false, tone: 'warn',
    badgeLabel: 'UPS 状态未完整确认', headline: onAdapter ? 'NAS 正由市电适配器供电' : 'NAS 供电来源未知',
    description: '固件仅上报了部分可识别的 UPS 状态。',
  };
}

export interface SmartDriveItem {
  device: string;
  model: string;
  serial: string;
  capacityBytes: number | null;
  rotationRate: number | null;
  standby: boolean;
  smartAvailable: boolean;
  smartPassed: boolean | null;
  temperatureCelsius: number | null;
  powerOnHours: number | null;
  reallocatedSectors: number | null;
  pendingSectors: number | null;
  offlineUncorrectable: number | null;
  crcErrors: number | null;
}

export interface SmartDriveViewModel {
  device: string;
  model: string;
  serialText: string;
  capacityText: string;
  mediaTypeText: string;
  standby: boolean;
  badgeTone: 'ok' | 'warn' | 'danger' | 'standby';
  badgeLabel: string;
  standbyNotice: string | null;
  temperatureText: string;
  powerOnHoursText: string;
  reallocatedText: string;
  pendingText: string;
  uncorrectableText: string;
  crcErrorsText: string;
  hasSectorWarning: boolean;
}

/**
 * SMART Drive ViewModel with Standby Non-Wake Protection (UI_UX_DESIGN.md §7.2):
 * When `standby === true`, renders neutral `--status-standby` badge + crescent moon
 * and explicit notice that SMART was skipped to avoid waking the sleeping disk.
 */
export function deriveSmartDriveModel(drive: SmartDriveItem): SmartDriveViewModel {
  const mediaTypeText =
    drive.rotationRate === 0
      ? 'SSD / NVMe 固态存储'
      : drive.rotationRate && drive.rotationRate > 0
        ? `${drive.rotationRate} RPM 机械硬盘`
        : drive.device.includes('nvme')
          ? 'NVMe 固态存储'
          : '物理块设备';

  const capacityText = formatBytes(drive.capacityBytes);
  const serialText = drive.serial ? `S/N: ${drive.serial}` : 'S/N: 未知';

  if (drive.standby) {
    return {
      device: drive.device,
      model: drive.model || '未知型号',
      serialText,
      capacityText,
      mediaTypeText,
      standby: true,
      badgeTone: 'standby',
      badgeLabel: '休眠保护中',
      standbyNotice: '休眠中 · 本次未读取 SMART（未唤醒磁盘）',
      temperatureText: '未唤醒',
      powerOnHoursText: '未唤醒',
      reallocatedText: '--',
      pendingText: '--',
      uncorrectableText: '--',
      crcErrorsText: '--',
      hasSectorWarning: false,
    };
  }

  const reallocated = drive.reallocatedSectors ?? 0;
  const pending = drive.pendingSectors ?? 0;
  const uncorrectable = drive.offlineUncorrectable ?? 0;
  const hasSectorWarning = reallocated > 0 || pending > 0 || uncorrectable > 0;

  let badgeTone: 'ok' | 'warn' | 'danger' | 'standby' = 'standby';
  let badgeLabel = 'SMART 未知';
  if (drive.smartPassed === false) {
    badgeTone = 'danger';
    badgeLabel = 'SMART 告警';
  } else if (hasSectorWarning) {
    badgeTone = 'warn';
    badgeLabel = '扇区注意';
  } else if (drive.smartPassed === true) {
    badgeTone = 'ok';
    badgeLabel = 'SMART 正常';
  }

  return {
    device: drive.device,
    model: drive.model || '未知型号',
    serialText,
    capacityText,
    mediaTypeText,
    standby: false,
    badgeTone,
    badgeLabel,
    standbyNotice: null,
    temperatureText:
      drive.temperatureCelsius !== null && drive.temperatureCelsius !== undefined
        ? `${Number(drive.temperatureCelsius).toFixed(0)}°C`
        : '--',
    powerOnHoursText:
      drive.powerOnHours !== null && drive.powerOnHours !== undefined
        ? `${drive.powerOnHours} 小时`
        : '--',
    reallocatedText:
      drive.reallocatedSectors !== null && drive.reallocatedSectors !== undefined
        ? String(drive.reallocatedSectors)
        : '--',
    pendingText:
      drive.pendingSectors !== null && drive.pendingSectors !== undefined
        ? String(drive.pendingSectors)
        : '--',
    uncorrectableText:
      drive.offlineUncorrectable !== null && drive.offlineUncorrectable !== undefined
        ? String(drive.offlineUncorrectable)
        : '--',
    crcErrorsText:
      drive.crcErrors !== null && drive.crcErrors !== undefined ? String(drive.crcErrors) : '--',
    hasSectorWarning,
  };
}

export interface DockerContainerStats {
  cpuPercent: string;
  memoryPercent: string;
  memoryUsage: string;
  networkIo: string;
  blockIo: string;
  pids: string;
}

export interface DockerContainerItem {
  id: string;
  name: string;
  image: string;
  state: string;
  status: string;
  ports: string;
  runningFor: string;
  system: boolean;
  stats: DockerContainerStats | null;
}

export interface DockerContainerViewModel {
  id: string;
  name: string;
  image: string;
  state: string;
  isRunning: boolean;
  statusText: string;
  portsText: string;
  isProtectedSystem: boolean;
  systemBadgeLabel: string | null;
  stateTone: 'ok' | 'standby' | 'warn';
  stateLabel: string;
  statsSummary: {
    cpu: string;
    memory: string;
    io: string;
    pids: string;
  } | null;
}

export function deriveDockerContainerModel(
  container: DockerContainerItem,
): DockerContainerViewModel {
  const stateLower = (container.state || '').toLowerCase();
  const isRunning = stateLower === 'running';
  const isProtectedSystem = Boolean(container.system || container.name === 'miot_central');

  const stateTone: 'ok' | 'standby' | 'warn' = isRunning
    ? 'ok'
    : stateLower === 'exited'
      ? 'standby'
      : 'warn';
  const stateLabel = isRunning
    ? '运行中'
    : stateLower === 'exited'
      ? '已停止'
      : container.state || '未知';

  // Never fabricate 0% resource usage for exited/stopped containers
  const statsSummary =
    isRunning && container.stats
      ? {
          cpu: container.stats.cpuPercent || '0.00%',
          memory: container.stats.memoryUsage
            ? `${container.stats.memoryUsage}${container.stats.memoryPercent ? ` (${container.stats.memoryPercent})` : ''}`
            : container.stats.memoryPercent || '--',
          io: `网络 ${container.stats.networkIo || '--'} · 磁盘 ${container.stats.blockIo || '--'}`,
          pids: container.stats.pids || '--',
        }
      : null;

  return {
    id: container.id || container.name,
    name: container.name,
    image: container.image || '未知镜像',
    state: stateLower,
    isRunning,
    statusText: container.status || stateLabel,
    portsText: container.ports || '无端口映射',
    isProtectedSystem,
    systemBadgeLabel: isProtectedSystem ? '系统核心 · 受保护' : null,
    stateTone,
    stateLabel,
    statsSummary,
  };
}

export type HistoryMetricKey =
  | 'cpuPercent'
  | 'memoryPercent'
  | 'storageUsedBytes'
  | 'maxTempCelsius'
  | 'maxFanRpm'
  | 'networkBps'
  | 'diskIoBps';

export interface HistoryPoint {
  at: number;
  cpuPercent: number | null;
  memoryPercent: number | null;
  storagePercent: number | null;
  storageUsedBytes?: number | null;
  maxTempCelsius: number | null;
  maxFanRpm?: number | null;
  networkBps: number | null;
  diskIoBps: number | null;
}

function isSameHistoryPoint(a: HistoryPoint, b: HistoryPoint): boolean {
  return (
    a.at === b.at &&
    a.cpuPercent === b.cpuPercent &&
    a.memoryPercent === b.memoryPercent &&
    a.storagePercent === b.storagePercent &&
    (a.storageUsedBytes ?? null) === (b.storageUsedBytes ?? null) &&
    a.maxTempCelsius === b.maxTempCelsius &&
    (a.maxFanRpm ?? null) === (b.maxFanRpm ?? null) &&
    a.networkBps === b.networkBps &&
    a.diskIoBps === b.diskIoBps
  );
}

function areHistoryPointsEqual(
  a: ReadonlyArray<HistoryPoint>,
  b: ReadonlyArray<HistoryPoint>,
): boolean {
  if (a === b) {
    return true;
  }
  if (a.length !== b.length) {
    return false;
  }
  if (a.length === 0) {
    return true;
  }
  if (!isSameHistoryPoint(a[a.length - 1], b[b.length - 1])) {
    return false;
  }
  for (let i = 0; i < a.length - 1; i += 1) {
    if (!isSameHistoryPoint(a[i], b[i])) {
      return false;
    }
  }
  return true;
}

/**
 * Merges incoming `/api/details` history points into the client buffer while:
 * - Preserving the exact `prevPoints` array reference when zero new points arrive
 *   or when a full fallback snapshot matches the existing buffer.
 * - Appending server-verified contiguous incremental points in exact server order
 *   and trimming to `maxPoints`.
 */
export function mergeHistoryPoints(
  prevPoints: HistoryPoint[],
  incomingPoints: ReadonlyArray<HistoryPoint> | null | undefined,
  options?: { incremental?: boolean; maxPoints?: number },
): HistoryPoint[] {
  const incoming = Array.isArray(incomingPoints) ? incomingPoints : [];
  const rawLimit = options?.maxPoints;
  const limit =
    rawLimit !== undefined && Number.isFinite(rawLimit) && rawLimit >= 0
      ? Math.floor(rawLimit)
      : 1440;

  if (options?.incremental === true) {
    if (limit === 0) {
      return prevPoints.length === 0 ? prevPoints : [];
    }
    if (incoming.length === 0) {
      return prevPoints.length <= limit ? prevPoints : prevPoints.slice(-limit);
    }
    const combined = [...prevPoints, ...incoming];
    return combined.length > limit ? combined.slice(-limit) : combined;
  }

  const next = limit === 0 ? [] : incoming.length > limit ? incoming.slice(-limit) : incoming;
  if (areHistoryPointsEqual(prevPoints, next)) {
    return prevPoints;
  }
  return Array.isArray(next) ? [...next] : [];
}

export interface HistoryMetricMeta {
  key: HistoryMetricKey;
  label: string;
  shortLabel: string;
  formatValue: (value: number | null | undefined) => string;
  isPercentage: boolean;
}

export const HISTORY_METRICS: ReadonlyArray<HistoryMetricMeta> = [
  {
    key: 'cpuPercent',
    label: 'CPU 使用率',
    shortLabel: 'CPU',
    formatValue: (v) => (v === null || v === undefined ? '不可用' : `${Number(v).toFixed(1)}%`),
    isPercentage: true,
  },
  {
    key: 'memoryPercent',
    label: '内存占用',
    shortLabel: '内存',
    formatValue: (v) => (v === null || v === undefined ? '不可用' : `${Number(v).toFixed(1)}%`),
    isPercentage: true,
  },
  {
    key: 'storageUsedBytes',
    label: '存储池已用空间变化',
    shortLabel: '存储变化',
    formatValue: (v) => {
      if (v == null) return '不可用';
      const sign = v > 0 ? '+' : v < 0 ? '-' : '';
      return `${sign}${formatBytes(Math.abs(v))}`;
    },
    isPercentage: false,
  },
  {
    key: 'maxTempCelsius',
    label: '最高温度',
    shortLabel: '温度',
    formatValue: (v) => (v === null || v === undefined ? '不可用' : `${Number(v).toFixed(1)}°C`),
    isPercentage: false,
  },
  {
    key: 'maxFanRpm',
    label: '最高风扇转速',
    shortLabel: '风扇转速',
    formatValue: (rpm) => (rpm == null ? '无数据' : `${Math.round(rpm)} RPM`),
    isPercentage: false,
  },
  {
    key: 'networkBps',
    label: '网络总吞吐',
    shortLabel: '网络吞吐',
    formatValue: (v) => formatRateBps(v),
    isPercentage: false,
  },
  {
    key: 'diskIoBps',
    label: '磁盘总吞吐',
    shortLabel: '磁盘 I/O',
    formatValue: (v) => formatRateBps(v),
    isPercentage: false,
  },
];

export function getHistoryMetricMeta(metric: HistoryMetricKey): HistoryMetricMeta {
  return HISTORY_METRICS.find((m) => m.key === metric) ?? HISTORY_METRICS[0];
}

export interface PlottedHistoryPoint {
  index: number;
  at: number;
  timeLabel: string;
  value: number;
  formattedValue: string;
  x: number;
  y: number;
}

export interface ChartGridLine {
  y: number;
  value: number;
  label: string;
}

export interface ChartGeometry {
  metric: HistoryMetricMeta;
  width: number;
  height: number;
  padLeft: number;
  padRight: number;
  padTop: number;
  padBottom: number;
  plottedPoints: PlottedHistoryPoint[];
  segments: PlottedHistoryPoint[][];
  linePath: string;
  polylinePoints: string;
  areaPath: string;
  gridLines: ChartGridLine[];
  timeDomain: [number, number] | null;
  minValue: number | null;
  maxValue: number | null;
  latestPoint: PlottedHistoryPoint | null;
}

function storageHistoryWindow(points: ReadonlyArray<HistoryPoint>): HistoryPoint[] {
  const dated = points.filter(p => Number.isFinite(p.at) && p.at > 0).sort((a, b) => a.at - b.at);
  const latestAt = dated[dated.length - 1]?.at ?? 0;
  const startAt = latestAt - 24 * 60 * 60 * 1000;
  return dated.filter(p => p.at >= startAt);
}

/**
 * Computes 24-hour SVG chart geometry:
 * - Positions X coordinates proportionally by actual timestamp `(at - domainStartAt) / (domainEndAt - domainStartAt)`
 *   so sampling outages or uneven intervals are accurately represented on the horizontal time axis.
 * - Splits the curve and gradient area fill into contiguous `segments` whenever a metric sample is `null`
 *   or when the timestamp gap between adjacent samples exceeds `maxGapMs` (default 180s for 60s sampling).
 */
export function deriveChartGeometry(
  points: ReadonlyArray<HistoryPoint>,
  metricKey: HistoryMetricKey,
  width = 760,
  height = 240,
  maxGapMs = 180_000,
): ChartGeometry {
  const metric = getHistoryMetricMeta(metricKey);
  const isStorageChange = metricKey === 'storageUsedBytes';
  const padLeft = isStorageChange ? 76 : 56;
  const padRight = 20;
  const padTop = 20;
  const padBottom = 32;
  const plotW = Math.max(1, width - padLeft - padRight);
  const plotH = Math.max(1, height - padTop - padBottom);

  interface ValidSampleEntry {
    at: number;
    value: number;
    hasGapBefore: boolean;
  }

  const valid: ValidSampleEntry[] = [];
  const allValidTimestamps: number[] = [];
  let sawMissingSinceLastValid = false;
  let baselineBytes: number | null = null;

  for (const pt of isStorageChange ? storageHistoryWindow(points) : points) {
    const atNum = Number(pt.at);
    const hasValidAt = Number.isFinite(atNum) && atNum > 0;
    if (hasValidAt) {
      allValidTimestamps.push(atNum);
    }
    const raw: unknown = pt[metricKey];
    const numVal =
      typeof raw === 'number'
        ? raw
        : typeof raw === 'string' && raw.trim() !== ''
          ? Number(raw)
          : NaN;
    const hasValue = Number.isFinite(numVal) && (!isStorageChange || numVal >= 0);
    if (!hasValue) {
      if (valid.length > 0) {
        sawMissingSinceLastValid = true;
      }
      continue;
    }
    const prev = valid.length > 0 ? valid[valid.length - 1] : null;
    const timeGapExceeded =
      prev !== null &&
      hasValidAt &&
      Number.isFinite(prev.at) &&
      prev.at > 0 &&
      (atNum - prev.at > maxGapMs || atNum < prev.at);
    let value = numVal;
    if (isStorageChange) {
      baselineBytes ??= numVal;
      value -= baselineBytes;
    }
    valid.push({
      at: atNum,
      value,
      hasGapBefore: prev !== null && (sawMissingSinceLastValid || timeGapExceeded),
    });
    sawMissingSinceLastValid = false;
  }

  if (valid.length === 0) {
    return {
      metric,
      width,
      height,
      padLeft,
      padRight,
      padTop,
      padBottom,
      plottedPoints: [],
      segments: [],
      linePath: '',
      polylinePoints: '',
      areaPath: '',
      gridLines: [],
      timeDomain: null,
      minValue: null,
      maxValue: null,
      latestPoint: null,
    };
  }

  const rawMin = Math.min(...valid.map((v) => v.value));
  const rawMax = Math.max(...valid.map((v) => v.value));
  let minBound = metric.isPercentage ? 0 : Math.min(0, rawMin);
  let maxBound = metric.isPercentage
    ? 100
    : rawMax <= minBound
      ? minBound + 10
      : rawMax * 1.1;
  if (isStorageChange) {
    maxBound = Math.max(500 * 1024 ** 2, Math.abs(rawMin), Math.abs(rawMax));
    minBound = -maxBound;
  }
  const span = Math.max(1e-6, maxBound - minBound);

  const domainStartAt =
    allValidTimestamps.length > 0 ? Math.min(...allValidTimestamps) : valid[0].at;
  const domainEndAt =
    allValidTimestamps.length > 0
      ? Math.max(...allValidTimestamps)
      : valid[valid.length - 1].at;
  const timeSpanMs = domainEndAt - domainStartAt;
  const useTimestampAxis = Number.isFinite(timeSpanMs) && timeSpanMs > 0;

  const plottedPoints: PlottedHistoryPoint[] = valid.map((item, idx) => {
    const ratioX =
      valid.length === 1 && !useTimestampAxis
        ? 0.5
        : useTimestampAxis && Number.isFinite(item.at) && item.at > 0
          ? Math.max(0, Math.min(1, (item.at - domainStartAt) / timeSpanMs))
          : valid.length === 1
            ? 0.5
            : idx / (valid.length - 1);
    const ratioY = Math.max(0, Math.min(1, (item.value - minBound) / span));
    const x = Number((padLeft + ratioX * plotW).toFixed(1));
    const y = Number((padTop + plotH - ratioY * plotH).toFixed(1));
    return {
      index: idx,
      at: item.at,
      timeLabel: formatWallClockTime(item.at, true),
      value: item.value,
      formattedValue: metric.formatValue(item.value),
      x,
      y,
    };
  });

  const segments: PlottedHistoryPoint[][] = [];
  for (let i = 0; i < plottedPoints.length; i += 1) {
    if (i === 0 || valid[i].hasGapBefore) {
      segments.push([plottedPoints[i]]);
    } else {
      segments[segments.length - 1].push(plottedPoints[i]);
    }
  }

  const polylinePoints = plottedPoints.map((pt) => `${pt.x},${pt.y}`).join(' ');
  const baselineY = Number((padTop + (isStorageChange ? plotH / 2 : plotH)).toFixed(1));

  const linePath = segments
    .map((seg) => {
      if (seg.length === 1) {
        return `M ${seg[0].x} ${seg[0].y} L ${seg[0].x} ${seg[0].y}`;
      }
      return `M ${seg[0].x} ${seg[0].y} ${seg
        .slice(1)
        .map((pt) => `L ${pt.x} ${pt.y}`)
        .join(' ')}`;
    })
    .join(' ');

  const firstPt = plottedPoints[0];
  const lastPt = plottedPoints[plottedPoints.length - 1];
  const areaPath =
    plottedPoints.length === 1 && !useTimestampAxis
      ? `M ${padLeft} ${firstPt.y} L ${width - padRight} ${firstPt.y} L ${width - padRight} ${baselineY} L ${padLeft} ${baselineY} Z`
      : segments
          .map((seg) => {
            if (seg.length === 1) {
              const x0 = Math.max(padLeft, Number((seg[0].x - 1).toFixed(1)));
              const x1 = Math.min(width - padRight, Number((seg[0].x + 1).toFixed(1)));
              return `M ${x0} ${baselineY} L ${x0} ${seg[0].y} L ${x1} ${seg[0].y} L ${x1} ${baselineY} Z`;
            }
            const segFirst = seg[0];
            const segLast = seg[seg.length - 1];
            const cmds = seg.map((pt) => `L ${pt.x} ${pt.y}`).join(' ');
            return `M ${segFirst.x} ${baselineY} ${cmds} L ${segLast.x} ${baselineY} Z`;
          })
          .join(' ');

  const steps = 4;
  const gridLines: ChartGridLine[] = [];
  for (let i = 0; i <= steps; i += 1) {
    const ratio = i / steps;
    const val = maxBound - ratio * span;
    const y = Number((padTop + ratio * plotH).toFixed(1));
    gridLines.push({
      y,
      value: val,
      label: metric.formatValue(val),
    });
  }

  return {
    metric,
    width,
    height,
    padLeft,
    padRight,
    padTop,
    padBottom,
    plottedPoints,
    segments,
    linePath,
    polylinePoints,
    areaPath,
    gridLines,
    timeDomain: allValidTimestamps.length > 0 ? [domainStartAt, domainEndAt] : null,
    minValue: rawMin,
    maxValue: rawMax,
    latestPoint: lastPt,
  };
}

/**
 * Reconciles the user's pinned or hovered sample timestamp across polling updates.
 * Ensures that 2s/15s background polling does not reset or jump the user's active
 * inspection point on the 24h InteractiveChart.
 */
export function reconcileSelectedPoint(
  plottedPoints: ReadonlyArray<PlottedHistoryPoint>,
  pinnedAt: number | null,
  hoveredAt: number | null,
): PlottedHistoryPoint | null {
  if (plottedPoints.length === 0) {
    return null;
  }
  const targetAt = pinnedAt ?? hoveredAt;
  if (targetAt === null) {
    return plottedPoints[plottedPoints.length - 1];
  }
  const exact = plottedPoints.find((pt) => pt.at === targetAt);
  if (exact) {
    return exact;
  }
  // If the exact point was updated in-place within the same 60s bucket, pick closest within 90s
  let closest: PlottedHistoryPoint | null = null;
  let minDiff = Infinity;
  for (const pt of plottedPoints) {
    const diff = Math.abs(pt.at - targetAt);
    if (diff < minDiff) {
      minDiff = diff;
      closest = pt;
    }
  }
  if (closest && minDiff <= 90_000) {
    return closest;
  }
  return plottedPoints[plottedPoints.length - 1];
}

/**
 * Resolves only an actively hovered, touched, or pinned point for floating popover inspection.
 * Returns null when nothing is hovered or pinned (e.g. dismissed by clicking outside).
 */
export function reconcileActiveInspectionPoint(
  plottedPoints: ReadonlyArray<PlottedHistoryPoint>,
  pinnedAt: number | null,
  hoveredAt: number | null,
): PlottedHistoryPoint | null {
  if (plottedPoints.length === 0) {
    return null;
  }
  const targetAt = hoveredAt ?? pinnedAt;
  if (targetAt === null) {
    return null;
  }
  const exact = plottedPoints.find((pt) => pt.at === targetAt);
  if (exact) {
    return exact;
  }
  let closest: PlottedHistoryPoint | null = null;
  let minDiff = Infinity;
  for (const pt of plottedPoints) {
    const diff = Math.abs(pt.at - targetAt);
    if (diff < minDiff) {
      minDiff = diff;
      closest = pt;
    }
  }
  if (closest && minDiff <= 90_000) {
    return closest;
  }
  return null;
}

export interface SvgScreenTransformable {
  getScreenCTM?: () => {
    inverse: () => { a: number; b?: number; c?: number; d?: number; e: number; f?: number };
  } | null;
  createSVGPoint?: () => {
    x: number;
    y: number;
    matrixTransform: (matrix?: DOMMatrixInit) => { x: number; y: number };
  };
  getBoundingClientRect?: () => { left: number; width: number };
}

/**
 * Converts clientX into SVG viewBox X coordinates, using `getScreenCTM().inverse()` when
 * available to prevent drift under dynamic aspect scaling, with bounding-rect fallback.
 */
export function mapClientXToChartX(
  clientX: number,
  svgEl: SvgScreenTransformable | null,
  fallbackRect?: { left: number; width: number } | null,
  viewBoxWidth = 760,
): number | null {
  if (!Number.isFinite(clientX) || !Number.isFinite(viewBoxWidth) || viewBoxWidth <= 0) {
    return null;
  }
  try {
    const ctm = svgEl?.getScreenCTM?.();
    if (ctm && typeof ctm.inverse === 'function') {
      const inv = ctm.inverse();
      if (svgEl && typeof svgEl.createSVGPoint === 'function') {
        const pt = svgEl.createSVGPoint();
        pt.x = clientX;
        pt.y = 0;
        const mapped = pt.matrixTransform(inv);
        if (Number.isFinite(mapped?.x)) {
          return Math.max(0, Math.min(viewBoxWidth, mapped.x));
        }
      }
      if (Number.isFinite(inv?.a) && Number.isFinite(inv?.e)) {
        const mappedX = inv.a * clientX + inv.e;
        if (Number.isFinite(mappedX)) {
          return Math.max(0, Math.min(viewBoxWidth, mappedX));
        }
      }
    }
  } catch {
    // Non-invertible CTM fallback uses bounding rect below
  }

  const rect = fallbackRect ?? svgEl?.getBoundingClientRect?.() ?? null;
  if (!rect || !Number.isFinite(rect.width) || rect.width <= 0 || !Number.isFinite(rect.left)) {
    return null;
  }
  const ratio = (clientX - rect.left) / rect.width;
  return Math.max(0, Math.min(viewBoxWidth, ratio * viewBoxWidth));
}

export interface ChartPopoverLayout {
  leftPx: number;
  topPx: number;
  placement: 'above' | 'below';
}

export function computeChartPopoverLayout(params: {
  dotX: number;
  dotY: number;
  chartWidth: number;
  chartHeight: number;
  popoverWidth?: number;
  popoverHeight?: number;
  edgeMargin?: number;
}): ChartPopoverLayout {
  const safeWidth = Number.isFinite(params.chartWidth) ? Math.max(120, params.chartWidth) : 760;
  const safeHeight = Number.isFinite(params.chartHeight) ? Math.max(100, params.chartHeight) : 230;
  const popW = Number.isFinite(params.popoverWidth) ? Math.max(80, params.popoverWidth!) : 164;
  const popH = Number.isFinite(params.popoverHeight) ? Math.max(40, params.popoverHeight!) : 64;
  const margin = Number.isFinite(params.edgeMargin) ? Math.max(0, params.edgeMargin!) : 6;
  const dotGap = 12;

  const dotX = Number.isFinite(params.dotX) ? params.dotX : safeWidth / 2;
  const dotY = Number.isFinite(params.dotY) ? params.dotY : safeHeight / 2;

  const maxLeft = Math.max(margin, safeWidth - popW - margin);
  const leftPx = Math.round(Math.max(margin, Math.min(maxLeft, dotX - popW / 2)));

  const aboveTop = dotY - dotGap - popH;
  if (aboveTop >= margin) {
    return {
      leftPx,
      topPx: Math.round(aboveTop),
      placement: 'above',
    };
  }
  const maxTop = Math.max(margin, safeHeight - popH - margin);
  const belowTop = Math.min(maxTop, dotY + dotGap);
  return {
    leftPx,
    topPx: Math.round(Math.max(margin, belowTop)),
    placement: 'below',
  };
}

export function findNearestPointByX(
  plottedPoints: ReadonlyArray<PlottedHistoryPoint>,
  targetX: number,
): PlottedHistoryPoint | null {
  if (plottedPoints.length === 0) {
    return null;
  }
  let best = plottedPoints[0];
  let bestDist = Math.abs(best.x - targetX);
  for (let i = 1; i < plottedPoints.length; i += 1) {
    const candidate = plottedPoints[i];
    const dist = Math.abs(candidate.x - targetX);
    if (dist < bestDist) {
      best = candidate;
      bestDist = dist;
    }
  }
  return best;
}

export function deriveDrivesHeaderLabel(
  cachedAtMs: number | null | undefined,
  ttlSec = 300,
): string {
  const mins = Math.max(1, Math.round(ttlSec / 60));
  if (!cachedAtMs || cachedAtMs <= 0) {
    return `SMART 采样（${mins} 分钟缓存）`;
  }
  return `SMART 上次读取 ${formatWallClockTime(cachedAtMs, false)}（${mins} 分钟缓存）`;
}

export function deriveDockerHeaderLabel(
  cachedAtMs: number | null | undefined,
  statsTtlSec = 10,
): string {
  const secs = Math.max(1, Math.round(statsTtlSec));
  if (!cachedAtMs || cachedAtMs <= 0) {
    return `资源统计（${secs} 秒缓存）`;
  }
  return `资源统计上次读取 ${formatWallClockTime(cachedAtMs, true)}（${secs} 秒缓存）`;
}

export type SmartTestAction = 'short' | 'long' | 'abort';
export type SmartScheduleFrequency = 'daily' | 'weekly' | 'monthly';

export interface SmartActiveTest {
  id: string;
  device: string;
  model: string;
  testType: 'short' | 'long';
  source: 'manual' | 'scheduled';
  status: 'running';
  startedAtMs: number;
  updatedAtMs: number;
  progressPercent: number;
  estimatedDurationSec: number;
  remainingSec: number;
  detail: string;
}

export interface SmartTestHistoryItem {
  id: string;
  device: string;
  model: string;
  testType: 'short' | 'long';
  source: 'manual' | 'scheduled';
  status: 'passed' | 'failed' | 'aborted' | 'unknown';
  startedAtMs: number;
  finishedAtMs: number;
  detail: string;
}

export interface SmartScheduleEntry {
  enabled: boolean;
  frequency: SmartScheduleFrequency;
  dayOfWeek: number;
  dayOfMonth: number;
  hour: number;
  minute: number;
}

export interface SmartScheduleConfig {
  quick: SmartScheduleEntry;
  extended: SmartScheduleEntry;
  skipStandby: boolean;
  devices: string[];
  lastRunSlots?: Record<string, string>;
}

export interface SmartTestsPayload {
  active: Record<string, SmartActiveTest>;
  history: SmartTestHistoryItem[];
  schedule: SmartScheduleConfig;
}

export interface AlertThresholdRule {
  enabled: boolean;
  warn: number;
  critical: number;
}

export interface AlertRulesConfig {
  cooldownSec: number;
  webhook: {
    enabled: boolean;
    url: string;
  };
  rules: {
    driveTemp: AlertThresholdRule;
    sensorTemp: AlertThresholdRule;
    badSectors: AlertThresholdRule;
    smartHealth: { enabled: boolean };
    storageUsage: AlertThresholdRule;
  };
}

export interface ActiveAlertItem {
  key: string;
  rule: string;
  target: string;
  severity: 'warning' | 'critical';
  title: string;
  detail: string;
  value: number | boolean;
  threshold: number | boolean;
  updatedAtMs: number;
}

export interface AlertEventItem {
  id: string;
  source: string;
  event: string;
  key: string;
  rule: string;
  target: string;
  severity: 'warning' | 'critical';
  title: string;
  detail: string;
  value: number | boolean;
  threshold: number | boolean;
  timestampMs: number;
}

export interface AlertsPayload {
  rules: AlertRulesConfig;
  activeAlerts: ActiveAlertItem[];
  recentEvents: AlertEventItem[];
}

export interface AlertSummaryPayload {
  activeCount: number;
  criticalCount: number;
  warningCount: number;
  activeAlerts: ActiveAlertItem[];
}

export interface SmartTestSummaryPayload {
  activeCount: number;
  activeDevices: string[];
}

export function createDefaultSmartSchedule(): SmartScheduleConfig {
  return {
    quick: {
      enabled: false,
      frequency: 'weekly',
      dayOfWeek: 6,
      dayOfMonth: 1,
      hour: 3,
      minute: 0,
    },
    extended: {
      enabled: false,
      frequency: 'monthly',
      dayOfWeek: 6,
      dayOfMonth: 1,
      hour: 4,
      minute: 0,
    },
    skipStandby: true,
    devices: [],
  };
}

export function createDefaultAlertRules(): AlertRulesConfig {
  return {
    cooldownSec: 900,
    webhook: {
      enabled: false,
      url: '',
    },
    rules: {
      driveTemp: { enabled: true, warn: 50, critical: 60 },
      sensorTemp: { enabled: true, warn: 75, critical: 85 },
      badSectors: { enabled: true, warn: 1, critical: 10 },
      smartHealth: { enabled: true },
      storageUsage: { enabled: true, warn: 80, critical: 90 },
    },
  };
}

export function formatRemainingDurationZh(sec: number | null | undefined): string {
  if (sec === null || sec === undefined || !Number.isFinite(Number(sec))) {
    return '估算中';
  }
  const clean = Math.max(0, Math.floor(Number(sec)));
  if (clean < 60) {
    return `约 ${clean} 秒`;
  }
  const hours = Math.floor(clean / 3600);
  const mins = Math.ceil((clean % 3600) / 60);
  if (hours > 0) {
    return `约 ${hours} 小时 ${mins} 分钟`;
  }
  return `约 ${mins} 分钟`;
}
