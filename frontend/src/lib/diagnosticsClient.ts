import type { NasDownloadBridgeCapabilities } from './nasDownload';

export const DEFAULT_DIAGNOSTICS_WINDOW_MINUTES = 60;
export const DIAGNOSTICS_WINDOW_OPTIONS = [15, 60, 180, 1440, 0] as const;
export const DIAGNOSTICS_PREPARE_DOWNLOAD_ENDPOINT = 'api/diagnostics/prepare-download';

export interface DiagnosticsSectionStatus {
  host?: string;
  preflight?: string;
  hub?: string;
  plugins?: string;
  logs?: string;
  [key: string]: string | undefined;
}

export interface DiagnosticsServiceStatus {
  unit: string | null;
  loadState: string | null;
  activeState: string;
  subState: string | null;
  result: string | null;
  execMainStatus: number | null;
  nRestarts: number | null;
  memoryCurrentBytes: number | null;
  allowed?: boolean;
}

export interface DiagnosticsUnixSocket {
  path: string;
  present: boolean;
  mode: string | null;
  group: string | null;
  /** 实际连接该 Socket 的代理身份；旧版快照缺省视为 www-data。 */
  proxyUser?: 'www-data' | 'root';
  proxyAccessible: boolean;
}

export interface DiagnosticsHealthz {
  status: string;
  reachable: boolean | null;
  httpStatus: number | null;
  latencyMs: number | null;
  deferUpdate: boolean | null;
  deferReason: string | null;
  error: string | null;
}

export interface DiagnosticsMarketSource {
  id: string;
  name: string;
  url: string;
  fingerprint: string | null;
  enabled: boolean;
  cachePresent: boolean;
  cacheVerified: boolean;
  cachedGeneratedAt: number | null;
  cachedPackageCount: number | null;
  githubMirrors?: string[];
}

export interface DiagnosticsOperationSummary {
  operationId: string;
  kind: string;
  target: string;
  operationStatus: string;
  stage: string;
  errorCode: string | null;
  error: string | null;
  errorStatus: number | null;
  startedAtMs: number | null;
  updatedAtMs: number | null;
  finishedAtMs: number | null;
}

export interface DiagnosticsAutoUpdatePausedTarget {
  targetKey: string;
  targetName: string;
  version: string;
  count: number;
  errorCode: string | null;
  reason: string | null;
  pausedAt: number | null;
}

export interface DiagnosticsAutoUpdateHistoryEntry {
  timestamp: number | null;
  targetType: string;
  targetId: string;
  targetName: string;
  fromVersion: string;
  toVersion: string;
  status: string;
  reason: string | null;
}

export interface DiagnosticsAutoUpdateSummary {
  autoUpdateHub: boolean;
  autoUpdatePlugins: boolean;
  includeThirdPartySources: boolean;
  learning: boolean;
  sampleHours: number;
  lastCheckAt: number | null;
  nextCheckAt: number | null;
  pausedCount: number;
  pausedTargets: DiagnosticsAutoUpdatePausedTarget[];
  historyCount: number;
  recentHistory: DiagnosticsAutoUpdateHistoryEntry[];
}

export interface DiagnosticsPluginSummary {
  id: string;
  name: string;
  status: string;
  managed: boolean;
  catalogVersion: string | null;
  installedVersion: string | null;
  sourceId?: string | null;
  sourceName?: string | null;
  signatureStatus?: string | null;
  signerFingerprint?: string | null;
  installedAt?: number | null;
  dataVersion?: number | null;
  minDataVersion?: number | null;
  storedDataVersion?: number | null;
  nativeProjected: boolean;
  nativeProjectionKey: string | null;
  service: string | null;
  serviceStatus: DiagnosticsServiceStatus | null;
  filesPresence?: {
    serviceUnit?: boolean;
    nginxConf?: boolean;
  } | null;
  unixSocket?: DiagnosticsUnixSocket | null;
  healthz?: DiagnosticsHealthz | null;
}

export interface DiagnosticsDiskUsage {
  totalBytes: number;
  freeBytes: number;
}

export interface DiagnosticsHostSummary {
  architecture?: string;
  kernel?: string;
  pythonVersion?: string;
  isolatedRoot?: boolean;
  osRelease?: Record<string, string>;
  uptimeSec?: number;
  loadAvg?: { '1m': number; '5m': number; '15m': number };
  memory?: { totalBytes?: number; availableBytes?: number };
  tmpDisk?: DiagnosticsDiskUsage;
  runDisk?: DiagnosticsDiskUsage;
  dataDisk?: DiagnosticsDiskUsage;
  pool0Mounted?: boolean;
  pool0FsType?: string;
  [key: string]: unknown;
}

export interface DiagnosticsPreflightCheck {
  id: string;
  status: string;
  summary: string;
}

export interface DiagnosticsPreflightSummary {
  ok: boolean;
  error?: string;
  summary?: Record<string, number>;
  checks?: DiagnosticsPreflightCheck[];
  [key: string]: unknown;
}

export interface DiagnosticsHubSummary {
  version?: string;
  trustAnchor?: {
    present: boolean;
    valid: boolean;
    sha256: string | null;
    error: string | null;
  };
  nativeProjectionsStatus?: string;
  nativeProjectionKeys?: string[];
  filesPresence?: Record<string, boolean>;
  developerMode?: {
    state: string;
    enabled: boolean;
    enabledAtMs: number | null;
    expiresAtMs: number | null;
  };
  update?: {
    status: string;
    latestVersion: string | null;
    message: string | null;
  };
  autoUpdate?: DiagnosticsAutoUpdateSummary;
  marketSources?: DiagnosticsMarketSource[];
  recentOperations?: DiagnosticsOperationSummary[];
  unixSocket?: DiagnosticsUnixSocket;
  healthz?: DiagnosticsHealthz;
  services?: Record<string, DiagnosticsServiceStatus>;
  dependencyServices?: Record<string, DiagnosticsServiceStatus>;
  [key: string]: unknown;
}

export interface DiagnosticsPluginsSummary {
  catalogAvailable?: boolean;
  catalogErrorCode?: string;
  officialAppCount?: number;
  installedCount?: number;
  unhealthyCount?: number;
  packages?: DiagnosticsPluginSummary[];
  [key: string]: unknown;
}

export interface DiagnosticsReport {
  scope?: never;
  schemaVersion: number;
  generatedAt: string;
  reviewNotice: string;
  options: {
    includeLogs: boolean;
    windowMinutes: number;
    fullLogs?: boolean;
    maxBytes: number;
  };
  truncated: boolean;
  truncationReasons: string[];
  sectionStatus: DiagnosticsSectionStatus;
  host: DiagnosticsHostSummary;
  preflight: DiagnosticsPreflightSummary;
  hub: DiagnosticsHubSummary;
  plugins: DiagnosticsPluginsSummary;
  logs: {
    enabled: boolean;
    windowMinutes: number;
    unitsQueried: string[];
    entries: Array<{
      timestamp?: string;
      unit?: string;
      priority?: string;
      message?: string;
    }>;
    persistentFilesRead?: string[];
    persistentEntries?: Array<{
      timestamp?: string;
      service?: string;
      level?: string;
      priority?: string;
      file?: string;
      message?: string;
    }>;
    persistentOmittedFiles?: Array<{ file: string; reason: string }>;
    droppedUnsafeCount: number;
    omittedUnits: Array<{ unit: string; reason: string }>;
  };
}

export type PluginDiagnosticsReport = Omit<DiagnosticsReport, 'scope' | 'host' | 'preflight' | 'hub' | 'plugins'> & {
  scope: { pluginId: string };
  hub: { version: string };
  plugins: { packages: Pick<DiagnosticsPluginSummary, 'id' | 'managed' | 'installedVersion' | 'service' | 'serviceStatus' | 'status'>[] };
};

export interface DiagnosticsApiResponse {
  ok?: boolean;
  filename?: string;
  downloadBridge?: NasDownloadBridgeCapabilities;
  diagnostics?: DiagnosticsReport | PluginDiagnosticsReport;
  error?: string;
  errorCode?: string;
}

export interface DiagnosticsSnapshot {
  filename: string;
  downloadBridge?: NasDownloadBridgeCapabilities;
  report: DiagnosticsReport | PluginDiagnosticsReport;
  text: string;
  bytes: number;
}

export type DiagnosticsScope = 'overview' | 'all' | 'plugins';
export type DiagnosticsLogLevel = 'all' | 'debug' | 'info' | 'warning' | 'error' | 'critical' | 'unknown';
export interface DiagnosticsExportOptions {
  scope: DiagnosticsScope;
  pluginIds: string[];
  windowMinutes: number;
}
export interface DiagnosticsViewFilters {
  page: number;
  cursorHistory: string[];
  level: DiagnosticsLogLevel;
  keyword: string;
  source: string;
  from: string;
  to: string;
}
export type DiagnosticsQuery = DiagnosticsExportOptions & DiagnosticsViewFilters;
export const DEFAULT_VIEW_FILTERS: DiagnosticsViewFilters = {
  page: 1, cursorHistory: [], level: 'all', keyword: '', source: '', from: '', to: '',
};
export function newDiagnosticsQuery(pluginId?: string): DiagnosticsQuery {
  return {
    ...DEFAULT_VIEW_FILTERS,
    scope: pluginId ? 'plugins' : 'overview',
    pluginIds: pluginId ? [pluginId] : [],
    windowMinutes: DEFAULT_DIAGNOSTICS_WINDOW_MINUTES,
  };
}
// Export deliberately does not consume any viewing filter.
export function diagnosticsExportOptions(query: DiagnosticsQuery): DiagnosticsExportOptions {
  return { scope: query.scope, pluginIds: query.scope === 'plugins' ? query.pluginIds : [], windowMinutes: query.windowMinutes };
}
export function buildScopedDiagnosticsEndpoint(query: DiagnosticsQuery, download = false): string {
  const selection = diagnosticsExportOptions(query);
  const params = new URLSearchParams({ scope: selection.scope, windowMinutes: String(selection.windowMinutes) });
  if (selection.scope === 'plugins') params.set('pluginIds', selection.pluginIds.join(','));
  if (!download) {
    params.set('page', String(query.page));
    const cursor = query.cursorHistory[query.cursorHistory.length - 1];
    if (cursor) params.set('cursor', cursor);
    if (query.level !== 'all') params.set('level', query.level);
    if (query.source) params.set('source', query.source);
    if (query.keyword.trim()) params.set('keyword', query.keyword.trim());
    if (query.from) params.set('from', query.from);
    if (query.to) params.set('to', query.to);
  }
  return `api/diagnostics${download ? '/download' : ''}?${params.toString()}`;
}

export interface DiagnosticsLogEntry {
  timestamp?: string;
  source: string;
  level?: string;
  priority?: string;
  message?: string;
  truncated?: boolean;
}
export type ScopedDiagnosticsReport = Omit<DiagnosticsReport, 'scope' | 'host' | 'preflight' | 'hub' | 'plugins' | 'logs'> & {
  scope: { kind: DiagnosticsScope; pluginIds: string[] };
  host?: DiagnosticsHostSummary;
  preflight?: DiagnosticsPreflightSummary;
  hub: Partial<DiagnosticsHubSummary>;
  plugins: {
    packages?: Array<Partial<DiagnosticsPluginSummary> & Pick<DiagnosticsPluginSummary, 'id'>>;
    [key: string]: unknown;
  };
  logs: Omit<DiagnosticsReport['logs'], 'entries' | 'unitsQueried'> & {
    entries: DiagnosticsLogEntry[];
    sources?: Array<{ id: string; label: string }>;
    truncatedRecordCount?: number;
    unknownTimestampCount?: number;
    unitsQueried?: string[];
  };
  pagination?: { page: number; pageSize: number; totalEntries: number; hasMore: boolean; nextCursor?: string | null };
};
export interface ScopedDiagnosticsSnapshot extends Omit<DiagnosticsSnapshot, 'report'> {
  report: ScopedDiagnosticsReport;
  query: DiagnosticsQuery;
}
export interface ScopedDiagnosticsApiResponse extends Omit<DiagnosticsApiResponse, 'diagnostics'> {
  diagnostics?: ScopedDiagnosticsReport;
}
export function serializeScopedDiagnosticsSnapshot(report: ScopedDiagnosticsReport, expected: DiagnosticsQuery,
  filename?: string, downloadBridge?: NasDownloadBridgeCapabilities): ScopedDiagnosticsSnapshot {
  const selection = diagnosticsExportOptions(expected);
  const ids = report.scope?.pluginIds;
  if (report.scope?.kind !== selection.scope || !Array.isArray(ids)
      || [...ids].sort().join(',') !== [...selection.pluginIds].sort().join(',')
      || report.options.windowMinutes !== selection.windowMinutes) {
    throw new Error('诊断报告的范围与请求不一致。请刷新 Hub 后重试。');
  }
  const text = `${JSON.stringify(report, null, 2)}\n`;
  return { report, query: { ...expected, pluginIds: [...expected.pluginIds] }, text,
    filename: filename?.endsWith('.zip') ? filename : 'xiaomi-nas-plugin-hub-diagnostics.zip',
    bytes: new TextEncoder().encode(text).length, downloadBridge };
}

export type LoggingLevel = 'DEBUG' | 'INFO' | 'WARNING' | 'ERROR' | 'CRITICAL';
export interface LogSettings { level: LoggingLevel; maxFileMiB: number }
export interface LogSettingsResponse {
  settings: LogSettings;
  defaults: LogSettings;
  limits: { minFileMiB: number; maxFileMiB: number };
}

export interface DiagnosticsHighlightItem {
  category: string;
  tone: 'danger' | 'warn';
  title: string;
  detail: string;
}

export interface DiagnosticsSummaryView {
  overallTone: 'ok' | 'warn' | 'danger';
  issueCount: number;
  hubVersion: string;
  hubUpdateStatus: string;
  hubUpdateLatestVersion: string | null;
  developerModeEnabled: boolean;
  hostArch: string;
  hostUptimeText: string | null;
  memorySummaryText: string | null;
  dataDiskFreeText: string | null;
  tmpDiskFreeText: string | null;
  pool0Mounted: boolean | null;
  enabledSourceCount: number;
  installedPluginCount: number;
  totalPluginCount: number;
  unhealthyPluginCount: number;
  highlights: DiagnosticsHighlightItem[];
}

function diagnosticsQuery(includeLogs: boolean, windowMinutes: number, pluginId?: string): string {
  const clamped = Math.max(5, Math.min(180, Math.round(windowMinutes)));
  const query = new URLSearchParams({ includeLogs: includeLogs ? '1' : '0' });
  if (clamped !== DEFAULT_DIAGNOSTICS_WINDOW_MINUTES) query.set('windowMinutes', String(clamped));
  if (pluginId !== undefined) query.set('pluginId', pluginId);
  return query.toString();
}

export function buildDiagnosticsEndpoint(
  includeLogs: boolean, windowMinutes = DEFAULT_DIAGNOSTICS_WINDOW_MINUTES, pluginId?: string,
): string {
  return `api/diagnostics?${diagnosticsQuery(includeLogs, windowMinutes, pluginId)}`;
}

export function buildDiagnosticsDownloadEndpoint(
  includeLogs: boolean, windowMinutes = DEFAULT_DIAGNOSTICS_WINDOW_MINUTES, pluginId?: string,
): string {
  return `api/diagnostics/download?${diagnosticsQuery(includeLogs, windowMinutes, pluginId)}`;
}

export function serializeDiagnosticsSnapshot(
  report: DiagnosticsReport | PluginDiagnosticsReport,
  filename?: string,
  downloadBridge?: NasDownloadBridgeCapabilities,
  expectedPluginId?: string,
): DiagnosticsSnapshot {
  if (report.scope?.pluginId !== expectedPluginId) {
    throw new Error('诊断报告的范围与请求不一致，未展示或导出。请刷新 Hub 后重试。');
  }
  const text = `${JSON.stringify(report, null, 2)}\n`;
  const bytes = new TextEncoder().encode(text).length;
  const resolvedFilename =
    filename && filename.trim()
      ? filename.trim()
      : 'xiaomi-nas-plugin-hub-diagnostics-snapshot.json';
  return {
    filename: resolvedFilename,
    ...(downloadBridge ? { downloadBridge } : {}),
    report,
    text,
    bytes,
  };
}

export function formatDiagnosticsBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) {
    return '0 B';
  }
  if (bytes === 0) {
    return '0 B';
  }
  if (bytes < 1024) {
    return `${Math.round(bytes)} B`;
  }
  if (bytes < 1024 * 1024) {
    return `${(bytes / 1024).toFixed(1)} KiB`;
  }
  if (bytes < 1024 * 1024 * 1024) {
    return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`;
  }
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GiB`;
}

export function formatUptimeDuration(seconds?: number | null): string | null {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds < 0) {
    return null;
  }
  const totalMin = Math.floor(seconds / 60);
  if (totalMin < 60) {
    return `${Math.max(1, totalMin)} 分钟`;
  }
  const totalHours = Math.floor(totalMin / 60);
  const remMin = totalMin % 60;
  if (totalHours < 24) {
    return remMin > 0 ? `${totalHours} 小时 ${remMin} 分钟` : `${totalHours} 小时`;
  }
  const days = Math.floor(totalHours / 24);
  const remHours = totalHours % 24;
  return remHours > 0 ? `${days} 天 ${remHours} 小时` : `${days} 天`;
}

function collectServiceIssue(
  label: string,
  svc: DiagnosticsServiceStatus | null | undefined,
  highlights: DiagnosticsHighlightItem[],
  optionalUnit: boolean = false,
): void {
  if (!svc || !svc.unit) {
    return;
  }
  if (svc.allowed === false) {
    highlights.push({
      category: '服务越界',
      tone: 'danger',
      title: `${label} (${svc.unit})`,
      detail: '服务名不在受管白名单内，已拒绝采集',
    });
    return;
  }
  if (optionalUnit && svc.loadState === 'not-found') {
    return;
  }
  const active = svc.activeState || 'unknown';
  if (active === 'unknown') {
    return;
  }
  if (active !== 'active') {
    const parts = [active];
    if (svc.subState) parts.push(svc.subState);
    if (svc.result && svc.result !== 'success') parts.push(`result=${svc.result}`);
    if (typeof svc.execMainStatus === 'number' && svc.execMainStatus !== 0) {
      parts.push(`exit=${svc.execMainStatus}`);
    }
    if (typeof svc.nRestarts === 'number' && svc.nRestarts > 0) {
      parts.push(`restarts=${svc.nRestarts}`);
    }
    highlights.push({
      category: '服务异常',
      tone: 'danger',
      title: `${label} (${svc.unit})`,
      detail: parts.join(' · '),
    });
  } else if (typeof svc.nRestarts === 'number' && svc.nRestarts >= 3) {
    highlights.push({
      category: '频繁重启',
      tone: 'warn',
      title: `${label} (${svc.unit})`,
      detail: `当前已恢复 active，但累计重启 ${svc.nRestarts} 次`,
    });
  }
}

function collectSocketHealthIssue(
  label: string,
  sock: DiagnosticsUnixSocket | null | undefined,
  hz: DiagnosticsHealthz | null | undefined,
  highlights: DiagnosticsHighlightItem[],
): void {
  if (sock && sock.present && !sock.proxyAccessible) {
    highlights.push({
      category: 'Socket 权限',
      tone: 'warn',
      title: `${label} (${sock.path})`,
      detail: `mode=${sock.mode ?? '?'} group=${sock.group ?? '?'}，${sock.proxyUser ?? 'www-data'} 代理可能无法访问`,
    });
  }
  if (!hz) {
    return;
  }
  if (hz.reachable === false || hz.status === 'unhealthy' || hz.status === 'error' || hz.status === 'socket_missing') {
    const parts = [hz.status];
    if (typeof hz.httpStatus === 'number') parts.push(`HTTP ${hz.httpStatus}`);
    if (hz.error) parts.push(hz.error);
    highlights.push({
      category: '探活异常',
      tone: 'danger',
      title: label,
      detail: parts.join(' · '),
    });
  }
}

function operationTimeMs(op: DiagnosticsOperationSummary): number | null {
  const value = op.startedAtMs ?? op.updatedAtMs ?? op.finishedAtMs;
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

/** 同类任务、同一目标在失败之后已有成功记录时，旧的失败不再作为当前告警。 */
function isOperationSuperseded(op: DiagnosticsOperationSummary, operations: DiagnosticsOperationSummary[]): boolean {
  const failedAt = operationTimeMs(op);
  if (failedAt === null || !op.kind || !op.target) {
    return false;
  }
  return operations.some((other) => {
    if (other === op || other.operationStatus !== 'succeeded' || other.kind !== op.kind || other.target !== op.target) {
      return false;
    }
    const succeededAt = operationTimeMs(other);
    return succeededAt !== null && succeededAt > failedAt;
  });
}

export function summarizeDiagnosticsReport(report: DiagnosticsReport): DiagnosticsSummaryView {
  const highlights: DiagnosticsHighlightItem[] = [];
  const hub = report.hub || {};
  const host = report.host || {};
  const plugins = report.plugins || {};
  const pkgs = Array.isArray(plugins.packages) ? plugins.packages : [];

  const hubServices = hub.services || {};
  collectServiceIssue('Hub 主服务', hubServices.hub, highlights);
  if (hubServices.restore && hubServices.restore.activeState !== 'unknown' && hubServices.restore.activeState !== 'active') {
    collectServiceIssue('开机恢复服务', hubServices.restore, highlights);
  }
  if (hubServices.update && hubServices.update.activeState === 'failed') {
    collectServiceIssue('Hub 自更新任务', hubServices.update, highlights);
  }

  const depServices = hub.dependencyServices || {};
  collectServiceIssue('Nginx 网关', depServices.nginx, highlights);
  collectServiceIssue('Docker 引擎', depServices.docker, highlights, true);
  collectServiceIssue('Cron 守护进程', depServices.crond, highlights);

  collectSocketHealthIssue('Hub Unix Socket', hub.unixSocket, hub.healthz, highlights);

  let unhealthyPlugins = 0;
  for (const pkg of pkgs) {
    if (!pkg.managed) {
      continue;
    }
    const before = highlights.length;
    collectServiceIssue(pkg.name || pkg.id, pkg.serviceStatus, highlights);
    collectSocketHealthIssue(pkg.name || pkg.id, pkg.unixSocket, pkg.healthz, highlights);
    if (highlights.slice(before).some((item) => item.tone === 'danger')) {
      unhealthyPlugins += 1;
    }
  }

  if (Array.isArray(hub.recentOperations)) {
    const operations = hub.recentOperations;
    for (const op of operations) {
      if ((op.operationStatus === 'failed' || op.operationStatus === 'interrupted') && !isOperationSuperseded(op, operations)) {
        const tone = op.operationStatus === 'failed' ? 'danger' : 'warn';
        const parts = [op.operationStatus];
        if (op.errorCode) parts.push(op.errorCode);
        if (op.error) parts.push(op.error);
        highlights.push({
          category: op.operationStatus === 'failed' ? '任务失败' : '任务中断',
          tone,
          title: `${op.kind || 'operation'} · ${op.target || op.operationId}`,
          detail: parts.join(' · '),
        });
      }
    }
  }

  if (hub.autoUpdate && Array.isArray(hub.autoUpdate.pausedTargets)) {
    for (const paused of hub.autoUpdate.pausedTargets) {
      highlights.push({
        category: '自动更新熔断',
        tone: 'warn',
        title: `${paused.targetName || paused.targetKey}${paused.version ? ` v${paused.version}` : ''}`,
        detail: paused.reason || paused.errorCode || '已暂停自动推送',
      });
    }
  }

  if (Array.isArray(report.preflight?.checks)) {
    for (const chk of report.preflight.checks) {
      if (chk.status === 'fail' || chk.status === 'warn') {
        highlights.push({
          category: chk.status === 'fail' ? '预检失败' : '预检提醒',
          tone: chk.status === 'fail' ? 'danger' : 'warn',
          title: chk.id,
          detail: chk.summary,
        });
      }
    }
  }

  if (report.hub?.update?.status === 'failed') {
    highlights.push({
      category: 'Hub 更新失败',
      tone: 'danger',
      title: hub.update?.latestVersion ? `Hub v${hub.update.latestVersion}` : 'Hub 更新',
      detail: hub.update?.message || '自更新失败',
    });
  }

  const hasDanger = highlights.some((item) => item.tone === 'danger');
  const hasDegradedSection = Object.values(report.sectionStatus || {}).some((st) => st === 'degraded');
  const hasWarn = highlights.some((item) => item.tone === 'warn') || report.truncated || hasDegradedSection;
  const overallTone: 'ok' | 'warn' | 'danger' = hasDanger ? 'danger' : hasWarn ? 'warn' : 'ok';

  const memTotal = host.memory?.totalBytes;
  const memAvail = host.memory?.availableBytes;
  const memorySummaryText =
    typeof memAvail === 'number' && typeof memTotal === 'number'
      ? `可用 ${formatDiagnosticsBytes(memAvail)} / ${formatDiagnosticsBytes(memTotal)}`
      : null;

  const installedPluginCount =
    typeof plugins.installedCount === 'number'
      ? plugins.installedCount
      : pkgs.filter((p) => p.managed).length;
  const effectiveUnhealthyCount =
    typeof plugins.unhealthyCount === 'number' ? Math.max(plugins.unhealthyCount, unhealthyPlugins) : unhealthyPlugins;

  const marketSources = Array.isArray(hub.marketSources) ? hub.marketSources : [];

  return {
    overallTone,
    issueCount: highlights.length,
    hubVersion: typeof hub.version === 'string' && hub.version ? hub.version : '未知',
    hubUpdateStatus: typeof hub.update?.status === 'string' ? hub.update.status : 'idle',
    hubUpdateLatestVersion: hub.update?.latestVersion ?? null,
    developerModeEnabled: hub.developerMode?.enabled === true,
    hostArch: typeof host.architecture === 'string' ? host.architecture : 'unknown',
    hostUptimeText: formatUptimeDuration(host.uptimeSec),
    memorySummaryText,
    dataDiskFreeText: host.dataDisk ? `${formatDiagnosticsBytes(host.dataDisk.freeBytes)} 可用` : null,
    tmpDiskFreeText: host.tmpDisk ? `${formatDiagnosticsBytes(host.tmpDisk.freeBytes)} 可用` : null,
    pool0Mounted: typeof host.pool0Mounted === 'boolean' ? host.pool0Mounted : null,
    enabledSourceCount: marketSources.filter((s) => s.enabled !== false).length,
    installedPluginCount,
    totalPluginCount: pkgs.length,
    unhealthyPluginCount: effectiveUnhealthyCount,
    highlights,
  };
}
