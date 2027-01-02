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
