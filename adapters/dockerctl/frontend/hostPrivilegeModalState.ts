import type { DockerHostPrivilegeChallenge } from '../../../frontend/src/lib/hostPrivilegeChallenge';
import type {
  DockerHostPrivilegeConfirmPayload,
  DockerHostPrivilegeStatus,
} from './hostPrivilegeModel';
import type { ComposeSubmittedDraftSnapshot } from './composeDraftState';

export interface HostPrivChallengeModalState {
  open: boolean;
  loading: boolean;
  challenge: DockerHostPrivilegeChallenge | null;
  countdownEndMs: number;
  expireAtMs: number;
  countdownRemainingSec: number;
  expired: boolean;
  invalidated: boolean;
  submitting: boolean;
  error: string | null;
}

export interface HostPrivRequestModalState extends HostPrivChallengeModalState {
  checkboxChecked: boolean;
  confirmSending: boolean;
  confirmAcked: boolean;
}

export interface HostPrivRevokeModalState extends HostPrivChallengeModalState {
  triggerElementId?: string;
}

export type HostPrivSyncReason = 'manual' | 'silent' | 'expiry' | 'conflict';
export type HostPrivSyncUiMode = 'idle' | 'manual' | 'expiry';

export interface HostPrivConfirmState {
  payload: DockerHostPrivilegeConfirmPayload;
  stackName?: string;
  yaml?: string;
  envPayload?: Array<{ key: string; value: string; keepExisting?: boolean }>;
  submittedDraft?: ComposeSubmittedDraftSnapshot;
  customUrl?: string;
  customSha256?: string;
}

function createClosedChallengeModalBase(): HostPrivChallengeModalState {
  return {
    open: false,
    loading: false,
    challenge: null,
    countdownEndMs: 0,
    expireAtMs: 0,
    countdownRemainingSec: 0,
    expired: false,
    invalidated: false,
    submitting: false,
    error: null,
  };
}

export function createClosedRequestModalState(): HostPrivRequestModalState {
  return {
    ...createClosedChallengeModalBase(),
    checkboxChecked: false,
    confirmSending: false,
    confirmAcked: false,
  };
}

export function createClosedRevokeModalState(): HostPrivRevokeModalState {
  return {
    ...createClosedChallengeModalBase(),
    triggerElementId: undefined,
  };
}

export function formatHostPrivilegeRequestSubmitLabel(
  modal: Pick<HostPrivRequestModalState, 'loading' | 'submitting' | 'countdownRemainingSec'>,
): string {
  if (modal.loading) {
    return '正在准备申请…';
  }
  if (modal.submitting) {
    return '正在提交申请…';
  }
  if (modal.countdownRemainingSec > 0) {
    return `确认申请 (${modal.countdownRemainingSec}s)`;
  }
  return '确认申请';
}

export function formatHostPrivilegeRevokeSubmitLabel(
  modal: Pick<HostPrivRevokeModalState, 'loading' | 'submitting' | 'countdownRemainingSec'>,
): string {
  if (modal.loading) {
    return '正在准备…';
  }
  if (modal.submitting) {
    return '正在关闭…';
  }
  if (modal.countdownRemainingSec > 0) {
    return `确认关闭 (${modal.countdownRemainingSec}s)`;
  }
  return '确认关闭';
}

export function formatHostPrivilegeSyncNotice(params: {
  reason: HostPrivSyncReason;
  prevState: DockerHostPrivilegeStatus['state'] | null;
  nextHp: DockerHostPrivilegeStatus;
}): string | null | undefined {
  const { reason, prevState, nextHp } = params;
  if (reason === 'conflict') {
    return undefined;
  }
  if (prevState === 'PENDING' && nextHp.state === 'ENABLED') {
    return '检测到宿主级权限已通过 root SSH 批准开启。';
  }
  if (prevState === 'PENDING' && nextHp.state === 'DISABLED') {
    if (reason === 'expiry') {
      return '宿主级权限 SSH 授权码已过期，当前维持普通编排模式。';
    }
    if (reason === 'silent') {
      return '宿主级权限待审批申请已过期或取消，当前维持普通编排模式。';
    }
    if (reason === 'manual') {
      return '当前没有待审批的宿主级权限申请，维持普通编排模式。';
    }
  }
  if (reason === 'manual' && nextHp.state === 'PENDING') {
    return `已刷新状态，当前仍等待 root SSH 批准（剩余有效期 ${nextHp.pendingRemainingSec} 秒）。`;
  }
  return null;
}
