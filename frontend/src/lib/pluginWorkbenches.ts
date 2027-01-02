import type { AdaptivePickerOption } from './pickerState';
import type { TaskProgressStatus } from './taskProgressState';

export type StandaloneWorkbenchPluginId =
  | 'songloft'
  | 'nvr'
  | 'dockerctl'
  | 'pcbackup'
  | 'webdav'
  | 'qbittorrent'
  | 'motrix'
  | '115sync'
  | 'aliyundrivesync'
  | 'micloudbackup';

export const STANDALONE_WORKBENCH_PLUGIN_IDS: readonly StandaloneWorkbenchPluginId[] = [
  'songloft',
  'nvr',
  'dockerctl',
  'pcbackup',
  'webdav',
  'qbittorrent',
  'motrix',
  '115sync',
  'aliyundrivesync',
  'micloudbackup',
] as const;

// ============================================================================
// 3. WebDAV Task Form & Nested Folder Browser State (UI_UX_DESIGN.md §3.3)
// ============================================================================

export type WebdavDirection = 'upload' | 'download';
export type WebdavSchedule = 'manual' | '15m' | '1h' | '6h' | '24h';

export interface WebdavConnection {
  id: string;
  provider?: WebdavProvider;
  name: string;
  url: string;
  username: string;
  hasPassword?: boolean;
  directories: string[];
}

export type WebdavProvider = 'webdav' | 'openlist' | 'onedrive' | 'drive' | 'pikpak' | 'huaweidrive';

export const WEBDAV_SCHEDULE_OPTIONS: readonly AdaptivePickerOption<WebdavSchedule>[] = [
  { value: 'manual', label: '仅手动' },
  { value: '15m', label: '每 15 分钟' },
  { value: '1h', label: '每 1 小时' },
  { value: '6h', label: '每 6 小时' },
  { value: '24h', label: '每 24 小时' },
] as const;

export interface WebdavTaskFormState {
  name: string;
  direction: WebdavDirection;
  connectionId: string;
  nasPath: string;
  remotePath: string;
  remotePlaceholder: string;
  schedule: WebdavSchedule;
}

export interface WebdavRouteSummary {
  directionLabel: string;
  source: string;
  destination: string;
  isComplete: boolean;
}

export function createInitialWebdavTaskForm(
  connections: readonly WebdavConnection[] = [],
): WebdavTaskFormState {
  const firstConn = connections[0];
  return {
    name: '',
    direction: 'upload',
    connectionId: firstConn ? firstConn.id : '',
    nasPath: '',
    remotePath: '',
    remotePlaceholder: firstConn ? `请选择${firstConn.name}中的目录` : '请选择远程目录',
    schedule: '6h',
  };
}

export function setWebdavDirection(
  state: WebdavTaskFormState,
  direction: WebdavDirection,
): WebdavTaskFormState {
  if (state.direction === direction) {
    return state;
  }
  return {
    ...state,
    direction,
  };
}

export function setWebdavConnection(
  state: WebdavTaskFormState,
  connectionId: string,
  connections: readonly WebdavConnection[],
): WebdavTaskFormState {
  if (state.connectionId === connectionId) {
    return state;
  }
  const targetConn = connections.find((item) => item.id === connectionId);
  const connName = targetConn ? targetConn.name : '远程连接';
  return {
    ...state,
    connectionId,
    remotePath: '',
    remotePlaceholder: `请选择${connName}中的目录`,
  };
}

export function setWebdavDirectoryPath(
  state: WebdavTaskFormState,
  target: 'nas' | 'remote',
  selectedPath: string,
): WebdavTaskFormState {
  if (!selectedPath.trim()) {
    return state;
  }
  if (target === 'nas') {
    return {
      ...state,
      nasPath: selectedPath,
    };
  }
  return {
    ...state,
    remotePath: selectedPath,
  };
}

export function computeWebdavRouteSummary(
  state: WebdavTaskFormState,
  connections: readonly WebdavConnection[],
): WebdavRouteSummary {
  const conn = connections.find((item) => item.id === state.connectionId);
  const nasEndpoint = state.nasPath.trim() ? `NAS (${state.nasPath})` : '待选择';
  const remoteEndpoint =
    state.remotePath.trim() && conn ? `${conn.name} (${state.remotePath})` : '待选择';

  if (state.direction === 'upload') {
    return {
      directionLabel: 'NAS → 远程 · 上传',
      source: nasEndpoint,
      destination: remoteEndpoint,
      isComplete: nasEndpoint !== '待选择' && remoteEndpoint !== '待选择',
    };
  }

  return {
    directionLabel: '远程 → NAS · 下载',
    source: remoteEndpoint,
    destination: nasEndpoint,
    isComplete: nasEndpoint !== '待选择' && remoteEndpoint !== '待选择',
  };
}

export function canSaveWebdavTask(state: WebdavTaskFormState): boolean {
  return Boolean(
    state.name.trim() &&
      state.connectionId.trim() &&
      state.nasPath.trim() &&
      state.remotePath.trim(),
  );
}

export function extractWebdavUrlOrigin(rawUrl: string): string | null {
  const trimmed = (rawUrl ?? '').trim();
  if (!trimmed) {
    return null;
  }
  try {
    const parsed = new URL(trimmed);
    const scheme = parsed.protocol.replace(/:$/, '').toLowerCase();
    if (scheme !== 'http' && scheme !== 'https') {
      return null;
    }
    const host = parsed.hostname.replace(/^\[|\]$/g, '').toLowerCase().replace(/\.+$/, '');
    if (!host) {
      return null;
    }
    let port = scheme === 'https' ? 443 : 80;
    if (parsed.port) {
      const portNum = Number(parsed.port);
      if (!Number.isInteger(portNum) || portNum < 1 || portNum > 65535) {
        return null;
      }
      port = portNum;
    }
    return `${scheme}://${host}:${port}`;
  } catch {
    return null;
  }
}

export interface WebdavEditPasswordPolicy {
  originChanged: boolean;
  usernameChanged: boolean;
  requiresPasswordReentry: boolean;
  canKeepExistingPassword: boolean;
  hintText: string;
}

export function resolveWebdavEditPasswordPolicy(
  original: { url: string; username: string; hasPassword?: boolean } | null,
  draft: { url: string; username: string },
): WebdavEditPasswordPolicy {
  if (!original) {
    return {
      originChanged: false,
      usernameChanged: false,
      requiresPasswordReentry: false,
      canKeepExistingPassword: false,
      hintText: '如需认证请填写访问密码或应用专用口令，匿名节点可留空。',
    };
  }
  const oldOrigin = extractWebdavUrlOrigin(original.url);
  const newOrigin = extractWebdavUrlOrigin(draft.url);
  const originChanged = Boolean(oldOrigin && newOrigin && oldOrigin !== newOrigin);
  const usernameChanged = (original.username ?? '').trim() !== (draft.username ?? '').trim();
  const hadSecret = Boolean(original.hasPassword);
  const newUser = (draft.username ?? '').trim();
  const requiresPasswordReentry = originChanged
    ? Boolean(hadSecret || newUser)
    : usernameChanged
      ? Boolean(hadSecret)
      : false;
  const canKeepExistingPassword = !originChanged && !usernameChanged && hadSecret;

  let hintText = '当前连接未保存密码，如需认证请填写新密码，留空保持无密码。';
  if (requiresPasswordReentry) {
    hintText = '变更服务地址或用户名后须重新输入密码（禁止跨站点或跨账号复用已保存凭据）。';
  } else if (canKeepExistingPassword) {
    hintText = '留空保持当前已保存密码不变，填写则更新密码。';
  } else if (originChanged) {
    hintText = '当前连接未保存密码且未填写用户名，留空将保持无密码连接。';
  }

  return {
    originChanged,
    usernameChanged,
    requiresPasswordReentry,
    canKeepExistingPassword,
    hintText,
  };
}

// ============================================================================
// ============================================================================
// 4. Shared Host Privilege / Root Approval Primitives (Hub + Docker)
// ============================================================================

export type DockerHostPrivilegeState = 'DISABLED' | 'PENDING' | 'ENABLED';

export type DockerHostPrivilegeChallengeKind = 'request' | 'revoke';

export const HOST_PRIVILEGE_REQUEST_COUNTDOWN_SEC = 3;
export const HOST_PRIVILEGE_REVOKE_COUNTDOWN_SEC = 1;
export const HOST_PRIVILEGE_PENDING_CALIBRATION_INTERVAL_MS = 30_000;
export const HOST_PRIVILEGE_PENDING_FOCUS_COOLDOWN_MS = 3_000;

export type DockerComposeDigestTrustSource =
  | 'official_trusted'
  | 'host_privileged_user_sha256'
  | 'host_privileged_recorded_sha256'
  | 'untrusted';

export interface DockerHostPrivilegeStatus {
  state: DockerHostPrivilegeState;
  enabled: boolean;
  pendingCode: string;
  pendingExpiresAtMs: number | null;
  pendingRemainingSec: number;
  enabledAtMs: number | null;
  expiresAtMs: number | null;
  enabledVia: 'ssh_approve' | null;
  updatedAtMs: number;
  sshApproveCommand: string;
  sshRequestCommand: string;
  sshRevokeCommand: string;
}

export interface DockerHostPrivilegeChallenge {
  kind: DockerHostPrivilegeChallengeKind;
  challengeId: string;
  nonce: string;
  issuedAtMs: number;
  expiresAtMs: number;
  ttlSec: number;
  minDelaySec: number;
}

export interface DockerHostPrivilegeChallengeTriplet {
  challengeId: string;
  nonce: string;
  issuedAtMs: number;
}

export interface DockerHostPrivilegeFinding {
  category: string;
  title: string;
  summary: string;
  items: string[];
  highRisk: boolean;
}

export interface DockerHostPrivilegeConfirmPayload {
  actionKind: 'compose_up' | 'compose_pull' | 'compose_engine_install';
  message: string;
  warning: string;
  findings: DockerHostPrivilegeFinding[];
  stackName?: string;
  sourceMode?: 'official' | 'custom';
  url?: string;
  requestedSha256?: string;
  actualSha256?: string;
  digestTrustSource?: DockerComposeDigestTrustSource;
}

export function needsNewComposeDigestConfirmation(
  challenge: DockerHostPrivilegeConfirmPayload, confirmedSha: string | undefined,
): boolean {
  return challenge.actionKind === 'compose_engine_install' && challenge.sourceMode === 'custom' &&
    challenge.digestTrustSource === 'host_privileged_recorded_sha256' &&
    Boolean(confirmedSha && challenge.actualSha256 && confirmedSha !== challenge.actualSha256);
}

function normalizeOptionalFiniteNumber(raw: unknown): number | null {
  if (raw === null || raw === undefined) {
    return null;
  }
  const num = Number(raw);
  return Number.isFinite(num) ? num : null;
}

export function normalizeDigestTrustSource(raw: unknown): DockerComposeDigestTrustSource | null {
  const val = typeof raw === 'string' ? raw.trim() : '';
  if (
    val === 'official_trusted' ||
    val === 'host_privileged_user_sha256' ||
    val === 'host_privileged_recorded_sha256' ||
    val === 'untrusted'
  ) {
    return val;
  }
  return null;
}

export function normalizeDockerHostPrivilegePayload(
  raw: unknown,
): DockerHostPrivilegeStatus | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  const rawState = String(obj.state ?? 'DISABLED').trim().toUpperCase();
  const state: DockerHostPrivilegeState =
    rawState === 'ENABLED' ? 'ENABLED' : rawState === 'PENDING' ? 'PENDING' : 'DISABLED';
  const pendingRem = Number(obj.pendingRemainingSec ?? 0);
  const updatedAtMs = Number(obj.updatedAtMs ?? 0);
  const viaRaw = typeof obj.enabledVia === 'string' ? obj.enabledVia.trim() : '';
  return {
    state,
    enabled: state === 'ENABLED' && obj.enabled !== false,
    pendingCode: state === 'PENDING' && typeof obj.pendingCode === 'string' ? obj.pendingCode : '',
    pendingExpiresAtMs:
      state === 'PENDING' ? normalizeOptionalFiniteNumber(obj.pendingExpiresAtMs) : null,
    pendingRemainingSec:
      state === 'PENDING' && Number.isFinite(pendingRem) && pendingRem > 0
        ? Math.floor(pendingRem)
        : 0,
    enabledAtMs: state === 'ENABLED' ? normalizeOptionalFiniteNumber(obj.enabledAtMs) : null,
    expiresAtMs: state === 'ENABLED' ? normalizeOptionalFiniteNumber(obj.expiresAtMs) : null,
    enabledVia: state === 'ENABLED' && viaRaw === 'ssh_approve' ? 'ssh_approve' : null,
    updatedAtMs: Number.isFinite(updatedAtMs) ? updatedAtMs : 0,
    sshApproveCommand:
      typeof obj.sshApproveCommand === 'string' && obj.sshApproveCommand.trim()
        ? obj.sshApproveCommand
        : 'python3 /data/plugin/dockerctl/current/server.py host-privilege approve --code <CODE>',
    sshRequestCommand:
      typeof obj.sshRequestCommand === 'string' && obj.sshRequestCommand.trim()
        ? obj.sshRequestCommand
        : 'python3 /data/plugin/dockerctl/current/server.py host-privilege request',
    sshRevokeCommand:
      typeof obj.sshRevokeCommand === 'string' && obj.sshRevokeCommand.trim()
        ? obj.sshRevokeCommand
        : 'python3 /data/plugin/dockerctl/current/server.py host-privilege revoke',
  };
}

export function normalizeDockerHostPrivilegeChallenge(
  raw: unknown,
  expectedKind: DockerHostPrivilegeChallengeKind,
): DockerHostPrivilegeChallenge | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  const kindRaw = typeof obj.kind === 'string' ? obj.kind.trim() : '';
  if (kindRaw !== expectedKind) {
    return null;
  }
  const challengeId = typeof obj.challengeId === 'string' ? obj.challengeId.trim() : '';
  const nonce = typeof obj.nonce === 'string' ? obj.nonce.trim() : '';
  const issuedAtMs =
    typeof obj.issuedAtMs === 'number' && Number.isFinite(obj.issuedAtMs) ? obj.issuedAtMs : null;
  const expiresAtMs =
    typeof obj.expiresAtMs === 'number' && Number.isFinite(obj.expiresAtMs) ? obj.expiresAtMs : null;
  const ttlSec =
    typeof obj.ttlSec === 'number' && Number.isFinite(obj.ttlSec) ? obj.ttlSec : null;
  const minDelaySec =
    typeof obj.minDelaySec === 'number' && Number.isFinite(obj.minDelaySec)
      ? obj.minDelaySec
      : null;

  if (
    !challengeId ||
    !nonce ||
    issuedAtMs === null ||
    expiresAtMs === null ||
    expiresAtMs < issuedAtMs ||
    ttlSec === null ||
    ttlSec <= 0 ||
    minDelaySec === null ||
    minDelaySec < 0
  ) {
    return null;
  }

  return {
    kind: expectedKind,
    challengeId,
    nonce,
    issuedAtMs,
    expiresAtMs,
    ttlSec,
    minDelaySec,
  };
}

export function buildHostPrivilegeChallengeTriplet(
  challenge: DockerHostPrivilegeChallenge,
): DockerHostPrivilegeChallengeTriplet {
  return {
    challengeId: challenge.challengeId,
    nonce: challenge.nonce,
    issuedAtMs: challenge.issuedAtMs,
  };
}

export function isHostPrivilegeStateConflict(errorCode: string | null | undefined): boolean {
  return (
    errorCode === 'HOST_PRIVILEGE_ALREADY_PENDING' ||
    errorCode === 'HOST_PRIVILEGE_ALREADY_ENABLED' ||
    errorCode === 'HOST_PRIVILEGE_NOT_ENABLED' ||
    errorCode === 'HOST_PRIVILEGE_ENABLED_REQUIRES_REVOKE'
  );
}

export function isHostPrivilegeChallengeInvalidatedError(
  errorCode: string | null | undefined,
): boolean {
  return (
    errorCode === 'HOST_PRIVILEGE_CHALLENGE_INVALID' ||
    errorCode === 'HOST_PRIVILEGE_CHALLENGE_EXPIRED' ||
    isHostPrivilegeStateConflict(errorCode)
  );
}

export function computeChallengeRemainingSec(nowMs: number, targetMs: number): number {
  if (!Number.isFinite(nowMs) || !Number.isFinite(targetMs) || targetMs <= nowMs) {
    return 0;
  }
  return Math.max(0, Math.ceil((targetMs - nowMs) / 1000));
}

export function computeHostPrivilegePendingDeadlineMs(
  status: Pick<DockerHostPrivilegeStatus, 'state' | 'pendingRemainingSec'> | null | undefined,
  receivedAtMs: number,
): number | null {
  if (
    !status ||
    status.state !== 'PENDING' ||
    !Number.isFinite(receivedAtMs) ||
    !Number.isFinite(status.pendingRemainingSec) ||
    status.pendingRemainingSec <= 0
  ) {
    return null;
  }
  return receivedAtMs + Math.floor(status.pendingRemainingSec) * 1000;
}

export function computeHostPrivilegePendingRemainingSec(
  nowMs: number,
  deadlineMs: number | null,
): number {
  if (deadlineMs === null) {
    return 0;
  }
  return computeChallengeRemainingSec(nowMs, deadlineMs);
}

export function canSubmitHostPrivilegeRequest(params: {
  hasChallenge: boolean;
  invalidated: boolean;
  expired: boolean;
  countdownRemainingSec: number;
  checkboxChecked: boolean;
  confirmAcked: boolean;
  confirmSending: boolean;
  submitting: boolean;
}): boolean {
  return (
    params.hasChallenge &&
    !params.invalidated &&
    !params.expired &&
    params.countdownRemainingSec === 0 &&
    params.checkboxChecked &&
    params.confirmAcked &&
    !params.confirmSending &&
    !params.submitting
  );
}

export function canSubmitHostPrivilegeRevoke(params: {
  hasChallenge: boolean;
  invalidated: boolean;
  expired: boolean;
  countdownRemainingSec: number;
  submitting: boolean;
}): boolean {
  return (
    params.hasChallenge &&
    !params.invalidated &&
    !params.expired &&
    params.countdownRemainingSec === 0 &&
    !params.submitting
  );
}

export function normalizeDockerFindingsList(rawFindings: unknown): DockerHostPrivilegeFinding[] {
  if (!Array.isArray(rawFindings)) {
    return [];
  }
  return rawFindings
    .filter((item): item is Record<string, unknown> => Boolean(item && typeof item === 'object'))
    .map((item) => ({
      category: String(item.category ?? 'host_privilege'),
      title: String(item.title ?? '宿主级高权限能力'),
      summary: String(item.summary ?? ''),
      items: Array.isArray(item.items) ? item.items.map((x) => String(x)) : [],
      highRisk: Boolean(item.highRisk),
    }));
}

export function parseHostPrivilegeConfirmPayload(
  raw: unknown,
  fallbackActionKind: 'compose_up' | 'compose_pull' | 'compose_engine_install',
): DockerHostPrivilegeConfirmPayload | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  if (obj.errorCode !== 'HOST_PRIVILEGE_CONFIRM_REQUIRED') {
    return null;
  }
  const actionKind =
    obj.actionKind === 'compose_engine_install' ||
    obj.actionKind === 'compose_up' ||
    obj.actionKind === 'compose_pull'
      ? obj.actionKind
      : fallbackActionKind;
  const findings = normalizeDockerFindingsList(obj.findings);
  const trustSource = normalizeDigestTrustSource(obj.digestTrustSource);
  return {
    actionKind,
    message:
      typeof obj.error === 'string' && obj.error.trim()
        ? obj.error
        : '该操作需要启用宿主级权限能力，请确认风险后继续。',
    warning:
      typeof obj.warning === 'string' && obj.warning.trim()
        ? obj.warning
        : '一旦授权宿主级能力（如特权容器、Docker Socket 或系统路径挂载），容器可能绕过管理边界并影响系统组件或数据目录。',
    findings,
    stackName: typeof obj.stackName === 'string' ? obj.stackName : undefined,
    sourceMode: obj.sourceMode === 'official' || obj.sourceMode === 'custom' ? obj.sourceMode : undefined,
    url: typeof obj.url === 'string' ? obj.url : undefined,
    requestedSha256: typeof obj.requestedSha256 === 'string' ? obj.requestedSha256 : undefined,
    actualSha256: typeof obj.actualSha256 === 'string' ? obj.actualSha256 : undefined,
    digestTrustSource: trustSource ?? undefined,
  };
}


// ============================================================================
// 5. PC Backup Workbench Pure Logic (pcbackup, TLS-pinned Windows Companion)
// ============================================================================

export const PC_BACKUP_NON_DESTRUCTIVE_RECOVERY_NOTE =
  '单向非破坏增量备份：Windows 本机删文件、磁盘离线或撤销授权均不会删除 NAS 上已提交的历史备份。开启历史版本后，可在下方任务卡片中直接点击「浏览与恢复」查看历史版本与已删除文件并下载或恢复到 NAS 目录，也可通过小米 NAS 客户端或局域网 SMB 访问。';

export type PcBackupRetentionMode = 'off' | 'count' | 'days';

export interface PcBackupRetentionPolicy {
  mode: PcBackupRetentionMode;
  maxVersions: number;
  retentionDays: number;
}

export const DEFAULT_PCBACKUP_RETENTION_POLICY: PcBackupRetentionPolicy = {
  mode: 'off',
  maxVersions: 10,
  retentionDays: 30,
};

export interface PcBackupBrowseEntry {
  name: string;
  relPath: string;
  kind: 'dir' | 'file';
  deleted: boolean;
  size: number;
  mtime: number;
  versionCount: number;
  latestVersionId?: string | null;
}

export interface PcBackupFileVersionItem {
  versionId: string;
  generation: number;
  archivedAt: number;
  size: number;
  sha256: string;
  reason: 'modified' | 'deleted' | 'pre_restore' | string;
  available: boolean;
}

export interface PcBackupFileVersionsResponse {
  ok?: boolean;
  jobId: string;
  relPath: string;
  current: {
    exists: boolean;
    size: number;
    mtime: number;
    sha256: string;
  };
  versions: PcBackupFileVersionItem[];
}

export interface PcBackupAuthorizedSource {
  sourceId: string;
  displayName: string;
  displayPath: string;
  available: boolean;
  revoked: boolean;
  updatedAt?: number;
}

export interface PcBackupDeviceItem {
  deviceId: string;
  deviceName: string;
  clientVersion: string;
  protocolVersion: number;
  createdAt: number;
  lastSeenAt: number;
  online: boolean;
  revoked: boolean;
  revokedAt?: number | null;
  authorizedSources: PcBackupAuthorizedSource[];
}

export interface PcBackupPendingCommand {
  id: string;
  type: 'trigger' | 'full_verify';
  requestedAt: number;
  status: 'dispatched' | 'running' | 'completed' | 'rejected';
}

export interface PcBackupReportIssue {
  path: string;
  kind: 'filtered' | 'skipped' | 'failed';
  reason: string;
}

export interface PcBackupReportSummary {
  backedUp: number;
  unchanged: number;
  filtered: number;
  skipped: number;
  failed: number;
  issues: PcBackupReportIssue[];
}

export interface PcBackupCompanionReleaseInfo {
  available: boolean;
  version: string;
  protocolVersion: number;
  arch: string;
  packaging: string;
  authenticodeSigned: boolean;
  signatureType: string;
  downloadUrl: string | null;
  sha256: string | null;
  filename: string | null;
}

export type PcBackupJobPhase =
  | 'queued'
  | 'scanning'
  | 'planning'
  | 'resuming'
  | 'transferring'
  | 'retrying'
  | 'confirming'
  | 'completed'
  | 'completed_with_warnings'
  | 'paused'
  | 'failed';

export interface PcBackupJobItem {
  id: string;
  deviceId?: string | null;
  sourceId?: string | null;
  sourceName?: string;
  pcName: string;
  sourcePath: string;
  nasTargetPath: string;
  schedule?: WebdavSchedule;
  scheduleLabel: string;
  retentionPolicy?: PcBackupRetentionPolicy | null;
  retentionLabel?: string;
  versionArchiveBytes?: number;
  versionArchiveBytesText?: string;
  versionArchiveCount?: number;
  addedFiles: number;
  modifiedFiles: number;
  unchangedFiles: number;
  transferredBytesText: string;
  percent: number;
  serverConfirmedCompleted: boolean;
  status: TaskProgressStatus;
  phase?: PcBackupJobPhase | string;
  localPaused?: boolean;
  pendingCommand?: PcBackupPendingCommand | null;
  reportSummary?: PcBackupReportSummary | null;
  runId?: string | null;
  deviceRevoked?: boolean;
  lastSyncAt: string;
}

export function getSelectableDevices(
  devices: readonly PcBackupDeviceItem[],
): PcBackupDeviceItem[] {
  return devices.filter((dev) => !dev.revoked);
}

export function getSelectableSourcesForDevice(
  device: PcBackupDeviceItem | null | undefined,
): PcBackupAuthorizedSource[] {
  if (!device || device.revoked || !Array.isArray(device.authorizedSources)) {
    return [];
  }
  return device.authorizedSources.filter((src) => !src.revoked);
}

export function buildDefaultLanHttpsNasUrl(
  locationHref?: string | null,
  lanTlsPort = 18443,
): string {
  const port = Number.isFinite(lanTlsPort) && lanTlsPort >= 1 && lanTlsPort <= 65535
    ? Math.trunc(lanTlsPort)
    : 18443;
  if (locationHref) {
    try {
      const parsed = new URL(locationHref);
      const rawHost = parsed.hostname.trim();
      if (rawHost && parsed.protocol !== 'file:') {
        const hostPart = rawHost.includes(':') && !rawHost.startsWith('[') ? `[${rawHost}]` : rawHost;
        return port === 443 ? `https://${hostPart}` : `https://${hostPart}:${port}`;
      }
    } catch {
      // ignore invalid locationHref
    }
  }
  return `https://nas.local:${port}`;
}

export function formatRemainingPairingSeconds(expiresAtSec: number, nowSec: number): string {
  const diff = Math.max(0, Math.floor(expiresAtSec - nowSec));
  const mins = Math.floor(diff / 60);
  const secs = diff % 60;
  return `${mins} 分 ${String(secs).padStart(2, '0')} 秒`;
}

// ============================================================================
// 7. Cloud Sync Workbench State Machine (115sync & aliyundrivesync, §7.3.1-§7.3.4)
// ============================================================================

export type CloudSyncProviderId = '115sync' | 'aliyundrivesync';

export interface CloudSyncProviderMeta {
  id: CloudSyncProviderId;
  workbenchTitle: string;
  providerName: string;
  connectHeading: string;
  appIdPlaceholder: string;
  guideTitle: string;
  guideSteps: readonly string[];
}

export const CLOUD_SYNC_PROVIDERS: Record<CloudSyncProviderId, CloudSyncProviderMeta> = {
  '115sync': {
    id: '115sync',
    workbenchTitle: '115 云备份',
    providerName: '115 网盘',
    connectHeading: '连接 115 账号',
    appIdPlaceholder: '输入 115 开放平台 App ID（如 115-open-884210）',
    guideTitle: '如何获取 115 开放平台 App ID',
    guideSteps: [
      '1. 登录 115 开放平台开发者中心，创建个人 NAS 同步应用。',
      '2. 在应用详情页启用「设备扫码授权 (OAuth Device Flow)」权限。',
      '3. 复制分配的 App ID 粘贴至下方输入框，点击「验证并继续」。',
    ],
  },
  aliyundrivesync: {
    id: 'aliyundrivesync',
    workbenchTitle: '阿里云盘备份',
    providerName: '阿里云盘',
    connectHeading: '连接阿里云盘账号',
    appIdPlaceholder: '输入阿里云盘开放平台 App ID（如 aliyun-open-992031）',
    guideTitle: '如何获取阿里云盘开放平台 App ID',
    guideSteps: [
      '1. 登录阿里云盘开放平台控制台，创建个人存储同步应用。',
      '2. 勾选文件读取、写入与离线断点续传授权范围。',
      '3. 复制应用 App ID 粘贴至下方输入框，点击「验证并继续」。',
    ],
  },
};

export interface CloudSyncCompletedPathItem {
  side: 'NAS' | 'CLOUD';
  path: string;
}

export type CloudSyncDirection = 'upload' | 'download' | 'bidirectional';
export type CloudSyncConflictPolicy = 'conflict_copy' | 'prefer_local' | 'prefer_remote';
export type CloudSyncHistoryStatus = 'transferred' | 'skipped' | 'conflicted' | 'failed';

export interface CloudSyncTaskFilters {
  excludeGlobs: string[];
  excludeExtensions: string[];
  maxFileSizeBytes: number;
}

export interface CloudSyncHistoryEntry {
  id: string;
  timestamp: number;
  path: string;
  direction: CloudSyncDirection;
  status: CloudSyncHistoryStatus;
  bytes: number;
  reason?: string;
}

export interface CloudSyncTaskHistoryResponse {
  ok: boolean;
  taskId: string;
  entries: CloudSyncHistoryEntry[];
  page: number;
  pageSize: number;
  total: number;
  totalPages: number;
  hasMore: boolean;
  error?: string;
}

export const CLOUD_SYNC_CONFLICT_POLICY_OPTIONS: readonly AdaptivePickerOption<CloudSyncConflictPolicy>[] = [
  {
    value: 'conflict_copy',
    label: '保留双方版本（最新覆盖，旧版生成冲突副本）',
    description: '两边均修改时自动保留最新版本，另一侧另存为带时间戳的冲突副本',
  },
  {
    value: 'prefer_local',
    label: '本地优先（云端版本另存冲突副本）',
    description: 'NAS 版本保留原路径，云端冲突版本另存为冲突副本',
  },
  {
    value: 'prefer_remote',
    label: '云端优先（本地版本另存冲突副本）',
    description: '云端版本保留原路径，本地冲突版本另存为冲突副本',
  },
] as const;

export function parseCloudSyncRuleList(raw: string): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const part of raw.split(/[\r\n,，]+/)) {
    const trimmed = part.trim();
    if (!trimmed || seen.has(trimmed)) continue;
    seen.add(trimmed);
    out.push(trimmed);
  }
  return out;
}

export function normalizeCloudSyncExtensions(raw: string): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const item of parseCloudSyncRuleList(raw)) {
    const cleaned = item.replace(/^\*+/, '').toLowerCase();
    const withDot = cleaned.startsWith('.') ? cleaned : `.${cleaned}`;
    if (withDot.length < 2 || seen.has(withDot)) continue;
    seen.add(withDot);
    out.push(withDot);
  }
  return out;
}

export interface CloudSyncTask {
  id: string;
  accountId: string;
  name: string;
  direction: CloudSyncDirection;
  nasPath: string;
  cloudPath: string;
  schedule: WebdavSchedule;
  percent: number;
  serverConfirmedCompleted: boolean;
  status: TaskProgressStatus;
  lastRunText: string;
  filters?: CloudSyncTaskFilters;
  uploadLimitKbps?: number;
  downloadLimitKbps?: number;
  conflictPolicy?: CloudSyncConflictPolicy;
}

export interface CloudSyncAccountProfile {
  accountId: string;
  accountName: string;
  quotaUsedText: string;
  quotaTotalText: string;
  completedPaths: readonly CloudSyncCompletedPathItem[];
}

export type CloudSyncViewPhase =
  | 'unconfigured'
  | 'changing_app_id'
  | 'qr_connecting'
  | 'connected'
  | 'exception';

export type CloudSyncVerifyErrorReason = 'invalid_app_id' | 'network_error';
export type CloudSyncExceptionType = 'app_id_invalid' | 'auth_expired' | 'network_unreachable';
export type CloudSyncLogoutFailureType = 'timeout_unknown' | 'cleanup_incomplete' | 'pause_failed';

export interface CloudSyncState {
  providerId: CloudSyncProviderId;
  phase: CloudSyncViewPhase;
  savedAppId: string;
  appIdInput: string;
  isVerifyingAppId: boolean;
  appIdVerifyError: string | null;
  qrExpired: boolean;
  qrCodeToken: string;
  activeAccount: CloudSyncAccountProfile | null;
  knownAccounts: Record<string, CloudSyncAccountProfile>;
  tasksByAccountId: Record<string, CloudSyncTask[]>;
  exceptionType: CloudSyncExceptionType | null;
  logoutModalOpen: boolean;
  logoutWipeLocalData: boolean;
  logoutBusy: boolean;
  logoutFailure: CloudSyncLogoutFailureType | null;
}

export function createInitialCloudSyncState(
  providerId: CloudSyncProviderId,
): CloudSyncState {
  return {
    providerId,
    phase: 'unconfigured',
    savedAppId: '',
    appIdInput: '',
    isVerifyingAppId: false,
    appIdVerifyError: null,
    qrExpired: false,
    qrCodeToken: '',
    activeAccount: null,
    knownAccounts: {},
    tasksByAccountId: {},
    exceptionType: null,
    logoutModalOpen: false,
    logoutWipeLocalData: false,
    logoutBusy: false,
    logoutFailure: null,
  };
}

export function openChangeAppIdFlow(state: CloudSyncState): CloudSyncState {
  return {
    ...state,
    phase: 'changing_app_id',
    appIdInput: state.savedAppId,
    isVerifyingAppId: false,
    appIdVerifyError: null,
    exceptionType: null,
  };
}

export function startVerifyAppId(state: CloudSyncState, rawInput: string): CloudSyncState {
  return {
    ...state,
    appIdInput: rawInput,
    isVerifyingAppId: true,
    appIdVerifyError: null,
  };
}

export function resolveVerifyAppIdFailure(
  state: CloudSyncState,
  reason: CloudSyncVerifyErrorReason,
): CloudSyncState {
  const message =
    reason === 'invalid_app_id'
      ? '此 App ID 不可用，请核对后重新输入'
      : '暂时无法验证，请重试';

  return {
    ...state,
    isVerifyingAppId: false,
    appIdVerifyError: message,
  };
}

export function getActiveAccountTasks(state: CloudSyncState): CloudSyncTask[] {
  if (state.phase !== 'connected' || !state.activeAccount) {
    return [];
  }
  return state.tasksByAccountId[state.activeAccount.accountId] ?? [];
}

export function openCloudLogoutModal(state: CloudSyncState): CloudSyncState {
  return {
    ...state,
    logoutModalOpen: true,
    logoutWipeLocalData: false,
    logoutBusy: false,
    logoutFailure: null,
  };
}

export function closeCloudLogoutModal(state: CloudSyncState): CloudSyncState {
  if (state.logoutBusy) {
    return state;
  }
  return {
    ...state,
    logoutModalOpen: false,
    logoutWipeLocalData: false,
    logoutFailure: null,
  };
}

export function setCloudLogoutWipeOption(
  state: CloudSyncState,
  wipeLocalData: boolean,
): CloudSyncState {
  if (state.logoutBusy) {
    return state;
  }
  return {
    ...state,
    logoutWipeLocalData: wipeLocalData,
    logoutFailure: null,
  };
}

export function executeCloudLogoutSuccess(state: CloudSyncState): CloudSyncState {
  const activeId = state.activeAccount?.accountId;
  const nextTasksByAccount = { ...state.tasksByAccountId };

  if (activeId) {
    if (state.logoutWipeLocalData) {
      // Level 2: delete tasks, checkpoints, cache, and incomplete files for this account; keep App ID
      nextTasksByAccount[activeId] = [];
    } else {
      // Level 1: pause tasks and save checkpoint progress; keep App ID
      nextTasksByAccount[activeId] = (nextTasksByAccount[activeId] ?? []).map((task) =>
        task.serverConfirmedCompleted
          ? task
          : {
              ...task,
              status: 'paused',
              lastRunText: '已暂停并保存断点 · 重新登录可继续',
            },
      );
    }
  }

  return {
    ...state,
    phase: 'qr_connecting',
    activeAccount: null,
    tasksByAccountId: nextTasksByAccount,
    logoutModalOpen: false,
    logoutWipeLocalData: false,
    logoutBusy: false,
    logoutFailure: null,
    qrExpired: false,
  };
}

export interface CloudLogoutRecoveryPresentation {
  message: string;
  actionLabel: '↻ 刷新状态' | '继续清理' | '重试';
  actionType: 'refresh_status' | 'continue_cleanup' | 'retry_logout';
}

export interface CloudLogoutModalPresentation {
  title: string;
  checkboxLabel: string;
  bodyCopy: string;
  primaryButtonLabel: string;
  primaryButtonTone: 'default' | 'danger';
  showCompletedPaths: boolean;
  completedPathsHeader: string;
  formattedCompletedPaths: string[];
  recovery: CloudLogoutRecoveryPresentation | null;
}

export function getCloudLogoutModalPresentation(
  state: CloudSyncState,
): CloudLogoutModalPresentation {
  const providerMeta = CLOUD_SYNC_PROVIDERS[state.providerId];
  const accountName = state.activeAccount?.accountName ?? '当前账号';
  const completedPaths = state.activeAccount?.completedPaths ?? [];

  let recovery: CloudLogoutRecoveryPresentation | null = null;
  if (state.logoutFailure === 'timeout_unknown') {
    recovery = {
      message: '请求超时，未能确认账号是否已完成退出，请先刷新状态。',
      actionLabel: '↻ 刷新状态',
      actionType: 'refresh_status',
    };
  } else if (state.logoutFailure === 'cleanup_incomplete') {
    recovery = {
      message: '部分缓存或未完成分片尚未清理完毕，账号暂未退出。',
      actionLabel: '继续清理',
      actionType: 'continue_cleanup',
    };
  } else if (state.logoutFailure === 'pause_failed') {
    recovery = {
      message: '暂停任务或保存断点失败，账号仍保持已连接状态。',
      actionLabel: '重试',
      actionType: 'retry_logout',
    };
  }

  if (state.logoutWipeLocalData) {
    return {
      title: `退出此 NAS 上的${providerMeta.providerName}账号「${accountName}」？`,
      checkboxLabel: '同时删除此账号的任务、缓存和未完成文件',
      bodyCopy: '此账号的任务、断点、缓存和未完成文件将被删除，无法续传。已完成文件保留。',
      primaryButtonLabel: state.logoutBusy ? '⟳ 正在清理并退出…' : '清理并退出',
      primaryButtonTone: 'danger',
      showCompletedPaths: true,
      completedPathsHeader: '如需删除已同步完成的数据，请前往手动删除：',
      formattedCompletedPaths: completedPaths.map((item) =>
        item.side === 'NAS'
          ? `NAS · ${item.path}`
          : `${providerMeta.providerName} · ${item.path}`,
      ),
      recovery,
    };
  }

  return {
    title: `退出此 NAS 上的${providerMeta.providerName}账号「${accountName}」？`,
    checkboxLabel: '同时删除此账号的任务、缓存和未完成文件',
    bodyCopy: '任务将暂停并保存进度。重新登录此账号后可继续。',
    primaryButtonLabel: state.logoutBusy ? '⟳ 正在保存进度并退出…' : '退出账号',
    primaryButtonTone: 'default',
    showCompletedPaths: false,
    completedPathsHeader: '',
    formattedCompletedPaths: [],
    recovery,
  };
}

export interface CloudExceptionPresentation {
  badgeText: 'App ID 已失效' | '授权已失效' | '暂时无法连接';
  accountName: string | null;
  description: string;
  primaryButtonLabel: '更换 App ID' | '重新扫码' | '↻ 重试';
  primaryAction: 'change_app_id' | 'rescan_qr' | 'retry_connect';
}

export function getCloudExceptionPresentation(
  providerId: CloudSyncProviderId,
  exceptionType: CloudSyncExceptionType,
  accountName: string | null,
): CloudExceptionPresentation {
  const providerMeta = CLOUD_SYNC_PROVIDERS[providerId];

  if (exceptionType === 'app_id_invalid') {
    return {
      badgeText: 'App ID 已失效',
      accountName,
      description: `当前 ${providerMeta.providerName} App ID 已失效或被停用，请更换有效 App ID 后继续使用。`,
      primaryButtonLabel: '更换 App ID',
      primaryAction: 'change_app_id',
    };
  }

  if (exceptionType === 'auth_expired') {
    return {
      badgeText: '授权已失效',
      accountName: accountName ?? '当前账号',
      description: `账号「${accountName ?? '当前账号'}」的登录授权已过期，请重新扫码恢复同步任务。`,
      primaryButtonLabel: '重新扫码',
      primaryAction: 'rescan_qr',
    };
  }

  return {
    badgeText: '暂时无法连接',
    accountName: accountName ?? '当前账号',
    description: `当前无法连接${providerMeta.providerName}远端服务（账号：${accountName ?? '当前账号'}），请检查网络后重试。`,
    primaryButtonLabel: '↻ 重试',
    primaryAction: 'retry_connect',
  };
}

export type CloudLogoutRecoveryActionType =
  | 'refresh_status'
  | 'continue_cleanup'
  | 'retry_logout';

export type CloudLogoutReconciliationStatus =
  | 'confirmed_connected'
  | 'confirmed_logged_out'
  | 'unavailable';

export interface CloudLogoutRecoveryExecutionResult {
  state: CloudSyncState;
  notice: string;
  outcome:
    | 'reconciled_still_connected'
    | 'reconciled_logged_out'
    | 'reconciliation_unavailable'
    | 'cleanup_completed'
    | 'logout_completed'
    | 'blocked_backend_unconfirmed';
}

/**
 * Handles the 3 distinct recovery actions in the CloudSync logout modal (`refresh_status`,
 * `continue_cleanup`, `retry_logout`). Distinguishes 3 reconciliation outcomes for `refresh_status`:
 * `confirmed_connected`, `confirmed_logged_out`, and `unavailable` (when live backend status
 * cannot be verified, keeping `timeout_unknown` instead of falsely claiming reconciliation succeeded).
 */
export function executeCloudLogoutRecoveryAction(
  state: CloudSyncState,
  actionType: CloudLogoutRecoveryActionType,
  options: {
    reconciliationStatus?: CloudLogoutReconciliationStatus;
    serverConfirmedLoggedOut?: boolean;
  } = {},
): CloudLogoutRecoveryExecutionResult {
  const providerMeta = CLOUD_SYNC_PROVIDERS[state.providerId];

  if (actionType === 'refresh_status') {
    const effectiveStatus: CloudLogoutReconciliationStatus =
      options.reconciliationStatus ??
      (options.serverConfirmedLoggedOut === true ? 'confirmed_logged_out' : 'unavailable');

    if (effectiveStatus === 'confirmed_logged_out') {
      return {
        state: executeCloudLogoutSuccess(state),
        notice: `已向服务端刷新状态：确认${providerMeta.providerName}账号已完成退出。`,
        outcome: 'reconciled_logged_out',
      };
    }

    if (effectiveStatus === 'unavailable') {
      return {
        state: {
          ...state,
          logoutBusy: false,
          logoutFailure: 'timeout_unknown',
        },
        notice: `${providerMeta.providerName}账号状态查询接口不可达，尚未核实服务端是否已完成退出；已保留当前状态与本地任务记录，请稍后重试。`,
        outcome: 'reconciliation_unavailable',
      };
    }

    // effectiveStatus === 'confirmed_connected'
    return {
      state: {
        ...state,
        phase: 'connected',
        logoutBusy: false,
        logoutFailure: null,
      },
      notice: `已向服务端完成状态对账：确认${providerMeta.providerName}账号仍保持已连接，本地任务与断点完整保留。`,
      outcome: 'reconciled_still_connected',
    };
  }

  if (actionType === 'continue_cleanup') {
    if (options.serverConfirmedLoggedOut !== true) {
      return {
        state: {
          ...state,
          logoutBusy: false,
          logoutFailure: 'cleanup_incomplete',
        },
        notice: '后端清理接口尚未确认残留分片清理完成，已保持原账号状态供继续重试。',
        outcome: 'blocked_backend_unconfirmed',
      };
    }

    return {
      state: executeCloudLogoutSuccess({
        ...state,
        logoutWipeLocalData: true,
      }),
      notice: `已清理此账号的残留缓存与未完成分片，并完成${providerMeta.providerName}账号退出。`,
      outcome: 'cleanup_completed',
    };
  }

  // actionType === 'retry_logout' (from pause_failed)
  if (options.serverConfirmedLoggedOut !== true) {
    return {
      state: {
        ...state,
        logoutBusy: false,
        logoutFailure: 'pause_failed',
      },
      notice: '后端暂停任务并保存断点接口尚未就绪，账号仍保持已连接状态。',
      outcome: 'blocked_backend_unconfirmed',
    };
  }

  return {
    state: executeCloudLogoutSuccess({
      ...state,
      logoutWipeLocalData: false,
    }),
    notice: `已暂停同步任务并保存断点进度，${providerMeta.providerName}账号已完成退出。`,
    outcome: 'logout_completed',
  };
}
