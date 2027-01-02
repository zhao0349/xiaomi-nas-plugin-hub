import { formatByteSize, type FormatByteSizeOptions } from '../../lib/byteFormat';
import {
  resolveTaskProgressPresentation,
  type TaskProgressStatus,
} from "../../lib/pluginWorkbenches";

// ============================================================================
// 6. Download Workbench Pure Logic (qbittorrent & motrix, UI_UX_DESIGN.md §7.3)
// ============================================================================

export type DownloadTaskFilter = 'all' | 'downloading' | 'completed' | 'stopped';

export const DOWNLOAD_FILTER_OPTIONS: readonly { value: DownloadTaskFilter; label: string }[] = [
  { value: 'all', label: '全部' },
  { value: 'downloading', label: '下载中' },
  { value: 'completed', label: '已完成' },
  { value: 'stopped', label: '已停止' },
] as const;

export interface DownloadTaskItem {
  id: string;
  name: string;
  sourceUri?: string;
  sizeText: string;
  downloadedBytes?: number;
  totalBytes?: number;
  downloadedSizeText?: string;
  downloadSpeedText: string;
  uploadSpeedText: string;
  etaText: string;
  errorMessage?: string;
  percent: number;
  serverConfirmedCompleted: boolean;
  status: TaskProgressStatus | 'queued';
  category: 'downloading' | 'completed' | 'stopped';
  engineStatus?: string;
  savePath: string;
  peersText: string;
}

type DownloadTaskBadgeTone = 'primary' | 'success' | 'warning' | 'danger' | 'neutral';

interface DownloadTaskCardModel {
  statusLabel: string;
  statusTone: DownloadTaskBadgeTone;
  percent: number;
  widthPercent: number;
  percentText: string;
  percentTone: 'primary' | 'success' | 'warning' | 'danger';
  isIndeterminateConfirm: boolean;
  sizeProgressText: string;
  errorReason: string | null;
  activityText: string;
  primaryToggleAction: 'pause' | 'resume' | null;
  primaryToggleLabel: '暂停' | '继续' | '重试' | null;
  sourceUri: string | null;
  canCopyLink: boolean;
}

const COMPACT_BYTE_FORMAT_OPTIONS: FormatByteSizeOptions = {
  units: ['B', 'KiB', 'MiB', 'GiB', 'TiB'],
  invalidFallback: '0 B',
  negativeHandling: 'clamp',
  roundInput: true,
  decimals: 1,
};

function isSeedingDownloadTask(
  task: DownloadTaskItem,
  providerId: 'qbittorrent' | 'motrix',
): boolean {
  if (providerId !== 'qbittorrent' || task.serverConfirmedCompleted !== true) {
    return false;
  }
  const eng = (task.engineStatus ?? '').trim().toLowerCase();
  if (['uploading', 'stalledup', 'forcedup', 'queuedup', 'seeding'].includes(eng)) {
    return true;
  }
  if ((task.etaText ?? '').includes('做种')) {
    return true;
  }
  const ul = (task.uploadSpeedText ?? '').trim();
  return Boolean(ul && ul !== '0 B/s' && ul !== '0B/s');
}

function isRedundantActivitySegment(segment: string): boolean {
  const s = segment.trim();
  if (!s) {
    return true;
  }
  if (/^\d+(?:\.\d+)?%$/.test(s)) {
    return true;
  }
  if (/^下载进行中(?:\s*\(\d+%\))?$/.test(s)) {
    return true;
  }
  if (/^(?:已暂停|已手动暂停|暂停中|下载中|传输中|已完成|已确认|等待传输速率)$/.test(s)) {
    return true;
  }
  return false;
}

function normalizeActivitySegment(segment: string): string {
  const s = segment.trim();
  if (s === '已完成落盘完整性校验' || s === '落盘校验一致') {
    return '已完成落盘校验';
  }
  return s;
}

export function resolveDownloadTaskCardModel(
  task: DownloadTaskItem,
  providerId: 'qbittorrent' | 'motrix',
): DownloadTaskCardModel {
  const clamped = Math.max(
    0,
    Math.min(100, Math.round(Number.isFinite(task.percent) ? task.percent : 0)),
  );
  const progress = resolveTaskProgressPresentation(
    clamped,
    task.serverConfirmedCompleted,
    task.status === 'queued' ? 'transferring' : task.status,
  );

  let statusLabel = '下载中';
  let statusTone: DownloadTaskBadgeTone = 'primary';
  if (task.status === 'error') {
    statusLabel = '异常';
    statusTone = 'danger';
  } else if (task.status === 'paused') {
    statusLabel = '暂停中';
    statusTone = 'warning';
  } else if (task.serverConfirmedCompleted === true) {
    statusLabel = isSeedingDownloadTask(task, providerId) ? '做种中' : '已完成';
    statusTone = 'success';
  } else if (progress.isIndeterminateConfirm || task.status === 'confirming') {
    statusLabel = '校验中';
    statusTone = 'primary';
  } else if (task.status === 'queued') {
    statusLabel = '队列中';
    statusTone = 'neutral';
  }

  const rawTotalText = (task.sizeText ?? '').trim();
  const totalText = rawTotalText && rawTotalText !== '--' ? rawTotalText : '待解析';
  const rawDlBytes = typeof task.downloadedBytes === 'number' && Number.isFinite(task.downloadedBytes)
    ? Math.max(0, task.downloadedBytes)
    : undefined;
  const rawTotalBytes = typeof task.totalBytes === 'number' && Number.isFinite(task.totalBytes)
    ? Math.max(0, task.totalBytes)
    : undefined;
  let downloadedText = (task.downloadedSizeText ?? '').trim();
  if (!downloadedText) {
    if (task.serverConfirmedCompleted === true && totalText !== '待解析') {
      downloadedText = totalText;
    } else if (rawDlBytes !== undefined && rawDlBytes > 0) {
      downloadedText = formatByteSize(rawDlBytes, COMPACT_BYTE_FORMAT_OPTIONS);
    } else if (rawTotalBytes !== undefined && rawTotalBytes > 0 && progress.percent > 0) {
      downloadedText = formatByteSize(
        Math.round((progress.percent / 100) * rawTotalBytes),
        COMPACT_BYTE_FORMAT_OPTIONS,
      );
    } else {
      downloadedText = '0 B';
    }
  }
  const resolvedTotalText =
    totalText === '待解析' && rawTotalBytes !== undefined && rawTotalBytes > 0
      ? formatByteSize(rawTotalBytes, COMPACT_BYTE_FORMAT_OPTIONS)
      : totalText;

  const sizeProgressText = `${downloadedText} / ${resolvedTotalText}`;

  let errorReason: string | null = null;
  if (task.status === 'error') {
    const explicitErr = (task.errorMessage ?? '').trim();
    const fallbackEta = (task.etaText ?? '').trim();
    if (explicitErr) {
      errorReason = explicitErr;
    } else if (fallbackEta && !isRedundantActivitySegment(fallbackEta)) {
      errorReason = normalizeActivitySegment(fallbackEta);
    } else {
      errorReason = '下载引擎异常';
    }
  }

  const rawParts = [task.etaText ?? '', task.peersText ?? '']
    .flatMap((chunk) => chunk.split('·'))
    .map((s) => s.trim())
    .filter((s) => !isRedundantActivitySegment(s))
    .map((s) => normalizeActivitySegment(s))
    .filter((s) => !errorReason || s !== errorReason);
  const uniqueParts: string[] = [];
  for (const part of rawParts) {
    if (!uniqueParts.includes(part)) {
      uniqueParts.push(part);
    }
  }

  let primaryToggleAction: 'pause' | 'resume' | null = null;
  let primaryToggleLabel: '暂停' | '继续' | '重试' | null = null;
  if (task.serverConfirmedCompleted !== true) {
    if (task.status === 'error') {
      primaryToggleAction = 'resume';
      primaryToggleLabel = '重试';
    } else if (task.category === 'stopped' || task.status === 'paused') {
      primaryToggleAction = 'resume';
      primaryToggleLabel = '继续';
    } else {
      primaryToggleAction = 'pause';
      primaryToggleLabel = '暂停';
    }
  }

  const cleanSource = (task.sourceUri ?? '').trim();
  const sourceUri = cleanSource.length > 0 ? cleanSource : null;

  return {
    statusLabel,
    statusTone,
    percent: progress.percent,
    widthPercent: progress.widthPercent,
    percentText: `${progress.percent}%`,
    percentTone: progress.tone,
    isIndeterminateConfirm: progress.isIndeterminateConfirm,
    sizeProgressText,
    errorReason,
    activityText: uniqueParts.join(' · '),
    primaryToggleAction,
    primaryToggleLabel,
    sourceUri,
    canCopyLink: Boolean(sourceUri),
  };
}

export const DOWNLOAD_TASK_POLL_INTERVAL_MS = 2800;

export function hasActiveDownloadTasks(tasks: readonly Pick<DownloadTaskItem, 'status'>[]): boolean {
  return tasks.some(
    (task) => task.status === 'transferring' || task.status === 'confirming' || task.status === 'queued',
  );
}

export function filterDownloadTasks(
  tasks: readonly DownloadTaskItem[],
  filter: DownloadTaskFilter,
): DownloadTaskItem[] {
  if (filter === 'all') {
    return [...tasks];
  }
  return tasks.filter((task) => task.category === filter);
}

export function stepSpeedLimitValue(
  currentValue: number,
  stepDelta: number,
  min = 1,
  max = 1000,
): number {
  const next = Math.round(currentValue + stepDelta);
  return Math.max(min, Math.min(max, next));
}

/**
 * Fault-tolerant URI component decoder that never throws URIError on malformed `%`
 * (such as `100%-complete.zip`) or truncated/invalid UTF-8 escape sequences (`%E0%A4%A`),
 * while still decoding valid percent-encoded UTF-8 sequences in the same string.
 */
function safeDecodeUriComponent(raw: string): string {
  if (!raw) {
    return '';
  }
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw.replace(/(?:%[0-9A-Fa-f]{2})+/g, (segment) => {
      try {
        return decodeURIComponent(segment);
      } catch {
        return segment;
      }
    });
  }
}

export function inferDownloadTaskName(rawInput: string, fallbackIndex = 1): string {
  const trimmed = rawInput.trim();
  if (!trimmed) {
    return `新建下载任务-${fallbackIndex}`;
  }

  if (trimmed.toLowerCase().startsWith('magnet:?')) {
    const queryPart = trimmed.slice(trimmed.indexOf('?') + 1);
    for (const pair of queryPart.split('&')) {
      const eqIdx = pair.indexOf('=');
      const key = (eqIdx >= 0 ? pair.slice(0, eqIdx) : pair).toLowerCase();
      if (key === 'dn') {
        const rawDn = eqIdx >= 0 ? pair.slice(eqIdx + 1) : '';
        const decodedDn = safeDecodeUriComponent(rawDn.replace(/\+/g, '%20')).trim();
        if (decodedDn) {
          return decodedDn;
        }
      }
    }
  }

  const withoutHashOrQuery = trimmed.split('#')[0].split('?')[0];
  const withoutScheme = withoutHashOrQuery.replace(/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\/[^/]*/, '');
  const segments = withoutScheme.split('/').filter(Boolean);
  const lastSegment = segments.pop() ?? '';
  const decodedSegment = safeDecodeUriComponent(lastSegment).trim();
  if (decodedSegment) {
    return decodedSegment;
  }

  return `新建下载任务-${fallbackIndex}`;
}

interface DownloadIdleIoHardeningStatus {
  profileVersion: string;
  applied: boolean;
  needsRedeploy: boolean;
  configSynced: boolean;
  containerHardened: boolean;
  summary: string;
}

interface DownloadManagedEngineInfo {
  providerId: 'qbittorrent' | 'motrix';
  containerName: string;
  defaultImage: string;
  recommendedImages: string[];
  loopbackBind: string;
  port: number;
  memoryLimit: string;
  pidsLimit: string;
  readOnlyRootFs: boolean;
  configDir: string;
  dataMountLogical: string;
  exists: boolean;
  running: boolean;
  status: string;
  image: string;
  ownershipVerified: boolean;
  canStart: boolean;
  canStop: boolean;
  canUninstall: boolean;
  metadataPresent: boolean;
  idleIoHardening: DownloadIdleIoHardeningStatus;
}

interface DownloadDiskSpaceStatus {
  probePath: string;
  freeBytes: number;
  totalBytes: number;
  freeMiB: number;
  minRequiredMiB: number;
  sufficient: boolean;
  available: boolean;
  error?: string;
}

interface DownloadBridgeNatPreflight {
  daemonIptablesFalse: boolean | null;
  ipForwardEnabled: boolean | null;
  docker0Cidr: string;
  masqueradeRuleActive: boolean;
  forwardPolicy: string;
  persistedEnabled: boolean;
  natNeeded: boolean;
  stateFilePath: string;
}

export interface DownloadManagedEngineSnapshot {
  providerId: 'qbittorrent' | 'motrix';
  dockerReady: boolean;
  dockerVersion: string;
  managedEngine: DownloadManagedEngineInfo;
  diskSpace: DownloadDiskSpaceStatus;
  bridgeNat: DownloadBridgeNatPreflight;
}

export function normalizeDownloadEngineStatusPayload(
  raw: unknown,
  fallbackProvider: 'qbittorrent' | 'motrix',
): DownloadManagedEngineSnapshot | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  const eng =
    obj.managedEngine && typeof obj.managedEngine === 'object'
      ? (obj.managedEngine as Record<string, unknown>)
      : null;
  if (!eng) {
    return null;
  }
  const disk =
    obj.diskSpace && typeof obj.diskSpace === 'object'
      ? (obj.diskSpace as Record<string, unknown>)
      : {};
  const nat =
    obj.bridgeNat && typeof obj.bridgeNat === 'object'
      ? (obj.bridgeNat as Record<string, unknown>)
      : {};
  const pid: 'qbittorrent' | 'motrix' =
    obj.providerId === 'motrix' || fallbackProvider === 'motrix' ? 'motrix' : 'qbittorrent';
  const defaultImage =
    pid === 'qbittorrent'
      ? 'lscr.io/linuxserver/qbittorrent:5.2.3_v2.0.14-ls474'
      : 'ghcr.io/agalwood/motrix-server:2.0.0-beta.40';
  const recImages = Array.isArray(eng.recommendedImages)
    ? eng.recommendedImages.map((x) => String(x)).filter(Boolean)
    : [defaultImage];
  const rawIdle =
    eng.idleIoHardening && typeof eng.idleIoHardening === 'object'
      ? (eng.idleIoHardening as Record<string, unknown>)
      : {};
  return {
    providerId: pid,
    dockerReady: Boolean(obj.dockerReady),
    dockerVersion: String(obj.dockerVersion ?? ''),
    managedEngine: {
      providerId: pid,
      containerName: String(eng.containerName ?? `xiaomi-hub-${pid}`),
      defaultImage: String(eng.defaultImage ?? defaultImage),
      recommendedImages: recImages.length > 0 ? recImages : [defaultImage],
      loopbackBind: String(
        eng.loopbackBind ?? (pid === 'qbittorrent' ? '127.0.0.1:18088:18088' : '127.0.0.1:8080:8080'),
      ),
      port: Number(eng.port ?? (pid === 'qbittorrent' ? 18088 : 8080)),
      memoryLimit: String(eng.memoryLimit ?? (pid === 'qbittorrent' ? '512m' : '384m')),
      pidsLimit: String(eng.pidsLimit ?? (pid === 'qbittorrent' ? '256' : '192')),
      readOnlyRootFs: Boolean(eng.readOnlyRootFs),
      configDir: String(eng.configDir ?? `/data/plugin/${pid}/engine-config`),
      dataMountLogical: String(eng.dataMountLogical ?? '/nas/pool0/u10001/data'),
      exists: Boolean(eng.exists),
      running: Boolean(eng.running),
      status: String(eng.status ?? 'not_installed'),
      image: String(eng.image ?? ''),
      ownershipVerified: Boolean(eng.ownershipVerified),
      canStart: Boolean(eng.canStart),
      canStop: Boolean(eng.canStop),
      canUninstall: Boolean(eng.canUninstall),
      metadataPresent: Boolean(eng.metadataPresent),
      idleIoHardening: {
        profileVersion: String(rawIdle.profileVersion ?? 'v1'),
        applied: Boolean(rawIdle.applied),
        needsRedeploy: Boolean(rawIdle.needsRedeploy),
        configSynced: Boolean(rawIdle.configSynced),
        containerHardened: Boolean(rawIdle.containerHardened),
        summary: String(rawIdle.summary ?? ''),
      },
    },
    diskSpace: {
      probePath: String(disk.probePath ?? '/data'),
      freeBytes: Number(disk.freeBytes ?? 0),
      totalBytes: Number(disk.totalBytes ?? 0),
      freeMiB: Number(disk.freeMiB ?? 0),
      minRequiredMiB: Number(disk.minRequiredMiB ?? 768),
      sufficient: Boolean(disk.sufficient),
      available: Boolean(disk.available),
      error: disk.error ? String(disk.error) : undefined,
    },
    bridgeNat: {
      daemonIptablesFalse:
        typeof nat.daemonIptablesFalse === 'boolean' ? nat.daemonIptablesFalse : null,
      ipForwardEnabled:
        typeof nat.ipForwardEnabled === 'boolean' ? nat.ipForwardEnabled : null,
      docker0Cidr: String(nat.docker0Cidr ?? ''),
      masqueradeRuleActive: Boolean(nat.masqueradeRuleActive),
      forwardPolicy: String(nat.forwardPolicy ?? 'unknown'),
      persistedEnabled: Boolean(nat.persistedEnabled),
      natNeeded: Boolean(nat.natNeeded),
      stateFilePath: String(nat.stateFilePath ?? '/data/plugin/xiaomi-docker-bridge-nat.json'),
    },
  };
}

interface DownloadDeleteModalModel {
  isCompleted: boolean;
  title: string;
  description: string;
  checkboxLabel: string;
  checkboxHint: string;
  defaultDeleteWithFiles: boolean;
  confirmLabel: string;
}

export function resolveDownloadDeleteModalModel(
  task: Pick<DownloadTaskItem, 'name' | 'status' | 'serverConfirmedCompleted'>,
): DownloadDeleteModalModel {
  const isCompleted = Boolean(task.serverConfirmedCompleted) || task.status === 'completed';
  if (!isCompleted) {
    return {
      isCompleted: false,
      title: '删除下载任务',
      description: `将从下载引擎和任务队列移除「${task.name}」。`,
      checkboxLabel: '同时删除未完成的临时文件',
      checkboxHint: '仅清理当前任务产生的未完成文件与临时分片，不会影响原有文件或其他活动任务。',
      defaultDeleteWithFiles: true,
      confirmLabel: '确认删除',
    };
  }
  return {
    isCompleted: true,
    title: '删除下载记录',
    description: `将从任务列表移除「${task.name}」。`,
    checkboxLabel: '同时删除已下载的文件',
    checkboxHint: '勾选后将一并删除本次任务校验记录中的已下载文件，不会影响原有文件或其他活动任务。',
    defaultDeleteWithFiles: false,
    confirmLabel: '确认删除',
  };
}

export function formatDownloadDeleteNotice(
  task: Pick<DownloadTaskItem, 'name' | 'status' | 'serverConfirmedCompleted'>,
  options: {
    deleteWithFiles: boolean;
    deferredEngineCancel?: boolean;
    deferredFileCleanup?: boolean;
    fileCleanupSkipped?: boolean;
    unverifiedFilesKept?: number;
  },
): string {
  const isCompleted = Boolean(task.serverConfirmedCompleted) || task.status === 'completed';
  if (!options.deleteWithFiles) {
    return isCompleted
      ? `已从任务列表移除「${task.name}」（保留已下载文件）。`
      : `已从下载队列移除「${task.name}」（保留未完成的临时文件）。`;
  }
  if (options.fileCleanupSkipped) {
    return `已从任务列表移除「${task.name}」。本次未清理文件。`;
  }
  if (options.deferredFileCleanup || options.deferredEngineCancel) {
    const files = isCompleted ? '已下载文件' : '临时文件';
    return `已从任务列表移除「${task.name}」。后台将尝试清理可确认属于该任务的${files}。`;
  }
  if (options.unverifiedFilesKept && options.unverifiedFilesKept > 0) {
    return `已移除「${task.name}」。有 ${options.unverifiedFilesKept} 个文件无法核实，已保留。`;
  }
  return isCompleted
    ? `已移除「${task.name}」并删除已下载文件。`
    : `已移除「${task.name}」并清理未完成的临时文件。`;
}

export interface DownloadOrphanTaskItem {
  engineTaskId: string;
  name: string;
  status: string;
  type: string;
  totalBytes: number;
  downloadedBytes: number;
  downloadSpeed: number;
  infoHash: string;
}

export function normalizeDownloadOrphanTasks(raw: unknown): DownloadOrphanTaskItem[] {
  if (!Array.isArray(raw)) {
    return [];
  }
  const items: DownloadOrphanTaskItem[] = [];
  for (const row of raw) {
    if (!row || typeof row !== 'object') {
      continue;
    }
    const r = row as Record<string, unknown>;
    const engineTaskId = typeof r.engineTaskId === 'string' ? r.engineTaskId.trim() : '';
    if (!engineTaskId) {
      continue;
    }
    const rawName = typeof r.name === 'string' ? r.name.trim() : '';
    items.push({
      engineTaskId,
      name: rawName || engineTaskId,
      status: typeof r.status === 'string' && r.status.trim() ? r.status.trim() : 'unknown',
      type: typeof r.type === 'string' ? r.type.trim() : '',
      totalBytes: Number.isFinite(Number(r.totalBytes)) ? Math.max(0, Number(r.totalBytes)) : 0,
      downloadedBytes: Number.isFinite(Number(r.downloadedBytes))
        ? Math.max(0, Number(r.downloadedBytes))
        : 0,
      downloadSpeed: Number.isFinite(Number(r.downloadSpeed))
        ? Math.max(0, Number(r.downloadSpeed))
        : 0,
      infoHash: typeof r.infoHash === 'string' ? r.infoHash.trim().toLowerCase() : '',
    });
  }
  return items;
}

export function formatDownloadOrphanSummary(orphans: readonly DownloadOrphanTaskItem[]): string {
  const names = orphans.slice(0, 2).map((item) => `「${item.name}」`);
  if (orphans.length > 2) {
    return `${names.join('、')} 等 ${orphans.length} 项`;
  }
  return names.join('、');
}

export function formatDownloadOrphanClearNotice(result: {
  clearedCount?: number;
  cleanedFilesCount?: number;
  tempCleanupSkipped?: boolean;
}): string {
  const clearedCount = Math.max(0, Number(result.clearedCount ?? 0) || 0);
  const cleanedFilesCount = Math.max(0, Number(result.cleanedFilesCount ?? 0) || 0);
  if (clearedCount <= 0) {
    return '未在下载引擎中检测到残留任务。';
  }
  if (result.tempCleanupSkipped) {
    return `已从下载引擎清除 ${clearedCount} 个残留任务；因当前存储池未就绪或存在解析中的活动任务，已保留磁盘临时文件。`;
  }
  if (cleanedFilesCount > 0) {
    return `已从下载引擎清除 ${clearedCount} 个残留任务，并清理 ${cleanedFilesCount} 个未完成临时文件。`;
  }
  return `已从下载引擎清除 ${clearedCount} 个残留任务。`;
}

export function isDownloadEngineHealthy(
  snapshot: DownloadManagedEngineSnapshot | null,
  hasActiveOp: boolean = false,
): boolean {
  if (!snapshot || hasActiveOp) {
    return false;
  }
  return (
    snapshot.managedEngine.running &&
    snapshot.diskSpace.sufficient &&
    !snapshot.managedEngine.idleIoHardening.needsRedeploy &&
    snapshot.managedEngine.status !== 'external_conflict'
  );
}

export function resolveDownloadEngineHeaderText(
  engineSnapshot: DownloadManagedEngineSnapshot | null,
  engineError: string | null,
): string {
  const hasEngineError = Boolean(engineError?.trim());
  if (!engineSnapshot) {
    return hasEngineError
      ? '受管下载引擎 · 探测失败'
      : '受管下载引擎 · 正在探测本地容器与网络环境';
  }
  let statusSummary: string;
  if (engineSnapshot.managedEngine.status === 'external_conflict') {
    statusSummary = `检测到外部同名容器 ${engineSnapshot.managedEngine.containerName}（已拒绝接管）`;
  } else if (engineSnapshot.managedEngine.running) {
    statusSummary = `运行中（${engineSnapshot.managedEngine.loopbackBind}）`;
  } else if (engineSnapshot.managedEngine.exists) {
    statusSummary = `已安装但已停止（${engineSnapshot.managedEngine.containerName}）`;
  } else {
    statusSummary = '尚未部署受管容器';
  }
  if (hasEngineError) {
    return `受管下载引擎 · 本次探测失败；上次状态：${statusSummary}`;
  }
  return `受管下载引擎 · ${statusSummary}`;
}

export interface DownloadEngineBarPresentation {
  badge: {
    label: string;
    tone: 'hg-pill-ok' | 'hg-pill-warn' | 'hg-pill-danger' | 'hg-pill-neutral';
  };
  title: string;
  meta: string;
}

export function resolveDownloadEngineBarPresentation(
  engineSnapshot: DownloadManagedEngineSnapshot | null,
  engineError: string | null,
  loadingStatus: boolean,
): DownloadEngineBarPresentation {
  const hasEngineError = Boolean(engineError?.trim());
  if (!engineSnapshot) {
    if (hasEngineError) {
      return {
        badge: { label: '探测失败', tone: 'hg-pill-danger' },
        title: '受管下载引擎 · 状态探测失败',
        meta: '',
      };
    }
    return loadingStatus
      ? {
          badge: { label: '探测中', tone: 'hg-pill-neutral' },
          title: '受管下载引擎',
          meta: '正在探测本地容器与网络环境',
        }
      : {
          badge: { label: '未探测', tone: 'hg-pill-neutral' },
          title: '受管下载引擎',
          meta: '尚未探测本地容器与网络环境',
        };
  }

  const baseBadge: DownloadEngineBarPresentation['badge'] =
    engineSnapshot.managedEngine.status === 'external_conflict'
      ? { label: '命名冲突', tone: 'hg-pill-danger' }
      : !engineSnapshot.diskSpace.sufficient
        ? { label: '空间不足', tone: 'hg-pill-warn' }
        : engineSnapshot.managedEngine.running
          ? engineSnapshot.managedEngine.idleIoHardening.needsRedeploy
            ? { label: '待重新部署', tone: 'hg-pill-warn' }
            : { label: '● 运行中', tone: 'hg-pill-ok' }
          : engineSnapshot.managedEngine.exists
            ? { label: '已停止', tone: 'hg-pill-warn' }
            : { label: '未部署', tone: 'hg-pill-warn' };

  const baseMeta =
    engineSnapshot.managedEngine.status === 'external_conflict'
      ? `外部同名容器 ${engineSnapshot.managedEngine.containerName}（已拒绝接管）`
      : engineSnapshot.managedEngine.running
        ? engineSnapshot.managedEngine.loopbackBind
        : engineSnapshot.managedEngine.exists
          ? engineSnapshot.managedEngine.containerName
          : '尚未部署受管容器';

  if (hasEngineError) {
    const cleanLabel = baseBadge.label.replace(/^●\s*/, '');
    return {
      badge: {
        label: `上次：${cleanLabel}`,
        tone: baseBadge.tone === 'hg-pill-danger' ? 'hg-pill-danger' : 'hg-pill-warn',
      },
      title: '受管下载引擎 · 本次探测失败',
      meta: baseMeta ? `上次状态：${baseMeta}` : '',
    };
  }

  return {
    badge: baseBadge,
    title: '受管下载引擎',
    meta: baseMeta,
  };
}

export function resolveDownloadSummaryError(
  loadError: string | null,
  engineError: string | null,
): string | null {
  const taskErr = loadError?.trim() || null;
  const engErr = engineError?.trim() || null;
  if (taskErr && engErr) {
    return taskErr === engErr ? taskErr : `${taskErr}；${engErr}`;
  }
  return taskErr ?? engErr;
}

export function formatDownloadLoadError(
  prefix: string,
  detail: string | null | undefined,
  suffix: string,
): string {
  const cleaned = typeof detail === 'string' ? detail.trim().replace(/[。.]$/, '') : '';
  return cleaned ? `${prefix}（${cleaned}），${suffix}` : `${prefix}，${suffix}`;
}
