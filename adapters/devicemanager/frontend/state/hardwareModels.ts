import {
  deriveProgressBarModel,
  type ProgressBarModel,
} from '../../../../frontend/src/lib/progressBarState';
import { formatBytes, formatWallClockTime } from './pollingAndFormat';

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
