export type PollingChannel = 'live' | 'details';

export interface PollingSequenceState {
  live: {
    latestIssuedSeq: number;
    latestAcceptedSeq: number;
  };
  details: {
    latestIssuedSeq: number;
    latestAcceptedSeq: number;
  };
}

export function createPollingSequenceTracker(): PollingSequenceState {
  return {
    live: { latestIssuedSeq: 0, latestAcceptedSeq: 0 },
    details: { latestIssuedSeq: 0, latestAcceptedSeq: 0 },
  };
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
      },
    },
  };
}

/**
 * Validates whether an incoming polling response should be applied.
 * Per SECURITY_ARCHITECTURE.md §3.4 & UI_UX_DESIGN.md §7.2:
 * Uses strictly monotonic per-channel request sequence IDs rather than
 * comparing wall-clock `sampledAtMs` (which can stall if NTP/clock rolls back).
 */
export function acceptChannelResponse(
  state: PollingSequenceState,
  channel: PollingChannel,
  responseSeq: number,
): { accepted: boolean; nextState: PollingSequenceState } {
  const current = state[channel];
  if (responseSeq < current.latestIssuedSeq || responseSeq <= current.latestAcceptedSeq) {
    return { accepted: false, nextState: state };
  }
  return {
    accepted: true,
    nextState: {
      ...state,
      [channel]: {
        ...current,
        latestAcceptedSeq: responseSeq,
      },
    },
  };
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
  return `${val.toFixed(val >= 100 || idx === 0 ? 0 : 1)} ${units[idx]}`;
}

export function formatRateBps(bps: number | null | undefined): string {
  if (bps === null || bps === undefined || Number.isNaN(Number(bps))) {
    return '不可用';
  }
  return `${formatBytes(bps)}/s`;
}

export function formatDurationMmSs(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || Number.isNaN(Number(seconds))) {
    return '-- 分 -- 秒';
  }
  const total = Math.max(0, Math.floor(Number(seconds)));
  const mm = String(Math.floor(total / 60)).padStart(2, '0');
  const ss = String(total % 60).padStart(2, '0');
  return `${mm} 分 ${ss} 秒`;
}

export function formatUptimeZh(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || Number.isNaN(Number(seconds))) {
    return '运行时间未知';
  }
  const total = Math.max(0, Math.floor(Number(seconds)));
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

export function formatWallClockTime(
  ms: number | null | undefined,
  includeSeconds = false,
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

export type ProgressBarSpec =
  | {
      kind: 'capacity';
      percent: number | null | undefined;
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

    if (pct >= dangerAt) {
      return {
        kind: 'capacity',
        fillPercent: pct,
        tone: 'danger',
        valueLabel: `${pct.toFixed(1)}%`,
        statusLabel: '高负载告警',
        captionLabel: null,
      };
    }
    if (pct >= warnAt) {
      return {
        kind: 'capacity',
        fillPercent: pct,
        tone: 'warn',
        valueLabel: `${pct.toFixed(1)}%`,
        statusLabel: '负载偏高',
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
  const elapsed = Math.max(0, Math.floor(Number(spec.elapsedSec) || 0));
  const remaining = Math.max(0, threshold - elapsed);
  const fillPercent = clampPercent((elapsed / threshold) * 100);

  return {
    kind: 'ups-countdown',
    fillPercent,
    tone: 'danger-countdown',
    valueLabel: `预计 ${formatDurationMmSs(remaining)} 后安全关机`,
    statusLabel: '断电关机倒计时',
    captionLabel: `已等待 ${formatDurationMmSs(elapsed)} / 阈值 ${formatDurationMmSs(threshold)}`,
  };
}

export interface UpsTimerSnapshot {
  active: boolean;
  elapsedSec: number;
  remainingSec: number | null;
  startedAt: number | null;
  bootId?: string | null;
}

export interface UpsSnapshot {
  available: boolean;
  state: string | null;
  health: string | null;
  policyEnabled: boolean;
  shutdownAfterSec: number;
  timer?: UpsTimerSnapshot;
}

export type UpsCaseKind =
  | 'unavailable'
  | 'normal_adapter'
  | 'case_a_ups_no_policy'
  | 'case_b_ups_countdown'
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
  healthText: string;
  policyText: string;
  countdownBar: ProgressBarModel | null;
  toggleDisabled: boolean;
  toggleChecked: boolean;
}

/**
 * UPS 3-Dimension Orthogonal State Decoupling & Dynamic Top-Promotion (UI_UX_DESIGN.md §7.2):
 * Decouples supply `state` (ADAPTER | UPS), hardware `health` (HEALTH | UNHEALTH),
 * and user `policyEnabled` (true | false).
 */
export function deriveUpsPanelModel(ups: UpsSnapshot | null | undefined): UpsPanelModel {
  const policyOffNotice =
    '关闭后将立即清除当前关机倒计时；后续再次断电也不会自动关机，直到重新开启保护。';

  if (!ups || !ups.available) {
    return {
      caseKind: 'unavailable',
      promotedToTop: false,
      tone: 'neutral',
      badgeLabel: '未检测到 UPS',
      headline: '未检测到 UPS 电源模块（system.ups）',
      description: '当前设备未连接或未上报 UCI system.ups 状态节点，自动断电保护处于待机状态。',
      policyOffNotice,
      supplyText: '未知',
      healthText: '未知',
      policyText: ups?.policyEnabled ? '已开启' : '未开启',
      countdownBar: null,
      toggleDisabled: true,
      toggleChecked: Boolean(ups?.policyEnabled),
    };
  }

  const stateUpper = (ups.state || '').toUpperCase();
  const healthUpper = (ups.health || '').toUpperCase();
  const isOnBattery = stateUpper === 'UPS';
  const isUnhealthy = healthUpper === 'UNHEALTH';
  const policyEnabled = Boolean(ups.policyEnabled);
  const shutdownAfterSec = ups.shutdownAfterSec || 300;
  const elapsedSec = ups.timer?.elapsedSec ?? 0;
  const remainingSec =
    ups.timer?.remainingSec ?? Math.max(0, shutdownAfterSec - elapsedSec);

  const supplyText = isOnBattery
    ? 'UPS 电池供电 (UPS)'
    : stateUpper === 'ADAPTER'
      ? '市电适配器 (ADAPTER)'
      : stateUpper || '未知';

  const healthText = isUnhealthy
    ? '异常 (UNHEALTH)'
    : healthUpper === 'HEALTH'
      ? '正常 (HEALTH)'
      : healthUpper || '正常';

  const policyText = policyEnabled
    ? `已开启（${shutdownAfterSec} 秒安全关机）`
    : '未开启（仅监控不关机）';

  // Case B: Battery power + Policy enabled -> Active countdown (crimson danger, top-promoted)
  if (isOnBattery && policyEnabled) {
    const countdownBar = deriveProgressBarModel({
      kind: 'ups-countdown',
      elapsedSec,
      shutdownAfterSec,
    });
    const healthSuffix = isUnhealthy ? ' · 检测到电池健康异常 (UNHEALTH)' : '';
    return {
      caseKind: 'case_b_ups_countdown',
      promotedToTop: true,
      tone: 'danger',
      badgeLabel: '断电倒计时运行中',
      headline: `市电已中断（UPS 电池供电中） · 预计 ${formatDurationMmSs(remainingSec)} 后安全关机${healthSuffix}`,
      description: `已连续使用 UPS 电池供电 ${elapsedSec} 秒，达到 ${shutdownAfterSec} 秒阈值后将二次核验 UCI 状态并执行系统安全关机。`,
      policyOffNotice,
      supplyText,
      healthText,
      policyText,
      countdownBar,
      toggleDisabled: false,
      toggleChecked: true,
    };
  }

  // Case A: Battery power + Policy disabled -> Warn (or Danger if also UNHEALTH), top-promoted, no fake countdown
  if (isOnBattery && !policyEnabled) {
    const tone = isUnhealthy ? 'danger' : 'warn';
    const healthNote = isUnhealthy ? '（同时检测到 UPS 硬件健康异常 UNHEALTH）' : '';
    return {
      caseKind: 'case_a_ups_no_policy',
      promotedToTop: true,
      tone,
      badgeLabel: 'UPS 电池供电中',
      headline: `市电已中断（UPS 电池供电中） · 自动关机保护未开启${healthNote}`,
      description:
        '当前仅监控供电状态，不会触发自动关机；开启右侧自动关机保护开关后，将立即按连续电池供电 300 秒阈值启动安全关机保护。',
      policyOffNotice,
      supplyText,
      healthText,
      policyText,
      countdownBar: null,
      toggleDisabled: false,
      toggleChecked: false,
    };
  }

  // Case C: Adapter power + Hardware UNHEALTH -> Danger alert, top-promoted, explicitly notes AC power is active
  if (isUnhealthy) {
    return {
      caseKind: 'case_c_adapter_unhealth',
      promotedToTop: true,
      tone: 'danger',
      badgeLabel: 'UPS 硬件健康告警',
      headline: '检测到 UPS 电源健康异常 (UNHEALTH) · 当前仍为适配器供电',
      description:
        '当前由市电适配器正常供电，未触发自动关机倒计时；请检查 UPS 电池健康状态、老化告警或数据通信连接。',
      policyOffNotice,
      supplyText,
      healthText,
      policyText,
      countdownBar: null,
      toggleDisabled: false,
      toggleChecked: policyEnabled,
    };
  }

  // Normal state: Adapter power + Healthy -> Below the 6-card overview grid
  return {
    caseKind: 'normal_adapter',
    promotedToTop: false,
    tone: 'ok',
    badgeLabel: '市电供电正常',
    headline: '当前供电：适配器（市电） · 电源健康：正常',
    description: policyEnabled
      ? `自动关机保护已就绪：当市电中断且连续由 UPS 电池供电满 ${shutdownAfterSec} 秒时，系统将自动安全关机。`
      : '当前已关闭自动关机保护：市电中断时仅显示供电告警，不会自动执行关机。',
    policyOffNotice,
    supplyText,
    healthText,
    policyText,
    countdownBar: null,
    toggleDisabled: false,
    toggleChecked: policyEnabled,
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

export function deriveDrivesHeaderLabel(
  cachedAtMs: number | null | undefined,
  ttlSec = 300,
): string {
  const mins = Math.max(1, Math.round(ttlSec / 60));
  if (!cachedAtMs) {
    return `SMART 缓存待读取（${mins} 分钟缓存）`;
  }
  return `SMART 上次读取 ${formatWallClockTime(cachedAtMs, false)}（${mins} 分钟缓存）`;
}

export function deriveDockerHeaderLabel(
  cachedAtMs: number | null | undefined,
  statsTtlSec = 10,
): string {
  const secs = Math.max(1, Math.round(statsTtlSec));
  if (!cachedAtMs) {
    return `资源统计待读取（${secs} 秒缓存）`;
  }
  return `资源统计上次读取 ${formatWallClockTime(cachedAtMs, true)}（${secs} 秒缓存）`;
}

export function deriveSmartDriveModel(drive: SmartDriveItem): SmartDriveViewModel {
  const capacityText = formatBytes(drive.capacityBytes);
  const serialText = drive.serial ? `SN: ${drive.serial}` : '序列号未上报';
  const mediaTypeText =
    drive.rotationRate === 0
      ? 'SSD 固态介质'
      : typeof drive.rotationRate === 'number' && drive.rotationRate > 0
        ? `${drive.rotationRate} RPM 机械盘`
        : '物理块设备';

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
  | 'storagePercent'
  | 'maxTempCelsius'
  | 'networkBps'
  | 'diskIoBps';

export interface HistoryPoint {
  at: number;
  cpuPercent: number | null;
  memoryPercent: number | null;
  storagePercent: number | null;
  maxTempCelsius: number | null;
  networkBps: number | null;
  diskIoBps: number | null;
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
    key: 'storagePercent',
    label: '存储池占用',
    shortLabel: '存储池',
    formatValue: (v) => (v === null || v === undefined ? '不可用' : `${Number(v).toFixed(1)}%`),
    isPercentage: true,
  },
  {
    key: 'maxTempCelsius',
    label: '最高温度',
    shortLabel: '温度',
    formatValue: (v) => (v === null || v === undefined ? '不可用' : `${Number(v).toFixed(1)}°C`),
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
  polylinePoints: string;
  areaPath: string;
  gridLines: ChartGridLine[];
  minValue: number | null;
  maxValue: number | null;
  latestPoint: PlottedHistoryPoint | null;
}

export function deriveChartGeometry(
  points: ReadonlyArray<HistoryPoint>,
  metricKey: HistoryMetricKey,
  width = 760,
  height = 240,
): ChartGeometry {
  const metric = getHistoryMetricMeta(metricKey);
  const padLeft = 56;
  const padRight = 20;
  const padTop = 20;
  const padBottom = 32;
  const plotW = Math.max(1, width - padLeft - padRight);
  const plotH = Math.max(1, height - padTop - padBottom);

  const valid = points
    .map((pt) => {
      const raw = pt[metricKey];
      return {
        at: pt.at,
        value:
          raw !== null && raw !== undefined && !Number.isNaN(Number(raw)) ? Number(raw) : null,
      };
    })
    .filter((item): item is { at: number; value: number } => item.value !== null);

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
      polylinePoints: '',
      areaPath: '',
      gridLines: [],
      minValue: null,
      maxValue: null,
      latestPoint: null,
    };
  }

  const rawMin = Math.min(...valid.map((v) => v.value));
  const rawMax = Math.max(...valid.map((v) => v.value));
  const minBound = metric.isPercentage ? 0 : Math.min(0, rawMin);
  const maxBound = metric.isPercentage
    ? 100
    : rawMax <= minBound
      ? minBound + 10
      : rawMax * 1.1;
  const span = Math.max(1e-6, maxBound - minBound);

  const plottedPoints: PlottedHistoryPoint[] = valid.map((item, idx) => {
    const ratioX = valid.length === 1 ? 0.5 : idx / (valid.length - 1);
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

  const polylinePoints = plottedPoints.map((pt) => `${pt.x},${pt.y}`).join(' ');
  const baselineY = Number((padTop + plotH).toFixed(1));
  const firstPt = plottedPoints[0];
  const lastPt = plottedPoints[plottedPoints.length - 1];
  const lineCommands = plottedPoints.map((pt) => `L ${pt.x} ${pt.y}`).join(' ');
  const areaPath =
    plottedPoints.length === 1
      ? `M ${padLeft} ${firstPt.y} L ${width - padRight} ${firstPt.y} L ${width - padRight} ${baselineY} L ${padLeft} ${baselineY} Z`
      : `M ${firstPt.x} ${baselineY} ${lineCommands} L ${lastPt.x} ${baselineY} Z`;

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
    polylinePoints,
    areaPath,
    gridLines,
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
