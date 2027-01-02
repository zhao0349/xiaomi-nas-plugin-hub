import { normalizeOptionalFiniteNumber } from './commonUtils';

export type RootApprovalState = 'DISABLED' | 'PENDING' | 'ENABLED';
export type RootApprovalChallengeKind = 'request' | 'revoke';
export type RootApprovalSyncReason = 'initial' | 'manual' | 'silent' | 'expiry' | 'conflict';
export type RootApprovalSyncUiMode = 'idle' | 'initial' | 'manual' | 'expiry';

export const ROOT_APPROVAL_REQUEST_COUNTDOWN_SEC = 3;
export const ROOT_APPROVAL_REVOKE_COUNTDOWN_SEC = 1;
export const ROOT_APPROVAL_PENDING_CALIBRATION_INTERVAL_MS = 30_000;
export const ROOT_APPROVAL_PENDING_FOCUS_COOLDOWN_MS = 3_000;

export interface RootApprovalDefaultCommands {
  approve: string;
  request: string;
  revoke: string;
}

export interface RootApprovalStatus {
  state: RootApprovalState;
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

export interface RootApprovalChallenge {
  kind: RootApprovalChallengeKind;
  challengeId: string;
  nonce: string;
  issuedAtMs: number;
  expiresAtMs: number;
  ttlSec: number;
  minDelaySec: number;
}

export interface RootApprovalChallengeTriplet {
  challengeId: string;
  nonce: string;
  issuedAtMs: number;
}

export function normalizeRootApprovalPayload(
  raw: unknown,
  defaultCommands: RootApprovalDefaultCommands,
): RootApprovalStatus | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  const rawState = String(obj.state ?? 'DISABLED').trim().toUpperCase();
  const state: RootApprovalState =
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
        : defaultCommands.approve,
    sshRequestCommand:
      typeof obj.sshRequestCommand === 'string' && obj.sshRequestCommand.trim()
        ? obj.sshRequestCommand
        : defaultCommands.request,
    sshRevokeCommand:
      typeof obj.sshRevokeCommand === 'string' && obj.sshRevokeCommand.trim()
        ? obj.sshRevokeCommand
        : defaultCommands.revoke,
  };
}

export function normalizeRootApprovalChallenge(
  raw: unknown,
  expectedKind: RootApprovalChallengeKind,
): RootApprovalChallenge | null {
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

export function buildRootApprovalChallengeTriplet(
  challenge: RootApprovalChallenge,
): RootApprovalChallengeTriplet {
  return {
    challengeId: challenge.challengeId,
    nonce: challenge.nonce,
    issuedAtMs: challenge.issuedAtMs,
  };
}

export function isRootApprovalStateConflict(
  errorCode: string | null | undefined,
  prefix: string,
): boolean {
  if (!errorCode) {
    return false;
  }
  return (
    errorCode === `${prefix}_ALREADY_PENDING` ||
    errorCode === `${prefix}_ALREADY_ENABLED` ||
    errorCode === `${prefix}_NOT_ENABLED` ||
    errorCode === `${prefix}_ENABLED_REQUIRES_REVOKE`
  );
}

export function isRootApprovalChallengeInvalidatedError(
  errorCode: string | null | undefined,
  prefix: string,
): boolean {
  if (!errorCode) {
    return false;
  }
  return (
    errorCode === `${prefix}_CHALLENGE_INVALID` ||
    errorCode === `${prefix}_CHALLENGE_EXPIRED` ||
    isRootApprovalStateConflict(errorCode, prefix)
  );
}

export function computeChallengeRemainingSec(nowMs: number, targetMs: number): number {
  if (!Number.isFinite(nowMs) || !Number.isFinite(targetMs) || targetMs <= nowMs) {
    return 0;
  }
  return Math.max(0, Math.ceil((targetMs - nowMs) / 1000));
}

export function computeRootApprovalPendingDeadlineMs(
  status: Pick<RootApprovalStatus, 'state' | 'pendingRemainingSec'> | null | undefined,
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

export function computeRootApprovalPendingRemainingSec(
  nowMs: number,
  deadlineMs: number | null,
): number {
  if (deadlineMs === null) {
    return 0;
  }
  return computeChallengeRemainingSec(nowMs, deadlineMs);
}

export function canSubmitRootApprovalRequest(params: {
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

export function canSubmitRootApprovalRevoke(params: {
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
