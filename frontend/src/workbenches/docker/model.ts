import type { AdaptivePickerOption } from "../../lib/pluginWorkbenches";

// ============================================================================
// 4. Docker Workbench Pure Logic (dockerctl, UI_UX_DESIGN.md §3.2 & §7.3)
// ============================================================================

export type DockerImageSortOrder = 'pulled_desc' | 'pulled_asc' | 'created_desc';
export type DockerRestartPolicy = 'no' | 'always' | 'unless-stopped' | 'on-failure';

export const DOCKER_IMAGE_SORT_OPTIONS: readonly AdaptivePickerOption<DockerImageSortOrder>[] = [
  { value: 'pulled_desc', label: '最近拉取' },
  { value: 'pulled_asc', label: '最早拉取' },
  { value: 'created_desc', label: '创建时间' },
] as const;

export const DOCKER_RESTART_POLICY_OPTIONS: readonly AdaptivePickerOption<DockerRestartPolicy>[] = [
  {
    value: 'no',
    label: 'no · 不自动重启',
    description: '容器退出后保持停止，仅在手动触发时启动',
  },
  {
    value: 'always',
    label: 'always · 始终自动重启',
    description: '无论退出状态码为何均自动拉起，适合常驻核心服务',
  },
  {
    value: 'unless-stopped',
    label: 'unless-stopped · 除非手动停止',
    description: '异常退出或守护进程重启时自动恢复，手动停止后不自动拉起',
  },
  {
    value: 'on-failure',
    label: 'on-failure · 仅异常退出时重启',
    description: '仅当容器以非 0 状态码退出时自动重启，正常完成不重启',
  },
] as const;

export interface DockerContainerItem {
  id: string;
  name: string;
  image: string;
  state: 'running' | 'exited' | 'restarting' | 'paused';
  statusText: string;
  ports: string;
  cpuPercent: number;
  memoryText: string;
  restartPolicy: DockerRestartPolicy;
  protectedSystem?: boolean;
  composeProject?: string;
  managedByHub?: boolean;
  upgradeSupported?: boolean;
  upgradeDisabledReason?: string;
}

export interface DockerPendingContainerUpgradeItem {
  transactionId: string;
  containerName: string;
  originalImage: string;
  targetImage: string;
  backupContainerName: string;
  originalContainerId: string;
  newContainerId: string;
  wasRunning: boolean;
  stage: string;
  updatedAtMs: number;
  inspectUnknown?: boolean;
  backupExists: boolean;
  newContainerExists: boolean;
  newContainerState: string;
  canRollback: boolean;
  canFinalize: boolean;
  lastError: string;
}

export interface DockerContainerUpgradeConfirmPayload {
  containerId: string;
  containerName: string;
  targetImage: string;
  message: string;
  warning: string;
  volumeWarning: string;
  findings: DockerHostPrivilegeFinding[];
}

export interface DockerImageItem {
  id: string;
  repository: string;
  tag: string;
  sizeText: string;
  pulledAtMs: number;
  createdAtMs: number;
  pulledAtLabel: string;
  createdAtLabel: string;
  inUse: boolean;
}

export interface DockerComposeStackItem {
  name: string;
  updatedAt: number;
  pendingUpdate?: boolean;
}

export interface DockerUnconfirmedComposeDeploymentItem {
  name: string;
  kind: 'create' | 'update';
  updatedAt: number;
}

type DockerComposeEngineSource =
  | 'native_plugin'
  | 'managed_binary'
  | 'external_binary'
  | 'missing';

type DockerHostPrivilegeState = 'DISABLED' | 'PENDING' | 'ENABLED';

type DockerHostPrivilegeChallengeKind = 'request' | 'revoke';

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

interface DockerHostPrivilegeChallengeTriplet {
  challengeId: string;
  nonce: string;
  issuedAtMs: number;
}

interface DockerHostPrivilegeFinding {
  category: string;
  title: string;
  summary: string;
  items: string[];
  highRisk: boolean;
}

export interface DockerHostPrivilegeConfirmPayload {
  actionKind: 'compose_up' | 'compose_engine_install';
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

export interface DockerComposeEngineStatus {
  available: boolean;
  source: DockerComposeEngineSource;
  version: string;
  managedInstalled: boolean;
  managedTrusted?: boolean;
  managedUntrustedReason?: string;
  managedDigestTrustSource?: DockerComposeDigestTrustSource | null;
  managedRequiresHostPrivilege?: boolean;
  managedSha256?: string;
  canUninstallManaged: boolean;
  binaryPath: string;
  managedBinaryPath: string;
  defaultRelease: {
    version: string;
    url: string;
    sha256: string;
  };
}

export interface DockerVolumeItem {
  name: string;
  driver: string;
  mountpoint: string;
  scope: string;
  createdAt: string;
  labels: Record<string, string>;
  inUse: boolean;
  containers: string[];
  protected: boolean;
  protectedReason: string;
}

export interface DockerNetworkItem {
  id: string;
  name: string;
  driver: string;
  scope: string;
  subnet: string;
  gateway: string;
  internal: boolean;
  containers: string[];
  inUse: boolean;
  protected: boolean;
  protectedReason: string;
}

const DOCKER_RESOURCE_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/;
const DOCKER_NETWORK_ID_RE = /^[0-9a-f]{64}$/;
const DOCKER_SYSTEM_NETWORK_NAMES = new Set([
  'bridge',
  'host',
  'none',
  'docker_gwbridge',
  'miot_internal',
]);

interface DockerOverviewSnapshot {
  containers: DockerContainerItem[];
  images: DockerImageItem[];
  volumes: DockerVolumeItem[];
  networks: DockerNetworkItem[];
  composeStacks: DockerComposeStackItem[];
  unconfirmedComposeDeployments: DockerUnconfirmedComposeDeploymentItem[];
  pendingContainerUpgrades: DockerPendingContainerUpgradeItem[];
  composeEngine: DockerComposeEngineStatus | null;
  hostPrivilege: DockerHostPrivilegeStatus | null;
}

function normalizeOptionalFiniteNumber(raw: unknown): number | null {
  if (raw === null || raw === undefined) {
    return null;
  }
  const num = Number(raw);
  return Number.isFinite(num) ? num : null;
}

function normalizeDigestTrustSource(raw: unknown): DockerComposeDigestTrustSource | null {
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

function normalizeDockerFindingsList(rawFindings: unknown): DockerHostPrivilegeFinding[] {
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
  fallbackActionKind: 'compose_up' | 'compose_engine_install',
): DockerHostPrivilegeConfirmPayload | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  if (obj.errorCode !== 'HOST_PRIVILEGE_CONFIRM_REQUIRED') {
    return null;
  }
  const actionKind =
    obj.actionKind === 'compose_engine_install' || obj.actionKind === 'compose_up'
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

export function parseContainerUpgradeConfirmPayload(
  raw: unknown,
): DockerContainerUpgradeConfirmPayload | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  if (obj.errorCode !== 'UPGRADE_HIGH_RISK_CONFIRM_REQUIRED') {
    return null;
  }
  return {
    containerId: typeof obj.containerId === 'string' ? obj.containerId : '',
    containerName: typeof obj.containerName === 'string' ? obj.containerName : '',
    targetImage: typeof obj.targetImage === 'string' ? obj.targetImage : '',
    message:
      typeof obj.error === 'string' && obj.error.trim()
        ? obj.error
        : '检测到该容器启用了宿主级高权限能力，请核对风险并确认后继续升级。',
    warning:
      typeof obj.warning === 'string' && obj.warning.trim()
        ? obj.warning
        : '原地升级将沿用现有容器配置，不会修改已授予的高权限能力或敏感宿主机挂载。',
    volumeWarning:
      typeof obj.volumeWarning === 'string' && obj.volumeWarning.trim()
        ? obj.volumeWarning
        : '回滚仅恢复原容器与旧镜像，不会回滚新容器在启动期间对挂载卷写入的数据变更。',
    findings: normalizeDockerFindingsList(obj.findings),
  };
}

export function normalizeDockerPendingContainerUpgrades(
  raw: unknown,
): DockerPendingContainerUpgradeItem[] {
  if (!Array.isArray(raw)) {
    return [];
  }
  const out: DockerPendingContainerUpgradeItem[] = [];
  for (const item of raw) {
    if (!item || typeof item !== 'object') {
      continue;
    }
    const row = item as Record<string, unknown>;
    const transactionId = String(row.transactionId ?? '').trim();
    const containerName = String(row.containerName ?? '').trim();
    if (!transactionId || !containerName) {
      continue;
    }
    const updatedAtMs = Number(row.updatedAtMs ?? 0);
    out.push({
      transactionId,
      containerName,
      originalImage: String(row.originalImage ?? ''),
      targetImage: String(row.targetImage ?? ''),
      backupContainerName: String(row.backupContainerName ?? ''),
      originalContainerId: String(row.originalContainerId ?? ''),
      newContainerId: String(row.newContainerId ?? ''),
      wasRunning: Boolean(row.wasRunning),
      stage: String(row.stage ?? 'unknown'),
      updatedAtMs: Number.isFinite(updatedAtMs) ? updatedAtMs : 0,
      inspectUnknown: Boolean(row.inspectUnknown),
      backupExists: Boolean(row.backupExists),
      newContainerExists: Boolean(row.newContainerExists),
      newContainerState: String(row.newContainerState || 'unknown'),
      canRollback: Boolean(row.canRollback),
      canFinalize: Boolean(row.canFinalize),
      lastError: String(row.lastError ?? ''),
    });
  }
  return out;
}

export function resolveDockerContainerUpgradeEligibility(
  container: Pick<
    DockerContainerItem,
    'name' | 'protectedSystem' | 'composeProject' | 'managedByHub' | 'upgradeSupported' | 'upgradeDisabledReason'
  >,
): { supported: boolean; reason: string } {
  if (container.protectedSystem || isProtectedDockerContainer(container.name)) {
    return {
      supported: false,
      reason: container.upgradeDisabledReason || '小米 NAS 系统核心容器 miot_central 禁止单容器重建升级',
    };
  }
  if (container.managedByHub) {
    return {
      supported: false,
      reason: container.upgradeDisabledReason || '插件托管容器请在对应插件工作台管理或升级',
    };
  }
  if (container.composeProject) {
    return {
      supported: false,
      reason:
        container.upgradeDisabledReason ||
        `属于 Compose 编排栈「${container.composeProject}」，请在「Compose 编排」页更新`,
    };
  }
  if (container.upgradeSupported === false || container.name.includes('-upgrade-bak-')) {
    return {
      supported: false,
      reason: container.upgradeDisabledReason || '当前容器不支持直接重建升级',
    };
  }
  return { supported: true, reason: '' };
}

export function normalizeDockerComposeEnginePayload(
  raw: unknown,
): DockerComposeEngineStatus | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  const rawSource = String(obj.source ?? 'missing');
  const source: DockerComposeEngineSource =
    rawSource === 'native_plugin' ||
    rawSource === 'managed_binary' ||
    rawSource === 'external_binary'
      ? rawSource
      : 'missing';
  const rawDefault =
    obj.defaultRelease && typeof obj.defaultRelease === 'object'
      ? (obj.defaultRelease as Record<string, unknown>)
      : {};
  return {
    available: Boolean(obj.available),
    source,
    version: String(obj.version ?? ''),
    managedInstalled: Boolean(obj.managedInstalled),
    managedTrusted:
      obj.managedTrusted !== undefined ? Boolean(obj.managedTrusted) : undefined,
    managedUntrustedReason:
      typeof obj.managedUntrustedReason === 'string'
        ? obj.managedUntrustedReason
        : '',
    managedDigestTrustSource: normalizeDigestTrustSource(obj.managedDigestTrustSource),
    managedRequiresHostPrivilege:
      obj.managedRequiresHostPrivilege !== undefined
        ? Boolean(obj.managedRequiresHostPrivilege)
        : undefined,
    managedSha256: typeof obj.managedSha256 === 'string' ? obj.managedSha256 : '',
    canUninstallManaged:
      obj.canUninstallManaged !== undefined
        ? Boolean(obj.canUninstallManaged)
        : Boolean(obj.managedInstalled),
    binaryPath: String(obj.binaryPath ?? ''),
    managedBinaryPath: String(obj.managedBinaryPath ?? '/data/plugin/dockerctl/bin/docker-compose'),
    defaultRelease: {
      version: String(rawDefault.version ?? 'v2.40.3'),
      url: String(
        rawDefault.url ??
          'https://github.com/docker/compose/releases/download/v2.40.3/docker-compose-linux-aarch64',
      ),
      sha256: String(
        rawDefault.sha256 ??
          'd26373b19e89160546d15407516cc59f453030d9bc5b43ba7faf16f7b4980137',
      ),
    },
  };
}

export function normalizeDockerOverviewPayload(data: unknown): DockerOverviewSnapshot | null {
  if (!data || typeof data !== 'object') {
    return null;
  }
  const obj = data as Record<string, unknown>;
  if (!Array.isArray(obj.containers)) {
    return null;
  }
  const containers: DockerContainerItem[] = obj.containers.map((rawItem, idx) => {
    const raw = (rawItem && typeof rawItem === 'object' ? rawItem : {}) as Record<string, unknown>;
    const name = String(raw.name ?? `container-${idx}`);
    const rawState = raw.state;
    const state: DockerContainerItem['state'] =
      rawState === 'running' || rawState === 'restarting' || rawState === 'paused' ? rawState : 'exited';
    const rawPolicy = raw.restartPolicy;
    const restartPolicy: DockerRestartPolicy =
      rawPolicy === 'no' ||
      rawPolicy === 'always' ||
      rawPolicy === 'unless-stopped' ||
      rawPolicy === 'on-failure'
        ? rawPolicy
        : 'no';
    const rawCpu = Number(raw.cpuPercent ?? raw.cpu_percent ?? 0);
    const protectedSystem = Boolean(raw.protectedSystem) || isProtectedDockerContainer(name);
    const composeProject = typeof raw.composeProject === 'string' ? raw.composeProject.trim() : '';
    const managedByHub = Boolean(raw.managedByHub);
    const eligibility = resolveDockerContainerUpgradeEligibility({
      name,
      protectedSystem,
      composeProject,
      managedByHub,
      upgradeSupported: raw.upgradeSupported === undefined ? undefined : Boolean(raw.upgradeSupported),
      upgradeDisabledReason:
        typeof raw.upgradeDisabledReason === 'string' ? raw.upgradeDisabledReason : undefined,
    });
    return {
      id: String(raw.id ?? `c-${idx}`),
      name,
      image: String(raw.image ?? 'unknown:latest'),
      state,
      statusText: String(raw.statusText ?? raw.status ?? (state === 'running' ? '运行中' : '已停止')),
      ports: String(raw.ports ?? '-'),
      cpuPercent: Number.isFinite(rawCpu) ? rawCpu : 0,
      memoryText: String(raw.memoryText ?? raw.memory ?? '0 B'),
      restartPolicy,
      protectedSystem,
      composeProject,
      managedByHub,
      upgradeSupported: eligibility.supported,
      upgradeDisabledReason: eligibility.reason,
    };
  });
  const images: DockerImageItem[] = Array.isArray(obj.images)
    ? obj.images.map((rawItem, idx) => {
        const raw = (rawItem && typeof rawItem === 'object' ? rawItem : {}) as Record<string, unknown>;
        const pulledAtMs = Number(raw.pulledAtMs ?? 0);
        const createdAtMs = Number(raw.createdAtMs ?? 0);
        return {
          id: String(raw.id ?? `img-${idx}`),
          repository: String(raw.repository ?? '<none>'),
          tag: String(raw.tag ?? 'latest'),
          sizeText: String(raw.sizeText ?? '0 B'),
          pulledAtMs: Number.isFinite(pulledAtMs) ? pulledAtMs : 0,
          createdAtMs: Number.isFinite(createdAtMs) ? createdAtMs : 0,
          pulledAtLabel: String(raw.pulledAtLabel ?? '--'),
          createdAtLabel: String(raw.createdAtLabel ?? '--'),
          inUse: Boolean(raw.inUse),
        };
      })
    : [];
  const composeStacks: DockerComposeStackItem[] = Array.isArray(obj.composeStacks)
    ? obj.composeStacks
        .filter((item): item is Record<string, unknown> => Boolean(item && typeof item === 'object'))
        .map((raw) => {
          const updatedAt = Number(raw.updatedAt ?? 0);
          const entry: DockerComposeStackItem = {
            name: String(raw.name ?? ''),
            updatedAt: Number.isFinite(updatedAt) ? updatedAt : 0,
          };
          if (raw.pendingUpdate === true) {
            entry.pendingUpdate = true;
          }
          return entry;
        })
        .filter((s) => Boolean(s.name))
    : [];
  const unconfirmedComposeDeployments: DockerUnconfirmedComposeDeploymentItem[] = Array.isArray(
    obj.unconfirmedComposeDeployments,
  )
    ? obj.unconfirmedComposeDeployments
        .filter((item): item is Record<string, unknown> => Boolean(item && typeof item === 'object'))
        .map((raw) => {
          const updatedAt = Number(raw.updatedAt ?? 0);
          return {
            name: String(raw.name ?? ''),
            kind: raw.kind === 'update' ? ('update' as const) : ('create' as const),
            updatedAt: Number.isFinite(updatedAt) ? updatedAt : 0,
          };
        })
        .filter((u) => Boolean(u.name))
    : [];
  const volumes = normalizeDockerVolumesPayload(obj.volumes);
  const networks = normalizeDockerNetworksPayload(obj.networks);
  const pendingContainerUpgrades = normalizeDockerPendingContainerUpgrades(
    obj.pendingContainerUpgrades,
  );
  const composeEngine = normalizeDockerComposeEnginePayload(obj.composeEngine);
  const hostPrivilege = normalizeDockerHostPrivilegePayload(obj.hostPrivilege);
  return {
    containers,
    images,
    volumes,
    networks,
    composeStacks,
    unconfirmedComposeDeployments,
    pendingContainerUpgrades,
    composeEngine,
    hostPrivilege,
  };
}

export function normalizeDockerVolumesPayload(raw: unknown): DockerVolumeItem[] {
  if (!Array.isArray(raw)) {
    return [];
  }
  const out: DockerVolumeItem[] = [];
  for (const item of raw) {
    if (!item || typeof item !== 'object') {
      continue;
    }
    const row = item as Record<string, unknown>;
    const name = String(row.name ?? '').trim();
    if (!name) {
      continue;
    }
    const labels: Record<string, string> = {};
    if (row.labels && typeof row.labels === 'object' && !Array.isArray(row.labels)) {
      for (const [k, v] of Object.entries(row.labels as Record<string, unknown>)) {
        labels[String(k)] = String(v ?? '');
      }
    }
    const containers = Array.isArray(row.containers)
      ? row.containers.map((c) => String(c ?? '').trim()).filter(Boolean)
      : [];
    out.push({
      name,
      driver: String(row.driver ?? 'local') || 'local',
      mountpoint: String(row.mountpoint ?? ''),
      scope: String(row.scope ?? 'local'),
      createdAt: String(row.createdAt ?? ''),
      labels,
      containers,
      inUse: Boolean(row.inUse) || containers.length > 0,
      protected: Boolean(row.protected),
      protectedReason: String(row.protectedReason ?? ''),
    });
  }
  return out;
}

export function normalizeDockerNetworksPayload(raw: unknown): DockerNetworkItem[] {
  if (!Array.isArray(raw)) {
    return [];
  }
  const out: DockerNetworkItem[] = [];
  for (const item of raw) {
    if (!item || typeof item !== 'object') {
      continue;
    }
    const row = item as Record<string, unknown>;
    const id = String(row.id ?? '').trim();
    const name = String(row.name ?? '').trim();
    if (!id && !name) {
      continue;
    }
    const containers = Array.isArray(row.containers)
      ? row.containers.map((c) => String(c ?? '').trim()).filter(Boolean)
      : [];
    out.push({
      id,
      name: name || id.slice(0, 12),
      driver: String(row.driver ?? 'bridge') || 'bridge',
      scope: String(row.scope ?? 'local'),
      subnet: String(row.subnet ?? ''),
      gateway: String(row.gateway ?? ''),
      internal: Boolean(row.internal),
      containers,
      inUse: Boolean(row.inUse) || containers.length > 0,
      protected: Boolean(row.protected),
      protectedReason: String(row.protectedReason ?? ''),
    });
  }
  return out;
}

export function buildDockerNetworkRemovePayload(
  network: Pick<DockerNetworkItem, 'id' | 'name'>,
): { id: string } | { name: string } {
  const trimmedId = (network.id ?? '').trim().toLowerCase();
  if (DOCKER_NETWORK_ID_RE.test(trimmedId)) {
    return { id: trimmedId };
  }
  return { name: (network.name ?? '').trim() };
}

export function validateDockerVolumeCreateName(rawName: string): string | null {
  const trimmed = (rawName ?? '').trim();
  if (!trimmed) {
    return '请输入存储卷名称';
  }
  if (!DOCKER_RESOURCE_NAME_RE.test(trimmed)) {
    return '存储卷名称须以字母或数字开头，仅支持字母、数字、下划线、点或短横线（最长 128 位）';
  }
  return null;
}

function parseStrictIpv4ToInt(rawIp: string): number | null {
  const m = rawIp.match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/);
  if (!m) {
    return null;
  }
  const parts = [m[1], m[2], m[3], m[4]];
  let out = 0;
  for (const part of parts) {
    if (part.length > 1 && part.startsWith('0')) {
      return null;
    }
    const n = Number(part);
    if (!Number.isInteger(n) || n < 0 || n > 255) {
      return null;
    }
    out = ((out << 8) | n) >>> 0;
  }
  return out;
}

export function validateDockerNetworkCreateInput(input: {
  name: string;
  subnet: string;
  gateway: string;
}): string | null {
  const trimmedName = (input.name ?? '').trim();
  if (!trimmedName) {
    return '请输入网络名称';
  }
  if (!DOCKER_RESOURCE_NAME_RE.test(trimmedName)) {
    return '网络名称须以字母或数字开头，仅支持字母、数字、下划线、点或短横线（最长 128 位）';
  }
  if (DOCKER_SYSTEM_NETWORK_NAMES.has(trimmedName)) {
    return '该名称为 Docker / NAS 系统保留网络名，请更换其他名称';
  }

  const trimmedSubnet = (input.subnet ?? '').trim();
  const trimmedGateway = (input.gateway ?? '').trim();
  let subnetIpInt: number | null = null;
  let subnetMask: number | null = null;

  if (trimmedSubnet) {
    const cidrMatch = trimmedSubnet.match(/^([^/]+)\/(\d{1,2})$/);
    if (!cidrMatch || (cidrMatch[2].length > 1 && cidrMatch[2].startsWith('0'))) {
      return '子网必须为有效的 IPv4 CIDR 网段（如 172.28.0.0/16）';
    }
    const parsedIp = parseStrictIpv4ToInt(cidrMatch[1]);
    const prefix = Number(cidrMatch[2]);
    if (parsedIp === null || !Number.isInteger(prefix) || prefix < 0 || prefix > 32) {
      return '子网必须为有效的 IPv4 CIDR 网段（如 172.28.0.0/16）';
    }
    const mask = prefix === 0 ? 0 : (0xffffffff << (32 - prefix)) >>> 0;
    if ((parsedIp & (~mask >>> 0)) !== 0) {
      return '子网必须为有效的 IPv4 CIDR 网络地址（主机位须为 0，如 172.28.0.0/16）';
    }
    subnetIpInt = parsedIp;
    subnetMask = mask;
  }

  if (trimmedGateway) {
    if (!trimmedSubnet || subnetIpInt === null || subnetMask === null) {
      return '填写网关地址时必须同时填写包含它的 IPv4 CIDR 子网（如 172.28.0.0/16）';
    }
    const gwInt = parseStrictIpv4ToInt(trimmedGateway);
    if (gwInt === null) {
      return '网关必须为有效的 IPv4 地址（如 172.28.0.1）';
    }
    if ((gwInt & subnetMask) >>> 0 !== (subnetIpInt & subnetMask) >>> 0) {
      return '网关必须为指定 IPv4 子网内的地址';
    }
  }

  return null;
}

export function isProtectedDockerContainer(containerName: string): boolean {
  return containerName
    .split(',')
    .some((part) => part.trim().replace(/^\/+/, '').toLowerCase() === 'miot_central');
}

interface DockerContainersEmptyStatePresentation {
  state: 'unverified_snapshot' | 'verified_empty';
  testId: 'docker-live-empty-state' | 'docker-live-verified-empty-containers';
  message: string;
}

export function resolveDockerContainersEmptyState(
  liveSnapshotLoaded: boolean,
): DockerContainersEmptyStatePresentation {
  if (liveSnapshotLoaded) {
    return {
      state: 'verified_empty',
      testId: 'docker-live-verified-empty-containers',
      message: '已连接 Docker 守护进程 · 当前暂无容器实例（0 个容器）。',
    };
  }
  return {
    state: 'unverified_snapshot',
    testId: 'docker-live-empty-state',
    message: '尚未获取到 Docker 守护进程容器快照，请刷新重试或检查 Docker 服务状态。',
  };
}

export function sortDockerImages(
  images: readonly DockerImageItem[],
  sortOrder: DockerImageSortOrder,
): DockerImageItem[] {
  const copy = [...images];
  copy.sort((a, b) => {
    if (sortOrder === 'pulled_desc') {
      return b.pulledAtMs - a.pulledAtMs;
    }
    if (sortOrder === 'pulled_asc') {
      return a.pulledAtMs - b.pulledAtMs;
    }
    return b.createdAtMs - a.createdAtMs;
  });
  return copy;
}

export const HOST_PRIVILEGE_ENDPOINTS = {
  status: '/api/host-privilege',
  requestInit: '/api/host-privilege/request/init',
  requestConfirm: '/api/host-privilege/request/confirm',
  requestCancel: '/api/host-privilege/request/cancel',
  revokeInit: '/api/host-privilege/revoke/init',
  revokeCancel: '/api/host-privilege/revoke/cancel',
  pendingCancel: '/api/host-privilege/pending/cancel',
} as const;

export const HOST_PRIVILEGE_RISK_ACK_TEXT =
  '我已理解启用后会产生的权限变化，知晓该操作可能带来的风险，并自愿承担由此可能导致的不利后果';

export type DockerLogTailOption = '100' | '200' | '500';
export const DEFAULT_DOCKER_LOG_TAIL: DockerLogTailOption = '200';
export const DOCKER_LOG_TAIL_OPTIONS: ReadonlyArray<{ id: string; label: string; testId: string }> = [
  { id: '100', label: '100 行', testId: 'docker-logs-tail-100' },
  { id: '200', label: '200 行', testId: 'docker-logs-tail-200' },
  { id: '500', label: '500 行', testId: 'docker-logs-tail-500' },
];

export type DockerTabRefreshScope = 'overview' | 'images' | 'topology';

export function resolveDockerTabRefreshScope(
  activeTab: 'containers' | 'images' | 'compose' | 'volumes',
  liveSnapshotLoaded: boolean,
): DockerTabRefreshScope {
  if (!liveSnapshotLoaded) {
    return 'overview';
  }
  if (activeTab === 'images') {
    return 'images';
  }
  if (activeTab === 'volumes') {
    return 'topology';
  }
  return 'overview';
}

export function resolveDockerContainerRemoveEligibility(
  container: Pick<DockerContainerItem, 'name' | 'state' | 'protectedSystem' | 'managedByHub'>,
): { allowed: boolean; reason: string } {
  if (container.protectedSystem || isProtectedDockerContainer(container.name)) {
    return {
      allowed: false,
      reason: '系统核心容器 miot_central 受保护，禁止删除',
    };
  }
  if (container.state !== 'exited') {
    return {
      allowed: false,
      reason: '容器正在运行，请先停止后再删除',
    };
  }
  return { allowed: true, reason: '' };
}

export function normalizeDockerContainersList(raw: unknown): DockerContainerItem[] | null {
  if (!Array.isArray(raw)) {
    return null;
  }
  return normalizeDockerOverviewPayload({ containers: raw })?.containers ?? null;
}

export function normalizeDockerImagesList(raw: unknown): DockerImageItem[] | null {
  if (!Array.isArray(raw)) {
    return null;
  }
  return normalizeDockerOverviewPayload({ containers: [], images: raw })?.images ?? null;
}

export function formatDigestTrustLabel(trustSource?: DockerComposeDigestTrustSource | null): string {
  switch (trustSource) {
    case 'official_trusted':
      return '官方可信 SHA-256';
    case 'host_privileged_user_sha256':
      return '宿主级用户提供 SHA-256（仅校验一致性）';
    case 'host_privileged_recorded_sha256':
      return '宿主级自动记录 SHA-256（未独立验证发布者）';
    case 'untrusted':
      return '未通过可信校验';
    default:
      return '';
  }
}

export interface DockerLiveSnapshotSeed {
  containers: DockerContainerItem[];
  images?: DockerImageItem[];
  volumes?: DockerVolumeItem[];
  networks?: DockerNetworkItem[];
  composeStacks?: DockerComposeStackItem[];
  unconfirmedComposeDeployments?: DockerUnconfirmedComposeDeploymentItem[];
  pendingContainerUpgrades?: DockerPendingContainerUpgradeItem[];
  composeEngine?: DockerComposeEngineStatus | null;
  hostPrivilege?: DockerHostPrivilegeStatus | null;
}

export type DockerTopologyRemoveTarget =
  | { kind: 'volume'; volume: DockerVolumeItem }
  | { kind: 'network'; network: DockerNetworkItem };

