import type {
  NvrCameraDraft,
  NvrCameraItem,
  NvrLiveGridPage,
  NvrPlaybackEntry,
  NvrRtspPasswordPolicy,
} from './nvrTypes';
import { NVR_LIVE_GRID_PAGE_SIZE } from './nvrTypes';

export * from './nvrTypes';
export * from './nvrOnvifState';
export * from './nvrLivePlan';

export function wallTimeToPlaybackSeconds(entries: readonly NvrPlaybackEntry[], timeMs: number): number | null {
  for (const entry of entries) {
    const start = Date.parse(entry.startTime);
    const end = Date.parse(entry.endTime);
    if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) continue;
    if (timeMs < start) return entry.mediaStartSec;
    if (timeMs < end) {
      return Math.min(entry.mediaEndSec, entry.mediaStartSec + (timeMs - start) / 1000);
    }
  }
  return null;
}

export function playbackSecondsToWallTime(entries: readonly NvrPlaybackEntry[], seconds: number): {
  timeMs: number;
  recordingId: string;
} | null {
  if (!Number.isFinite(seconds)) return null;
  for (const entry of entries) {
    if (seconds >= entry.mediaStartSec && seconds < entry.mediaEndSec) {
      const start = Date.parse(entry.startTime);
      if (!Number.isFinite(start)) return null;
      return { timeMs: Math.min(Date.parse(entry.endTime), start + (seconds - entry.mediaStartSec) * 1000), recordingId: entry.recordingId };
    }
  }
  return null;
}


function extractRtspHostPortScheme(rawUrl: string): string | null {
  const trimmed = rawUrl.trim();
  if (!trimmed) {
    return null;
  }
  try {
    const parsed = new URL(trimmed);
    const scheme = parsed.protocol.replace(/:$/, '').toLowerCase();
    if (scheme !== 'rtsp' && scheme !== 'rtsps') {
      return null;
    }
    const port = parsed.port || (scheme === 'rtsps' ? '322' : '554');
    return `${scheme}://${parsed.hostname.toLowerCase()}:${port}`;
  } catch {
    return null;
  }
}

export function resolveRtspEditPasswordPolicy(options: {
  isEditing: boolean;
  originalMaskedUrl: string;
  draftUrl: string;
  urlDirty: boolean;
  hasExistingCredentials: boolean;
  draftUsername: string;
}): NvrRtspPasswordPolicy {
  if (!options.isEditing) {
    return {
      urlHostChanged: false,
      usernameChanged: false,
      requiresPasswordReentry: false,
      canKeepExistingPassword: false,
      hintText: '如摄像机未启用 RTSP 鉴权可留空；凭据仅以 0600 存储在 NAS 私有目录。',
    };
  }
  const origOrigin = extractRtspHostPortScheme(options.originalMaskedUrl);
  const nextOrigin = options.urlDirty ? extractRtspHostPortScheme(options.draftUrl) : origOrigin;
  const urlHostChanged = Boolean(
    options.urlDirty && options.draftUrl.trim() && origOrigin && nextOrigin && origOrigin !== nextOrigin,
  );
  const usernameChanged = Boolean(options.draftUsername.trim());
  const requiresPasswordReentry = urlHostChanged && options.hasExistingCredentials;
  const canKeepExistingPassword = !urlHostChanged && options.hasExistingCredentials;

  let hintText = '如摄像机无密码可留空。';
  if (requiresPasswordReentry) {
    hintText = '变更 RTSP 主机、端口或协议后，请重新输入密码（禁止跨地址复用已保存凭据）。';
  } else if (canKeepExistingPassword) {
    hintText = usernameChanged
      ? '已填写新用户名；若需同步更换密码请输入新密码，留空则沿用已保存密码。'
      : '地址与用户名保留原值；密码留空即沿用已保存凭据，填写则更新。';
  }
  return {
    urlHostChanged,
    usernameChanged,
    requiresPasswordReentry,
    canKeepExistingPassword,
    hintText,
  };
}

/** Resolve an exact local time, or the first instant of a calendar day for playback. */
function recordingZonedInstant(wallMs: number, timeZone: string, dayBoundary: boolean): number | null {
  const formatter = new Intl.DateTimeFormat('en-GB', { timeZone, year: 'numeric', month: '2-digit',
    day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' });
  const localMs = (instant: number) => {
    const parts = Object.fromEntries(formatter.formatToParts(instant).map((part) => [part.type, part.value]));
    return Date.UTC(+parts.year, +parts.month - 1, +parts.day, +parts.hour, +parts.minute, +parts.second);
  };
  // Sample both offsets around the transition, including non-hour shifts.
  const dayMs = 86400000;
  const offsets = new Set([-dayMs, 0, dayMs].map(delta => localMs(wallMs + delta) - (wallMs + delta)));
  const possible = [...offsets].map(offsetMs => wallMs - offsetMs);
  const exact = possible.filter(ms => localMs(ms) === wallMs);
  if (exact.length) return exact.length === 1 || dayBoundary ? Math.min(...exact) : null;
  if (!dayBoundary) return null;
  // Midnight lies inside a forward jump. The two offsets bracket the transition;
  // the day starts at the jump itself, not necessarily at 01:00.
  let lo = Math.min(...possible), hi = Math.max(...possible);
  while (hi - lo > 1) {
    const mid = lo + Math.floor((hi - lo) / 2);
    if (localMs(mid) < wallMs) lo = mid; else hi = mid;
  }
  return hi;
}

export function recordingDayStartMs(date: string, zone: string | null | undefined, offsetMinutes: number): number {
  const midnight = Date.parse(`${date}T00:00:00Z`);
  if (zone) {
    try { return recordingZonedInstant(midnight, zone, true)!; }
    catch { /* Some firmware exposes only a fixed UTC offset. */ }
  }
  return midnight - offsetMinutes * 60_000;
}

/** Resolve a NAS-local wall clock without interpreting it in the phone's timezone. */
export function recordingLocalTimeToIso(date: string, time: string, timeZone?: string | null, offset = 'Z'): string | null {
  const dateParts = /^(\d{4})-(\d{2})-(\d{2})$/.exec(date);
  const timeParts = /^(\d{2}):(\d{2})(?::(\d{2}))?$/.exec(time);
  if (!dateParts || !timeParts) return null;
  const [year, month, day] = dateParts.slice(1).map(Number);
  const [hour, minute, second] = [Number(timeParts[1]), Number(timeParts[2]), Number(timeParts[3] || 0)];
  if (hour > 23 || minute > 59 || second > 59) return null;
  const wallMs = Date.UTC(year, month - 1, day, hour, minute, second);
  if (new Date(wallMs).toISOString().slice(0, 10) !== date) return null;
  if (timeZone) {
    try {
      const ms = recordingZonedInstant(wallMs, timeZone, false);
      return ms === null ? null : new Date(ms).toISOString();
    } catch { /* Firmware labels may not be IANA names; use the day boundary's explicit offset. */ }
  }
  if (!/^(Z|[+-]\d{2}:\d{2})$/.test(offset)) return null;
  const parsed = Date.parse(`${date}T${timeParts[1]}:${timeParts[2]}:${String(second).padStart(2, '0')}${offset}`);
  return Number.isFinite(parsed) ? new Date(parsed).toISOString() : null;
}

let recordingClockZone: string | undefined;
let recordingClock: Intl.DateTimeFormat | undefined;

export function formatClockTime(iso: string, timeZone?: string | null): string {
  const ms = Date.parse(iso);
  if (!Number.isFinite(ms)) return '--:--:--';
  if (timeZone) {
    if (timeZone !== recordingClockZone) {
      recordingClockZone = timeZone;
      try {
        recordingClock = new Intl.DateTimeFormat('en-GB', {
          timeZone, hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
        });
      } catch {
        recordingClock = undefined; // An unknown firmware zone falls back to the recorded offset.
      }
    }
    if (recordingClock) return recordingClock.format(ms);
  }
  const clock = iso.match(/T(\d{2}:\d{2}:\d{2})(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})$/);
  return clock?.[1] ?? new Date(ms).toLocaleTimeString('en-GB', { hour12: false });
}

export function buildSaveCameraRequestBody(
  draft: NvrCameraDraft,
  editingCamera: NvrCameraItem | null,
): Record<string, unknown> {
  const body: Record<string, unknown> = {
    name: draft.name.trim(),
    enabled: draft.enabled,
    recordingEnabled: draft.recordingEnabled,
    audioEnabled: draft.audioEnabled,
  };
  if (editingCamera) {
    body.id = editingCamera.id;
  }
  const retentionRaw = (draft.retentionDays ?? '').trim();
  if (retentionRaw === '') {
    body.retentionDays = null;
  } else {
    const parsedRetention = Number(retentionRaw);
    if (Number.isInteger(parsedRetention) && parsedRetention >= 1 && parsedRetention <= 3650) {
      body.retentionDays = parsedRetention;
    }
  }

  const mainUrlTrimmed = draft.mainUrl.trim();
  if (!editingCamera || (draft.mainUrlDirty && mainUrlTrimmed)) {
    body.mainUrl = mainUrlTrimmed;
  }

  const mainPolicy = resolveRtspEditPasswordPolicy({
    isEditing: Boolean(editingCamera),
    originalMaskedUrl: editingCamera?.mainUrlMasked ?? '',
    draftUrl: mainUrlTrimmed,
    urlDirty: draft.mainUrlDirty,
    hasExistingCredentials: editingCamera?.hasMainCredentials ?? false,
    draftUsername: draft.mainUsername,
  });

  if (draft.mainUsername.trim()) {
    body.mainUsername = draft.mainUsername.trim();
  }
  if (draft.mainPassword) {
    body.mainPassword = draft.mainPassword;
    body.keepMainPassword = false;
  } else if (editingCamera && mainPolicy.canKeepExistingPassword) {
    body.keepMainPassword = true;
  }

  const subUrlTrimmed = draft.subUrl.trim();
  if (draft.subCleared) {
    body.subUrl = '';
  } else if (subUrlTrimmed && (!editingCamera || draft.subUrlDirty)) {
    body.subUrl = subUrlTrimmed;
  }
  if (!draft.subCleared) {
    const subPolicy = resolveRtspEditPasswordPolicy({
      isEditing: Boolean(editingCamera),
      originalMaskedUrl: editingCamera?.subUrlMasked ?? '',
      draftUrl: subUrlTrimmed,
      urlDirty: draft.subUrlDirty,
      hasExistingCredentials: editingCamera?.hasSubCredentials ?? false,
      draftUsername: draft.subUsername,
    });
    if (draft.subUsername.trim()) {
      body.subUsername = draft.subUsername.trim();
    }
    if (draft.subPassword) {
      body.subPassword = draft.subPassword;
      body.keepSubPassword = false;
    } else if (editingCamera && subPolicy.canKeepExistingPassword) {
      body.keepSubPassword = true;
    }
  }

  return body;
}

export function buildProbeCameraRequestBody(
  draft: NvrCameraDraft,
  editingCamera: NvrCameraItem | null,
): Record<string, unknown> {
  const body: Record<string, unknown> = {};
  if (editingCamera) {
    body.cameraId = editingCamera.id;
  }
  const mainUrlTrimmed = draft.mainUrl.trim();
  if (!editingCamera || (draft.mainUrlDirty && mainUrlTrimmed)) {
    body.mainUrl = mainUrlTrimmed;
  }
  if (draft.mainUsername.trim()) {
    body.mainUsername = draft.mainUsername.trim();
  }
  if (draft.mainPassword) {
    body.mainPassword = draft.mainPassword;
  }
  const subUrlTrimmed = draft.subUrl.trim();
  if (draft.subCleared) {
    body.subUrl = '';
  } else if (subUrlTrimmed && (!editingCamera || draft.subUrlDirty)) {
    body.subUrl = subUrlTrimmed;
  }
  if (!draft.subCleared) {
    if (draft.subUsername.trim()) {
      body.subUsername = draft.subUsername.trim();
    }
    if (draft.subPassword) {
      body.subPassword = draft.subPassword;
    }
  }
  return body;
}

export function buildNvrPageNumbers(page: number, total: number, level: number): (number | string)[] {
  const pages = new Set([1, page, total]);
  if (level >= 1) {
    pages.add(page - 1);
    pages.add(page + 1);
  }
  if (level >= 2) {
    pages.add(2);
    pages.add(total - 1);
  }
  if (level >= 3) {
    pages.add(page - 2);
    pages.add(page + 2);
  }
  const result: (string | number)[] = [];
  let last = 0;
  for (const n of [...pages].filter((value) => value > 0 && value <= total).sort((a, b) => a - b)) {
    if (last && n > last + 1) result.push(`gap-${n}`);
    result.push(n);
    last = n;
  }
  return result;
}

export function selectVisibleNvrPageItems(
  page: number,
  totalPages: number,
  availableWidth: number,
): { compact: boolean; items: (number | string)[] } {
  const last = Math.max(1, totalPages);
  const clampedPage = Math.max(1, Math.min(last, page));
  const narrow = availableWidth > 0 && availableWidth < 260;
  const gap = narrow ? 2 : 4;
  const minBtn = narrow ? 28 : 32;
  const ellipsisWidth = narrow ? 12 : 16;
  const measureItems = (items: (number | string)[]): number =>
    items.reduce<number>(
      (sum, item) => sum + (typeof item === 'number' ? Math.max(minBtn, String(item).length * 9 + 14) : ellipsisWidth),
      0,
    ) + Math.max(0, items.length - 1) * gap;

  const level0 = buildNvrPageNumbers(clampedPage, last, 0);
  if (availableWidth > 0 && measureItems(level0) > availableWidth) {
    return { compact: true, items: [] };
  }

  let chosen = level0;
  for (let level = 1; level <= 3; level++) {
    const candidate = buildNvrPageNumbers(clampedPage, last, level);
    if (availableWidth > 0 && measureItems(candidate) > availableWidth) break;
    chosen = candidate;
  }
  return { compact: false, items: chosen };
}


export function paginateEnabledNvrGridCameras<T extends Pick<NvrCameraItem, 'enabled'>>(
  cameras: readonly T[],
  requestedPage: number,
  pageSize: number = NVR_LIVE_GRID_PAGE_SIZE,
): NvrLiveGridPage<T> {
  const safePageSize = Math.max(
    1,
    Math.floor(Number.isFinite(pageSize) ? pageSize : NVR_LIVE_GRID_PAGE_SIZE),
  );
  const enabled = cameras.filter((cam) => cam.enabled);
  const totalEnabled = enabled.length;
  const totalPages = Math.max(1, Math.ceil(totalEnabled / safePageSize));
  const normalizedRequested = Number.isFinite(requestedPage) ? Math.floor(requestedPage) : 1;
  const page = Math.max(1, Math.min(totalPages, normalizedRequested));
  const offset = (page - 1) * safePageSize;
  const items = enabled.slice(offset, offset + safePageSize);
  return {
    items,
    page,
    totalPages,
    totalEnabled,
    startIndex: items.length > 0 ? offset + 1 : 0,
    endIndex: items.length > 0 ? offset + items.length : 0,
  };
}

/** Shared Chinese notification stage labels published by NVR tasks. */
