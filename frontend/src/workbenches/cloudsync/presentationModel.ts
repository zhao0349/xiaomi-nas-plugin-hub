import { formatByteSize } from '../../lib/byteFormat';
import { formatUnixTimestamp } from '../../lib/timeFormat';
import type {
  CloudSyncDirection,
  CloudSyncHistoryEntry,
  CloudSyncHistoryStatus,
  CloudSyncTask,
  CloudSyncTaskHistoryResponse,
} from '../../lib/pluginWorkbenches';

export const CLOUD_SYNC_HISTORY_STATUS_META: Record<
  CloudSyncHistoryStatus,
  { label: string; pillClass: string }
> = {
  transferred: { label: '已传输', pillClass: 'hg-pill-ok' },
  skipped: { label: '已跳过', pillClass: 'hg-pill-system' },
  conflicted: { label: '冲突副本', pillClass: 'hg-pill-warn' },
  failed: { label: '失败', pillClass: 'hg-pill-danger' },
};

export const CLOUD_SYNC_HISTORY_DIRECTION_LABEL: Record<CloudSyncDirection, string> = {
  upload: '上传',
  download: '下载',
  bidirectional: '双向',
};

export function formatCloudSyncHistoryTimestamp(timestampSec: number): string {
  return formatUnixTimestamp(timestampSec, { invalidFallback: '—', nanFallback: '—' });
}

export function normalizeCloudSyncTaskHistoryPayload(
  raw: unknown,
  fallbackPage = 1,
): CloudSyncTaskHistoryResponse | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  if (obj.ok !== true) {
    return null;
  }
  const rawEntries = Array.isArray(obj.entries) ? obj.entries : [];
  const entries: CloudSyncHistoryEntry[] = [];
  for (const item of rawEntries) {
    if (!item || typeof item !== 'object') continue;
    const rec = item as Record<string, unknown>;
    const rawDir = String(rec.direction ?? 'upload');
    const direction: CloudSyncDirection =
      rawDir === 'download' || rawDir === 'bidirectional' ? rawDir : 'upload';
    const rawStatus = String(rec.status ?? 'transferred');
    const status: CloudSyncHistoryStatus =
      rawStatus === 'skipped' || rawStatus === 'conflicted' || rawStatus === 'failed'
        ? rawStatus
        : 'transferred';
    const ts = typeof rec.timestamp === 'number' && Number.isFinite(rec.timestamp) ? rec.timestamp : 0;
    const bytes = typeof rec.bytes === 'number' && Number.isFinite(rec.bytes) && rec.bytes >= 0 ? rec.bytes : 0;
    const entry: CloudSyncHistoryEntry = {
      id: typeof rec.id === 'string' ? rec.id : '',
      timestamp: ts,
      path: typeof rec.path === 'string' ? rec.path : '',
      direction,
      status,
      bytes,
    };
    if (typeof rec.reason === 'string' && rec.reason) {
      entry.reason = rec.reason;
    }
    entries.push(entry);
  }
  const pageSize =
    typeof obj.pageSize === 'number' && Number.isFinite(obj.pageSize) && obj.pageSize >= 1
      ? Math.floor(obj.pageSize)
      : 20;
  const page =
    typeof obj.page === 'number' && Number.isFinite(obj.page) && obj.page >= 1
      ? Math.floor(obj.page)
      : Math.max(1, Math.floor(fallbackPage));
  const total =
    typeof obj.total === 'number' && Number.isFinite(obj.total) && obj.total >= 0
      ? Math.floor(obj.total)
      : entries.length;
  const totalPages =
    typeof obj.totalPages === 'number' && Number.isFinite(obj.totalPages) && obj.totalPages >= 1
      ? Math.floor(obj.totalPages)
      : Math.max(1, Math.ceil(total / pageSize));
  const hasMore =
    typeof obj.hasMore === 'boolean' ? obj.hasMore : page < totalPages;
  return {
    ok: true,
    taskId: typeof obj.taskId === 'string' ? obj.taskId : '',
    entries,
    page,
    pageSize,
    total,
    totalPages,
    hasMore,
  };
}

export function formatCloudSyncBytes(bytes: number): string {
  return formatByteSize(bytes, {
    units: ['B', 'KB', 'MB', 'GB'],
    invalidFallback: '0 B',
    decimals: (_value, idx) => (idx >= 3 ? 2 : 1),
  });
}

export function formatCloudSyncTaskRuleSummary(task: CloudSyncTask): string[] {
  const chips: string[] = [];
  if (task.direction === 'bidirectional') {
    const policyLabel =
      task.conflictPolicy === 'prefer_local'
        ? '双向 · 本地优先'
        : task.conflictPolicy === 'prefer_remote'
          ? '双向 · 云端优先'
          : '双向 · 保留冲突副本';
    chips.push(policyLabel);
  }
  const filters = task.filters;
  if (filters) {
    const ruleCount = (filters.excludeGlobs?.length ?? 0) + (filters.excludeExtensions?.length ?? 0);
    if (ruleCount > 0) {
      chips.push(`排除 ${ruleCount} 项`);
    }
    if (typeof filters.maxFileSizeBytes === 'number' && filters.maxFileSizeBytes > 0) {
      chips.push(`单文件 ≤ ${formatCloudSyncBytes(filters.maxFileSizeBytes)}`);
    }
  }
  const up = typeof task.uploadLimitKbps === 'number' && task.uploadLimitKbps > 0 ? task.uploadLimitKbps : 0;
  const down = typeof task.downloadLimitKbps === 'number' && task.downloadLimitKbps > 0 ? task.downloadLimitKbps : 0;
  if (up > 0 && down > 0) {
    chips.push(`限速 ↑${up} / ↓${down} KB/s`);
  } else if (up > 0) {
    chips.push(`上传限速 ${up} KB/s`);
  } else if (down > 0) {
    chips.push(`下载限速 ${down} KB/s`);
  }
  return chips;
}
