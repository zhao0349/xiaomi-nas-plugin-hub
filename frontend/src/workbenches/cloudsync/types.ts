import type {
  CloudSyncAccountProfile,
  CloudSyncExceptionType,
  CloudSyncLogoutFailureType,
  CloudSyncTask,
  CloudSyncViewPhase,
} from '../../lib/pluginWorkbenches';

export const CLOUDSYNC_TASK_POLL_INTERVAL_MS = 2500;

export function hasActiveCloudSyncTasks(
  tasks: ReadonlyArray<{ status?: string }>,
): boolean {
  return tasks.some(
    (task) =>
      task.status === 'queued' ||
      task.status === 'transferring' ||
      task.status === 'confirming',
  );
}

export interface LiveCloudSyncStatusPayload {
  ok?: boolean;
  providerId?: string;
  poolReady?: boolean;
  phase?: CloudSyncViewPhase;
  savedAppId?: string;
  sessionEpoch?: number;
  qrCodeToken?: string | null;
  qrUrl?: string | null;
  qrExpired?: boolean;
  activeAccount?: Partial<CloudSyncAccountProfile> | null;
  tasks?: CloudSyncTask[];
  exceptionType?: CloudSyncExceptionType | null;
  reconciliationStatus?: 'confirmed_logged_out' | 'confirmed_connected' | 'unavailable';
  cleanupIncomplete?: boolean;
  pollStatus?: 'pending' | 'expired' | 'authorized' | 'stale';
  logoutFailure?: CloudSyncLogoutFailureType | string;
  error?: string;
  errorCode?: string;
}

export interface LiveCloudDirectoriesPayload {
  ok?: boolean;
  path?: string;
  directories?: string[];
  error?: string;
}

export interface LiveCloudTaskActionPayload {
  ok?: boolean;
  task?: CloudSyncTask;
  sessionEpoch?: number;
  error?: string;
}

export function isValidCloudPhase(val: unknown): val is CloudSyncViewPhase {
  return (
    val === 'unconfigured' ||
    val === 'changing_app_id' ||
    val === 'qr_connecting' ||
    val === 'connected' ||
    val === 'exception'
  );
}

export function normalizeLiveAccount(
  rawAccount: Partial<CloudSyncAccountProfile> | null | undefined,
): CloudSyncAccountProfile | null {
  if (!rawAccount || typeof rawAccount.accountId !== 'string' || !rawAccount.accountId) {
    return null;
  }
  return {
    accountId: rawAccount.accountId,
    accountName:
      typeof rawAccount.accountName === 'string' ? rawAccount.accountName : rawAccount.accountId,
    quotaUsedText: typeof rawAccount.quotaUsedText === 'string' ? rawAccount.quotaUsedText : '—',
    quotaTotalText: typeof rawAccount.quotaTotalText === 'string' ? rawAccount.quotaTotalText : '—',
    completedPaths: Array.isArray(rawAccount.completedPaths) ? rawAccount.completedPaths : [],
  };
}

export function applyCloudSyncServerStatusToState<
  TState extends {
    phase: CloudSyncViewPhase;
    savedAppId: string;
    appIdInput: string;
    knownAccounts: Record<string, CloudSyncAccountProfile>;
    tasksByAccountId: Record<string, CloudSyncTask[]>;
    logoutModalOpen: boolean;
    logoutFailure: CloudSyncLogoutFailureType | null;
  },
>(
  prev: TState,
  payload: LiveCloudSyncStatusPayload,
  nextAccount: CloudSyncAccountProfile | null,
  nextTasks: CloudSyncTask[],
  opts?: { preserveAppIdInput?: boolean },
): TState {
  const nextPhase: CloudSyncViewPhase = isValidCloudPhase(payload.phase)
    ? payload.phase
    : 'unconfigured';
  const nextSavedAppId = typeof payload.savedAppId === 'string' ? payload.savedAppId : '';
  const nextKnown = nextAccount
    ? { ...prev.knownAccounts, [nextAccount.accountId]: nextAccount }
    : prev.knownAccounts;
  const nextTasksByAcct = nextAccount
    ? { ...prev.tasksByAccountId, [nextAccount.accountId]: nextTasks }
    : prev.tasksByAccountId;
  const keepModalOpen = nextPhase === 'connected' && prev.logoutModalOpen;
  return {
    ...prev,
    phase: nextPhase,
    savedAppId: nextSavedAppId,
    appIdInput:
      opts?.preserveAppIdInput && prev.phase === 'changing_app_id'
        ? prev.appIdInput
        : nextSavedAppId || prev.appIdInput,
    appIdVerifyError: null,
    isVerifyingAppId: false,
    qrCodeToken: typeof payload.qrCodeToken === 'string' ? payload.qrCodeToken : '',
    qrExpired: Boolean(payload.qrExpired),
    activeAccount: nextAccount,
    knownAccounts: nextKnown,
    tasksByAccountId: nextTasksByAcct,
    exceptionType: payload.exceptionType ?? null,
    logoutModalOpen: keepModalOpen ? prev.logoutModalOpen : false,
    logoutBusy: false,
    logoutFailure: keepModalOpen ? prev.logoutFailure : null,
  };
}
