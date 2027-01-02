export type DownloadSpeedMode = 'default' | 'alternative' | 'unknown';
export type DownloadScheduledSpeedMode = 'default' | 'alternative';
export type DownloadSpeedScheduleSyncStatus = 'synced' | 'pending' | 'error';

export interface DownloadSpeedLimits {
  downloadLimitMib: number;
  uploadLimitMib: number;
}

export interface DownloadSpeedScheduleWindow {
  day: number;
  startHour: number;
  endHour: number;
}

export interface DownloadSpeedSchedule {
  enabled: boolean;
  altDownloadLimitMib: number;
  altUploadLimitMib: number;
  windows: DownloadSpeedScheduleWindow[];
}

export interface DownloadSpeedStatusSnapshot {
  downloadLimitMib: number;
  uploadLimitMib: number;
  speedSchedule: DownloadSpeedSchedule;
  activeSpeedMode: DownloadSpeedMode;
  effectiveSpeedLimits: DownloadSpeedLimits | null;
  scheduledSpeedMode: DownloadScheduledSpeedMode;
  scheduledSpeedLimits: DownloadSpeedLimits;
  speedScheduleSyncStatus: DownloadSpeedScheduleSyncStatus;
  speedScheduleError: string | null;
}

export interface DownloadSpeedStatusPayloadLike {
  speedLimits?: {
    downloadLimitMib?: number;
    uploadLimitMib?: number;
  };
  speedSchedule?: unknown;
  activeSpeedMode?: unknown;
  effectiveSpeedLimits?: {
    downloadLimitMib?: number;
    uploadLimitMib?: number;
  } | null;
  scheduledSpeedMode?: unknown;
  scheduledSpeedLimits?: {
    downloadLimitMib?: number;
    uploadLimitMib?: number;
  };
  speedScheduleSyncStatus?: unknown;
  speedScheduleError?: unknown;
}

export function createInitialDownloadSpeedStatus(
  defaultDownloadMib: number,
  defaultUploadMib: number,
): DownloadSpeedStatusSnapshot {
  const defaultLimits = {
    downloadLimitMib: defaultDownloadMib,
    uploadLimitMib: defaultUploadMib,
  };
  return {
    downloadLimitMib: defaultDownloadMib,
    uploadLimitMib: defaultUploadMib,
    speedSchedule: normalizeDownloadSpeedSchedule(null, defaultDownloadMib, defaultUploadMib),
    activeSpeedMode: 'default',
    effectiveSpeedLimits: { ...defaultLimits },
    scheduledSpeedMode: 'default',
    scheduledSpeedLimits: { ...defaultLimits },
    speedScheduleSyncStatus: 'synced',
    speedScheduleError: null,
  };
}

export function mergeDownloadSpeedStatusSnapshot(
  prev: DownloadSpeedStatusSnapshot,
  payload: DownloadSpeedStatusPayloadLike | null | undefined,
): DownloadSpeedStatusSnapshot {
  if (!payload || typeof payload !== 'object') {
    return prev;
  }
  const downloadLimitMib =
    typeof payload.speedLimits?.downloadLimitMib === 'number' && Number.isFinite(payload.speedLimits.downloadLimitMib)
      ? payload.speedLimits.downloadLimitMib
      : prev.downloadLimitMib;
  const uploadLimitMib =
    typeof payload.speedLimits?.uploadLimitMib === 'number' && Number.isFinite(payload.speedLimits.uploadLimitMib)
      ? payload.speedLimits.uploadLimitMib
      : prev.uploadLimitMib;
  const speedSchedule =
    payload.speedSchedule !== undefined
      ? normalizeDownloadSpeedSchedule(payload.speedSchedule, downloadLimitMib, uploadLimitMib)
      : prev.speedSchedule;
  const activeSpeedMode: DownloadSpeedMode =
    payload.activeSpeedMode === 'alternative' ||
    payload.activeSpeedMode === 'default' ||
    payload.activeSpeedMode === 'unknown'
      ? payload.activeSpeedMode
      : prev.activeSpeedMode;
  const fallbackEffective: DownloadSpeedLimits =
    activeSpeedMode === 'alternative' && speedSchedule.enabled
      ? {
          downloadLimitMib: speedSchedule.altDownloadLimitMib,
          uploadLimitMib: speedSchedule.altUploadLimitMib,
        }
      : { downloadLimitMib, uploadLimitMib };
  let effectiveSpeedLimits: DownloadSpeedLimits | null;
  if (payload.effectiveSpeedLimits === null || activeSpeedMode === 'unknown') {
    effectiveSpeedLimits = null;
  } else if (
    payload.effectiveSpeedLimits &&
    typeof payload.effectiveSpeedLimits === 'object'
  ) {
    effectiveSpeedLimits = {
      downloadLimitMib:
        typeof payload.effectiveSpeedLimits.downloadLimitMib === 'number' &&
        Number.isFinite(payload.effectiveSpeedLimits.downloadLimitMib)
          ? payload.effectiveSpeedLimits.downloadLimitMib
          : fallbackEffective.downloadLimitMib,
      uploadLimitMib:
        typeof payload.effectiveSpeedLimits.uploadLimitMib === 'number' &&
        Number.isFinite(payload.effectiveSpeedLimits.uploadLimitMib)
          ? payload.effectiveSpeedLimits.uploadLimitMib
          : fallbackEffective.uploadLimitMib,
    };
  } else if (
    payload.effectiveSpeedLimits === undefined &&
    prev.effectiveSpeedLimits === null &&
    payload.activeSpeedMode === undefined
  ) {
    effectiveSpeedLimits = null;
  } else {
    effectiveSpeedLimits = fallbackEffective;
  }
  const scheduledSpeedMode: DownloadScheduledSpeedMode =
    payload.scheduledSpeedMode === 'alternative' || payload.scheduledSpeedMode === 'default'
      ? payload.scheduledSpeedMode
      : activeSpeedMode === 'alternative'
        ? 'alternative'
        : 'default';
  const fallbackScheduled: DownloadSpeedLimits =
    effectiveSpeedLimits ??
    (scheduledSpeedMode === 'alternative' && speedSchedule.enabled
      ? {
          downloadLimitMib: speedSchedule.altDownloadLimitMib,
          uploadLimitMib: speedSchedule.altUploadLimitMib,
        }
      : { downloadLimitMib, uploadLimitMib });
  const scheduledSpeedLimits: DownloadSpeedLimits = {
    downloadLimitMib:
      typeof payload.scheduledSpeedLimits?.downloadLimitMib === 'number' &&
      Number.isFinite(payload.scheduledSpeedLimits.downloadLimitMib)
        ? payload.scheduledSpeedLimits.downloadLimitMib
        : fallbackScheduled.downloadLimitMib,
    uploadLimitMib:
      typeof payload.scheduledSpeedLimits?.uploadLimitMib === 'number' &&
      Number.isFinite(payload.scheduledSpeedLimits.uploadLimitMib)
        ? payload.scheduledSpeedLimits.uploadLimitMib
        : fallbackScheduled.uploadLimitMib,
  };
  const speedScheduleSyncStatus: DownloadSpeedScheduleSyncStatus =
    payload.speedScheduleSyncStatus === 'synced' ||
    payload.speedScheduleSyncStatus === 'pending' ||
    payload.speedScheduleSyncStatus === 'error'
      ? payload.speedScheduleSyncStatus
      : 'synced';
  const speedScheduleError =
    typeof payload.speedScheduleError === 'string' && payload.speedScheduleError.trim().length > 0
      ? payload.speedScheduleError.trim()
      : null;

  return {
    downloadLimitMib,
    uploadLimitMib,
    speedSchedule,
    activeSpeedMode,
    effectiveSpeedLimits,
    scheduledSpeedMode,
    scheduledSpeedLimits,
    speedScheduleSyncStatus,
    speedScheduleError,
  };
}

export function normalizeDownloadSpeedSchedule(
  raw: unknown,
  fallbackDownloadMib: number,
  fallbackUploadMib: number,
): DownloadSpeedSchedule {
  const defaultAltDl = Math.max(5, Math.min(500, Math.floor(fallbackDownloadMib / 2)));
  const defaultAltUl = Math.max(1, Math.min(200, Math.max(1, Math.floor(fallbackUploadMib / 2))));
  if (!raw || typeof raw !== 'object') {
    return {
      enabled: false,
      altDownloadLimitMib: defaultAltDl,
      altUploadLimitMib: defaultAltUl,
      windows: [],
    };
  }
  const obj = raw as Record<string, unknown>;
  const rawAltDl = typeof obj.altDownloadLimitMib === 'number' && Number.isFinite(obj.altDownloadLimitMib)
    ? Math.round(obj.altDownloadLimitMib)
    : defaultAltDl;
  const rawAltUl = typeof obj.altUploadLimitMib === 'number' && Number.isFinite(obj.altUploadLimitMib)
    ? Math.round(obj.altUploadLimitMib)
    : defaultAltUl;
  const windows: DownloadSpeedScheduleWindow[] = [];
  if (Array.isArray(obj.windows)) {
    for (const item of obj.windows) {
      if (!item || typeof item !== 'object') continue;
      const w = item as Record<string, unknown>;
      const day = typeof w.day === 'number' ? Math.trunc(w.day) : -1;
      const startHour = typeof w.startHour === 'number' ? Math.trunc(w.startHour) : -1;
      const endHour = typeof w.endHour === 'number' ? Math.trunc(w.endHour) : -1;
      if (day >= 0 && day <= 6 && startHour >= 0 && startHour <= 23 && endHour >= 1 && endHour <= 24 && startHour < endHour) {
        windows.push({ day, startHour, endHour });
      }
    }
  }
  return {
    enabled: Boolean(obj.enabled),
    altDownloadLimitMib: Math.max(5, Math.min(500, rawAltDl)),
    altUploadLimitMib: Math.max(1, Math.min(200, rawAltUl)),
    windows,
  };
}

export function scheduleWindowsToHourGrid(
  windows: readonly DownloadSpeedScheduleWindow[],
): boolean[][] {
  const grid = Array.from({ length: 7 }, () => Array<boolean>(24).fill(false));
  for (const w of windows) {
    if (w.day < 0 || w.day > 6) continue;
    const start = Math.max(0, Math.min(23, Math.trunc(w.startHour)));
    const end = Math.max(start, Math.min(24, Math.trunc(w.endHour)));
    for (let h = start; h < end; h += 1) {
      grid[w.day][h] = true;
    }
  }
  return grid;
}

export function hourGridToScheduleWindows(
  grid: readonly (readonly boolean[])[],
): DownloadSpeedScheduleWindow[] {
  const windows: DownloadSpeedScheduleWindow[] = [];
  for (let day = 0; day < 7; day += 1) {
    const row = grid[day] ?? [];
    let start: number | null = null;
    for (let h = 0; h <= 24; h += 1) {
      const active = h < 24 && Boolean(row[h]);
      if (active && start === null) {
        start = h;
      } else if (!active && start !== null) {
        windows.push({ day, startHour: start, endHour: h });
        start = null;
      }
    }
  }
  return windows;
}
