export interface AutoUpdateConfig {
  autoUpdateHub: boolean;
  autoUpdatePlugins: boolean;
  includeThirdPartySources: boolean;
}

export interface AutoUpdateIdleProfile {
  learning: boolean;
  sampleHours: number;
  requiredSampleHours: number;
  windowHours: number[];
  windowLabel: string;
  currentlyIdle: boolean;
  idleReason: string;
}

export interface AutoUpdatePausedTarget {
  targetKey: string;
  targetName: string;
  version: string;
  reason: string;
  pausedAt: number | null;
}

export type AutoUpdateHistoryStatus = 'succeeded' | 'failed' | 'skipped' | 'deferred';

export interface AutoUpdateHistoryItem {
  timestamp: number;
  targetType: 'hub' | 'plugin';
  targetId: string;
  targetName: string;
  fromVersion: string;
  toVersion: string;
  status: AutoUpdateHistoryStatus;
  reason: string;
}

export interface AutoUpdateStatusPayload {
  config: AutoUpdateConfig;
  idleProfile: AutoUpdateIdleProfile;
  lastCheckAt: number | null;
  nextCheckAt: number | null;
  summary: {
    text: string;
    lastOutcome: AutoUpdateHistoryItem | null;
  };
  pausedTargets: AutoUpdatePausedTarget[];
  history: AutoUpdateHistoryItem[];
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function normalizePausedTarget(raw: unknown): AutoUpdatePausedTarget | null {
  if (!isPlainObject(raw) || typeof raw.targetKey !== 'string') {
    return null;
  }
  const targetKey = raw.targetKey.trim();
  if (!targetKey) {
    return null;
  }
  const targetName =
    typeof raw.targetName === 'string' && raw.targetName.trim() ? raw.targetName.trim() : targetKey;
  return {
    targetKey,
    targetName,
    version: typeof raw.version === 'string' ? raw.version : '',
    reason: typeof raw.reason === 'string' ? raw.reason : '',
    pausedAt: typeof raw.pausedAt === 'number' && Number.isFinite(raw.pausedAt) ? raw.pausedAt : null,
  };
}

function normalizeHistoryItem(raw: unknown): AutoUpdateHistoryItem | null {
  if (!isPlainObject(raw) || typeof raw.status !== 'string') {
    return null;
  }
  const status = raw.status.trim();
  if (!status) {
    return null;
  }
  const targetId = typeof raw.targetId === 'string' ? raw.targetId.trim() : '';
  const targetName =
    typeof raw.targetName === 'string' && raw.targetName.trim() ? raw.targetName.trim() : targetId;
  if (!targetName) {
    return null;
  }
  return {
    timestamp: typeof raw.timestamp === 'number' && Number.isFinite(raw.timestamp) ? raw.timestamp : 0,
    targetType: raw.targetType === 'hub' ? 'hub' : 'plugin',
    targetId,
    targetName,
    fromVersion: typeof raw.fromVersion === 'string' ? raw.fromVersion : '',
    toVersion: typeof raw.toVersion === 'string' ? raw.toVersion : '',
    status: status as AutoUpdateHistoryStatus,
    reason: typeof raw.reason === 'string' ? raw.reason : '',
  };
}

export function extractAutoUpdateStatusPayload(raw: unknown): AutoUpdateStatusPayload | null {
  if (!isPlainObject(raw)) {
    return null;
  }
  const { config, idleProfile, lastCheckAt, nextCheckAt, summary, pausedTargets, history } = raw;
  if (
    !isPlainObject(config) ||
    typeof config.autoUpdateHub !== 'boolean' ||
    typeof config.autoUpdatePlugins !== 'boolean' ||
    typeof config.includeThirdPartySources !== 'boolean' ||
    !isPlainObject(idleProfile) ||
    typeof idleProfile.learning !== 'boolean' ||
    typeof idleProfile.sampleHours !== 'number' ||
    !Number.isFinite(idleProfile.sampleHours) ||
    typeof idleProfile.requiredSampleHours !== 'number' ||
    !Number.isFinite(idleProfile.requiredSampleHours) ||
    !Array.isArray(idleProfile.windowHours) ||
    !idleProfile.windowHours.every((h) => typeof h === 'number' && Number.isFinite(h)) ||
    typeof idleProfile.windowLabel !== 'string' ||
    typeof idleProfile.currentlyIdle !== 'boolean' ||
    typeof idleProfile.idleReason !== 'string' ||
    !isPlainObject(summary) ||
    typeof summary.text !== 'string' ||
    (summary.lastOutcome !== null && summary.lastOutcome !== undefined && !isPlainObject(summary.lastOutcome)) ||
    !Array.isArray(pausedTargets) ||
    !Array.isArray(history)
  ) {
    return null;
  }
  return {
    config: {
      autoUpdateHub: config.autoUpdateHub,
      autoUpdatePlugins: config.autoUpdatePlugins,
      includeThirdPartySources: config.includeThirdPartySources,
    },
    idleProfile: {
      learning: idleProfile.learning,
      sampleHours: idleProfile.sampleHours,
      requiredSampleHours: idleProfile.requiredSampleHours,
      windowHours: [...idleProfile.windowHours],
      windowLabel: idleProfile.windowLabel,
      currentlyIdle: idleProfile.currentlyIdle,
      idleReason: idleProfile.idleReason,
    },
    lastCheckAt: typeof lastCheckAt === 'number' && Number.isFinite(lastCheckAt) ? lastCheckAt : null,
    nextCheckAt: typeof nextCheckAt === 'number' && Number.isFinite(nextCheckAt) ? nextCheckAt : null,
    summary: {
      text: summary.text,
      lastOutcome:
        summary.lastOutcome === null || summary.lastOutcome === undefined
          ? null
          : normalizeHistoryItem(summary.lastOutcome),
    },
    pausedTargets: pausedTargets
      .map(normalizePausedTarget)
      .filter((item): item is AutoUpdatePausedTarget => item !== null),
    history: history
      .map(normalizeHistoryItem)
      .filter((item): item is AutoUpdateHistoryItem => item !== null),
  };
}

export function formatAutoUpdateTimestamp(epochSec: number | null | undefined): string {
  if (typeof epochSec !== 'number' || !Number.isFinite(epochSec) || epochSec <= 0) {
    return '暂无记录';
  }
  const date = new Date(epochSec * 1000);
  const yyyy = date.getFullYear();
  const mm = String(date.getMonth() + 1).padStart(2, '0');
  const dd = String(date.getDate()).padStart(2, '0');
  const hh = String(date.getHours()).padStart(2, '0');
  const mi = String(date.getMinutes()).padStart(2, '0');
  return `${yyyy}-${mm}-${dd} ${hh}:${mi}`;
}

export function formatVersionTransition(fromVersion: string, toVersion: string): string {
  if (fromVersion && toVersion && fromVersion !== toVersion) {
    return `${fromVersion} → ${toVersion}`;
  }
  return toVersion || fromVersion || '--';
}

export function autoUpdateHistoryStatusMeta(status: AutoUpdateHistoryStatus | string): {
  label: string;
  tone: 'success' | 'danger' | 'neutral' | 'info';
} {
  switch (status) {
    case 'succeeded':
      return { label: '已更新', tone: 'success' };
    case 'failed':
      return { label: '失败', tone: 'danger' };
    case 'skipped':
      return { label: '已跳过', tone: 'neutral' };
    case 'deferred':
      return { label: '已推迟', tone: 'info' };
    default:
      return { label: '已记录', tone: 'neutral' };
  }
}

export function formatAutoUpdateSummary(status: AutoUpdateStatusPayload | null): {
  idleHint: string;
  outcomeHint: string;
} {
  if (!status) {
    return { idleHint: '', outcomeHint: '' };
  }
  const { config, idleProfile, pausedTargets, summary } = status;
  const enabled = config.autoUpdateHub || config.autoUpdatePlugins;
  const idleHint = idleProfile.learning
    ? `偏好空闲时段 ${idleProfile.windowLabel}（正在学习使用习惯，已采样 ${idleProfile.sampleHours}/${idleProfile.requiredSampleHours} 小时）`
    : `已识别偏好空闲时段 ${idleProfile.windowLabel}${idleProfile.currentlyIdle ? ' · 当前系统空闲' : ''}`;

  if (!enabled) {
    return {
      idleHint,
      outcomeHint: '自动更新开关均处于关闭状态',
    };
  }
  if (pausedTargets.length > 0) {
    const first = pausedTargets[0];
    return {
      idleHint,
      outcomeHint: `${first.targetName} ${first.version} 已暂停自动重试（可展开查看或手动更新）`,
    };
  }
  const last = summary.lastOutcome;
  if (last) {
    const meta = autoUpdateHistoryStatusMeta(last.status);
    return {
      idleHint,
      outcomeHint: `最近记录：${last.targetName} ${formatVersionTransition(last.fromVersion, last.toVersion)} · ${meta.label}`,
    };
  }
  return {
    idleHint,
    outcomeHint: '已启用智能空闲自动更新，到达空闲窗口后检查并安装可用更新',
  };
}
