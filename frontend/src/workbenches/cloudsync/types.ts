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

export type CloudSyncTaskFormField =
  | 'name'
  | 'nasPath'
  | 'cloudPath'
  | 'maxFileSize'
  | 'uploadLimit'
  | 'downloadLimit';

export function isValidCloudPhase(val: unknown): val is CloudSyncViewPhase {
  return (
    val === 'unconfigured' ||
    val === 'changing_app_id' ||
    val === 'qr_connecting' ||
    val === 'connected' ||
    val === 'exception'
  );
}
