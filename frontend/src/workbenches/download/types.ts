import type { DownloadOrphanTaskItem, DownloadTaskItem } from './model';
import type { DownloadSpeedStatusPayloadLike } from './speedScheduleModel';

export type DownloadProviderId = 'qbittorrent' | 'motrix';

export interface DownloadWorkbenchProps {
  providerId: DownloadProviderId;
}

export interface LiveDownloadStatusPayload extends DownloadSpeedStatusPayloadLike {
  ok?: boolean;
  providerId?: string;
  poolReady?: boolean;
  tasks?: DownloadTaskItem[];
  orphanTasks?: DownloadOrphanTaskItem[];
  directories?: string[];
  operations?: unknown[];
  error?: string;
}

export interface LiveDownloadSchedulePayload extends DownloadSpeedStatusPayloadLike {
  ok?: boolean;
  error?: string;
}

export interface LiveDownloadOrphanClearPayload {
  ok?: boolean;
  clearedCount?: number;
  cleanedFilesCount?: number;
  tempCleanupSkipped?: boolean;
  orphanTasks?: DownloadOrphanTaskItem[];
  error?: string;
}

export interface LiveDownloadDirectoriesPayload {
  ok?: boolean;
  path?: string;
  directories?: string[];
  error?: string;
}

export interface LiveDownloadActionPayload {
  ok?: boolean;
  deletedTaskId?: string;
  deferredEngineCancel?: boolean;
  deferredFileCleanup?: boolean;
  fileCleanupSkipped?: boolean;
  unverifiedFilesKept?: number;
  task?: DownloadTaskItem;
  speedLimits?: {
    downloadLimitMib?: number;
    uploadLimitMib?: number;
  };
  error?: string;
}

export interface DownloadLiveStatusFetchSummary {
  statusOk: boolean;
  engineOk: boolean;
}

export interface DownloadLiveStatusFetchHandlers<TStatus, TEngine> {
  request: AbortController;
  isCurrentRequest: () => boolean;
  isMounted: () => boolean;
  fetchStatus: (signal: AbortSignal) => Promise<TStatus>;
  fetchEngine: (signal: AbortSignal) => Promise<TEngine>;
  onStatusResolved: (res: TStatus) => boolean;
  onStatusRejected?: (reason: unknown) => void;
  onTaskListSettled: () => void;
  onEngineResolved: (res: TEngine) => boolean | void;
  onEngineRejected?: (reason: unknown) => void;
  onSummary?: (summary: DownloadLiveStatusFetchSummary) => void;
  onAllSettled: () => void;
}

export const WEEKDAY_LABELS = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'] as const;

export const DEFAULT_ENGINE_IMAGES: Record<DownloadProviderId, string> = {
  qbittorrent: 'lscr.io/linuxserver/qbittorrent:5.2.3_v2.0.14-ls474',
  motrix: 'ghcr.io/agalwood/motrix-server:2.0.0-beta.40',
};

export async function readFileAsBase64(file: File): Promise<string> {
  const buf = await file.arrayBuffer();
  const bytes = new Uint8Array(buf);
  let binary = '';
  const chunkSize = 0x8000;
  for (let i = 0; i < bytes.length; i += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunkSize));
  }
  return btoa(binary);
}

export async function runDownloadLiveStatusFetch<TStatus, TEngine>(
  handlers: DownloadLiveStatusFetchHandlers<TStatus, TEngine>,
): Promise<boolean> {
  const {
    request,
    isCurrentRequest,
    isMounted,
    fetchStatus,
    fetchEngine,
    onStatusResolved,
    onStatusRejected,
    onTaskListSettled,
    onEngineResolved,
    onEngineRejected,
    onSummary,
    onAllSettled,
  } = handlers;

  const isStale = () =>
    request.signal.aborted || !isMounted() || !isCurrentRequest();

  try {
    const statusPromise = fetchStatus(request.signal);
    const enginePromise = fetchEngine(request.signal);

    const handleStatus = async (): Promise<boolean> => {
      try {
        const statusRes = await statusPromise;
        if (isStale()) {
          return false;
        }
        return onStatusResolved(statusRes);
      } catch (err) {
        if (!isStale()) {
          onStatusRejected?.(err);
        }
        return false;
      } finally {
        if (!isStale()) {
          onTaskListSettled();
        }
      }
    };

    const handleEngine = async (): Promise<boolean> => {
      try {
        const engineRes = await enginePromise;
        if (isStale()) {
          return false;
        }
        const resolved = onEngineResolved(engineRes);
        return resolved === undefined ? true : resolved;
      } catch (err) {
        if (!isStale()) {
          onEngineRejected?.(err);
        }
        return false;
      }
    };

    const [statusSettled, engineSettled] = await Promise.allSettled([
      handleStatus(),
      handleEngine(),
    ]);
    if (isStale()) {
      return false;
    }
    const statusOk = statusSettled.status === 'fulfilled' && statusSettled.value;
    const engineOk = engineSettled.status === 'fulfilled' && engineSettled.value;
    onSummary?.({ statusOk, engineOk });
    return statusOk;
  } finally {
    if (isCurrentRequest()) {
      onAllSettled();
    }
  }
}
