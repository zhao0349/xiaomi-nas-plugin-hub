export type DeveloperModeState = 'DISABLED' | 'PENDING' | 'ENABLED';

export const DEVELOPER_MODE_CLI_BASE =
  'cd /data/plugin/plugin-hub/current && python3 -m hub.developer_mode';

export interface DeveloperModeStatus {
  state: DeveloperModeState;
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

export class DeveloperModeApiError extends Error {
  readonly code?: string;
  readonly status?: number;

  constructor(message: string, opts?: { code?: string; status?: number }) {
    super(message);
    this.name = 'DeveloperModeApiError';
    this.code = opts?.code;
    this.status = opts?.status;
  }
}

export function extractApiErrorCode(err: unknown): string | undefined {
  if (err instanceof DeveloperModeApiError && typeof err.code === 'string' && err.code.trim()) {
    return err.code.trim();
  }
  if (err && typeof err === 'object' && 'code' in err) {
    const raw = (err as { code?: unknown }).code;
    if (typeof raw === 'string' && raw.trim()) {
      return raw.trim();
    }
  }
  return undefined;
}

function normalizeOptionalFiniteNumber(raw: unknown): number | null {
  if (raw === null || raw === undefined) {
    return null;
  }
  const num = Number(raw);
  return Number.isFinite(num) ? num : null;
}

export function normalizeDeveloperModePayload(raw: unknown): DeveloperModeStatus | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  const rawState = String(obj.state ?? 'DISABLED').trim().toUpperCase();
  const state: DeveloperModeState =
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
        : `${DEVELOPER_MODE_CLI_BASE} approve --code <CODE>`,
    sshRequestCommand:
      typeof obj.sshRequestCommand === 'string' && obj.sshRequestCommand.trim()
        ? obj.sshRequestCommand
        : `${DEVELOPER_MODE_CLI_BASE} request`,
    sshRevokeCommand:
      typeof obj.sshRevokeCommand === 'string' && obj.sshRevokeCommand.trim()
        ? obj.sshRevokeCommand
        : `${DEVELOPER_MODE_CLI_BASE} revoke`,
  };
}

export function isDeveloperModeStateConflict(errorCode: string | null | undefined): boolean {
  return (
    errorCode === 'DEVELOPER_MODE_ALREADY_PENDING' ||
    errorCode === 'DEVELOPER_MODE_ALREADY_ENABLED' ||
    errorCode === 'DEVELOPER_MODE_NOT_ENABLED' ||
    errorCode === 'DEVELOPER_MODE_ENABLED_REQUIRES_REVOKE'
  );
}

export function isDeveloperModeChallengeInvalidatedError(
  errorCode: string | null | undefined,
): boolean {
  return (
    errorCode === 'DEVELOPER_MODE_CHALLENGE_INVALID' ||
    errorCode === 'DEVELOPER_MODE_CHALLENGE_EXPIRED' ||
    isDeveloperModeStateConflict(errorCode)
  );
}

export function formatDeveloperModeExpiry(
  status: Pick<DeveloperModeStatus, 'expiresAtMs'>,
): string {
  if (!status.expiresAtMs) {
    return '长期有效（直至手动关闭）';
  }
  try {
    const formatted = new Date(status.expiresAtMs).toLocaleString('zh-CN', { hour12: false });
    return `临时有效期至 ${formatted}`;
  } catch {
    return '临时有效';
  }
}
