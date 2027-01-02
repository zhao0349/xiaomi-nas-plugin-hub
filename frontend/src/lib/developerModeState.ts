import {
  isRootApprovalChallengeInvalidatedError,
  isRootApprovalStateConflict,
  normalizeRootApprovalPayload,
  type RootApprovalState,
  type RootApprovalStatus,
} from './rootApprovalState';

export type DeveloperModeState = RootApprovalState;

export const DEVELOPER_MODE_CLI_BASE =
  'cd /data/plugin/plugin-hub/current && python3 -m hub.developer_mode';

export type DeveloperModeStatus = RootApprovalStatus;

const DEVELOPER_MODE_DEFAULT_COMMANDS = {
  approve: `${DEVELOPER_MODE_CLI_BASE} approve --code <CODE>`,
  request: `${DEVELOPER_MODE_CLI_BASE} request`,
  revoke: `${DEVELOPER_MODE_CLI_BASE} revoke`,
};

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

export function normalizeDeveloperModePayload(raw: unknown): DeveloperModeStatus | null {
  return normalizeRootApprovalPayload(raw, DEVELOPER_MODE_DEFAULT_COMMANDS);
}

export function isDeveloperModeStateConflict(errorCode: string | null | undefined): boolean {
  return isRootApprovalStateConflict(errorCode, 'DEVELOPER_MODE');
}

export function isDeveloperModeChallengeInvalidatedError(
  errorCode: string | null | undefined,
): boolean {
  return isRootApprovalChallengeInvalidatedError(errorCode, 'DEVELOPER_MODE');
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
