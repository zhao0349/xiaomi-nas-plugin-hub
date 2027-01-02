import type { AdaptivePickerOption } from '../../lib/pluginWorkbenches';
import {
  filterDownloadTasks,
  type DownloadTaskFilter,
  type DownloadTaskItem,
} from './model';

export const MAX_DOWNLOAD_BATCH_ITEMS = 50;
export const DOWNLOAD_URI_SUBMIT_CHUNK_SIZE = 3;
export const DOWNLOAD_TORRENT_SUBMIT_CHUNK_SIZE = 2;

export type DownloadTaskSortBy = 'default' | 'name' | 'progress' | 'size' | 'status';
export type DownloadTaskSortDirection = 'asc' | 'desc';

export function chunkDownloadBatch<T>(items: readonly T[], chunkSize: number): T[][] {
  const safeSize = Math.max(1, Math.trunc(Number.isFinite(chunkSize) ? chunkSize : 1));
  const chunks: T[][] = [];
  for (let i = 0; i < items.length; i += safeSize) {
    chunks.push(items.slice(i, i + safeSize));
  }
  return chunks;
}

export interface DownloadTransportResponseLike<T = unknown> {
  ok: boolean;
  status: number;
  data: T | null;
  error: string | null;
  timedOut?: boolean;
  networkError?: boolean;
}

export function isDownloadTransportUncertain(res: DownloadTransportResponseLike<unknown>): boolean {
  return !res.ok && (Boolean(res.timedOut) || Boolean(res.networkError) || res.status === 0 || res.status >= 502);
}

export interface DownloadBulkActionChunkPayload {
  ok?: boolean;
  succeededCount?: number;
  failedCount?: number;
  tasks?: DownloadTaskItem[];
}

export interface ExecuteBulkDownloadActionOptions {
  taskIds: readonly string[];
  chunkSize?: number;
  sendBatch: (
    chunkIds: string[],
  ) => Promise<DownloadTransportResponseLike<DownloadBulkActionChunkPayload>>;
  onChunkConfirmed?: (tasks: DownloadTaskItem[]) => void;
}

export interface ExecuteBulkDownloadActionResult {
  updatedTasks: DownloadTaskItem[];
  succeededCount: number;
  failedCount: number;
  unconfirmedCount: number;
  unsubmittedCount: number;
  firstError: string | null;
}

export async function executeBulkDownloadActionBatches(
  options: ExecuteBulkDownloadActionOptions,
): Promise<ExecuteBulkDownloadActionResult> {
  const chunks = chunkDownloadBatch(options.taskIds, options.chunkSize ?? MAX_DOWNLOAD_BATCH_ITEMS);
  const updatedTasks: DownloadTaskItem[] = [];
  let succeededCount = 0;
  let failedCount = 0;
  let unconfirmedCount = 0;
  let unsubmittedCount = 0;
  let firstError: string | null = null;

  for (let chunkIdx = 0; chunkIdx < chunks.length; chunkIdx += 1) {
    const chunk = chunks[chunkIdx];
    const res = await options.sendBatch(chunk);
    if (res.ok && res.data && res.data.ok === true) {
      const tasks = Array.isArray(res.data.tasks) ? res.data.tasks : [];
      if (tasks.length > 0) {
        updatedTasks.push(...tasks);
        options.onChunkConfirmed?.(tasks);
      }
      const chunkOk = typeof res.data.succeededCount === 'number' ? res.data.succeededCount : tasks.length;
      const chunkFail =
        typeof res.data.failedCount === 'number'
          ? res.data.failedCount
          : Math.max(0, chunk.length - chunkOk);
      succeededCount += chunkOk;
      failedCount += chunkFail;
      continue;
    }
    if (isDownloadTransportUncertain(res)) {
      unconfirmedCount += chunk.length;
      for (let restIdx = chunkIdx + 1; restIdx < chunks.length; restIdx += 1) {
        unsubmittedCount += chunks[restIdx].length;
      }
      if (!firstError) {
        firstError = res.error ?? '网络中断或请求超时，部分任务操作状态待核实';
      }
      break;
    }
    failedCount += chunk.length;
    if (!firstError) {
      firstError = res.error ?? '批量操作失败';
    }
  }

  return {
    updatedTasks,
    succeededCount,
    failedCount,
    unconfirmedCount,
    unsubmittedCount,
    firstError,
  };
}

export interface DownloadBatchItemResultLike {
  index?: number;
  sourceUri?: string;
  filename?: string;
  ok?: boolean;
  task?: DownloadTaskItem;
  error?: string;
  errorCode?: string;
}

export interface DownloadBatchCreatePayloadLike {
  ok?: boolean;
  createdCount?: number;
  failedCount?: number;
  tasks?: DownloadTaskItem[];
  results?: DownloadBatchItemResultLike[];
  error?: string;
}

export interface DownloadTorrentSubmissionItem<TFile = unknown> {
  id: string;
  name: string;
  file: TFile;
}

export interface ExecuteBatchDownloadSubmissionOptions<TFile = unknown> {
  uris: readonly string[];
  torrents: readonly DownloadTorrentSubmissionItem<TFile>[];
  uriChunkSize?: number;
  torrentChunkSize?: number;
  readTorrent: (item: DownloadTorrentSubmissionItem<TFile>) => Promise<string>;
  sendUriBatch: (
    chunkUris: string[],
  ) => Promise<DownloadTransportResponseLike<DownloadBatchCreatePayloadLike>>;
  sendTorrentBatch: (
    chunkTorrents: Array<{ filename: string; contentBase64: string }>,
  ) => Promise<DownloadTransportResponseLike<DownloadBatchCreatePayloadLike>>;
  onConfirmedTasks?: (tasks: DownloadTaskItem[]) => void;
  onRemainingState?: (state: { retryUris: string[]; retryTorrentIds: string[] }) => void;
}

export interface ExecuteBatchDownloadSubmissionResult {
  createdTasks: DownloadTaskItem[];
  retryUris: string[];
  unconfirmedUris: string[];
  retryTorrentIds: string[];
  unconfirmedTorrentIds: string[];
  unconfirmedLabels: string[];
  failedCount: number;
  unconfirmedCount: number;
  errorMessages: string[];
}

export async function executeBatchDownloadSubmission<TFile = unknown>(
  options: ExecuteBatchDownloadSubmissionOptions<TFile>,
): Promise<ExecuteBatchDownloadSubmissionResult> {
  const createdTasks: DownloadTaskItem[] = [];
  const confirmedUriIndices = new Set<number>();
  const unconfirmedUriIndices = new Set<number>();
  const confirmedTorrentIds = new Set<string>();
  const unconfirmedTorrentIds = new Set<string>();
  const unconfirmedLabels: string[] = [];
  const errorMessages: string[] = [];
  let failedCount = 0;
  let transportInterrupted = false;

  const computeRemaining = () => ({
    retryUris: options.uris.filter(
      (_, idx) => !confirmedUriIndices.has(idx) && !unconfirmedUriIndices.has(idx),
    ),
    retryTorrentIds: options.torrents
      .filter((item) => !confirmedTorrentIds.has(item.id) && !unconfirmedTorrentIds.has(item.id))
      .map((item) => item.id),
  });

  const emitRemaining = () => {
    options.onRemainingState?.(computeRemaining());
  };

  if (options.uris.length > 0) {
    const indexedUris = options.uris.map((uri, idx) => ({ idx, uri }));
    const uriChunks = chunkDownloadBatch(
      indexedUris,
      options.uriChunkSize ?? DOWNLOAD_URI_SUBMIT_CHUNK_SIZE,
    );
    for (const chunk of uriChunks) {
      const batchRes = await options.sendUriBatch(chunk.map((entry) => entry.uri));
      if (batchRes.ok && batchRes.data && batchRes.data.ok === true) {
        const chunkTasks = Array.isArray(batchRes.data.tasks) ? batchRes.data.tasks : [];
        if (chunkTasks.length > 0) {
          createdTasks.push(...chunkTasks);
          options.onConfirmedTasks?.(chunkTasks);
        }
        const results = Array.isArray(batchRes.data.results) ? batchRes.data.results : null;
        if (results && results.length > 0) {
          const handledIndices = new Set<number>();
          for (const item of results) {
            if (!item || typeof item.index !== 'number' || !chunk[item.index]) continue;
            handledIndices.add(item.index);
            if (item.ok === true) {
              confirmedUriIndices.add(chunk[item.index].idx);
            } else if (item.ok === false) {
              failedCount += 1;
              if (item.error) errorMessages.push(item.error);
            }
          }
          for (let i = 0; i < chunk.length; i += 1) {
            if (!handledIndices.has(i)) {
              failedCount += 1;
            }
          }
        } else {
          for (const entry of chunk) {
            confirmedUriIndices.add(entry.idx);
          }
        }
        emitRemaining();
        continue;
      }
      if (isDownloadTransportUncertain(batchRes)) {
        for (const entry of chunk) {
          unconfirmedUriIndices.add(entry.idx);
          unconfirmedLabels.push(entry.uri);
        }
        errorMessages.push(batchRes.error ?? '网络中断或请求超时，部分下载链接状态待核实');
        transportInterrupted = true;
        emitRemaining();
        break;
      }
      failedCount += chunk.length;
      errorMessages.push(batchRes.error ?? '批量添加下载链接失败。');
    }
  }

  if (!transportInterrupted && options.torrents.length > 0) {
    const readableTorrents: Array<{ id: string; filename: string; contentBase64: string }> = [];
    for (const item of options.torrents) {
      try {
        const contentBase64 = await options.readTorrent(item);
        readableTorrents.push({ id: item.id, filename: item.name, contentBase64 });
      } catch (err) {
        failedCount += 1;
        const reason = err instanceof Error && err.message ? err.message : '无法读取本地文件';
        errorMessages.push(`读取种子文件「${item.name}」失败：${reason}`);
      }
    }

    const torrentChunks = chunkDownloadBatch(
      readableTorrents,
      options.torrentChunkSize ?? DOWNLOAD_TORRENT_SUBMIT_CHUNK_SIZE,
    );
    for (const chunk of torrentChunks) {
      const torrentRes = await options.sendTorrentBatch(
        chunk.map((entry) => ({
          filename: entry.filename,
          contentBase64: entry.contentBase64,
        })),
      );
      if (torrentRes.ok && torrentRes.data && torrentRes.data.ok === true) {
        const chunkTasks = Array.isArray(torrentRes.data.tasks) ? torrentRes.data.tasks : [];
        if (chunkTasks.length > 0) {
          createdTasks.push(...chunkTasks);
          options.onConfirmedTasks?.(chunkTasks);
        }
        const results = Array.isArray(torrentRes.data.results) ? torrentRes.data.results : null;
        if (results && results.length > 0) {
          const handledIndices = new Set<number>();
          for (const item of results) {
            if (!item || typeof item.index !== 'number' || !chunk[item.index]) continue;
            handledIndices.add(item.index);
            if (item.ok === true) {
              confirmedTorrentIds.add(chunk[item.index].id);
            } else if (item.ok === false) {
              failedCount += 1;
              if (item.error) errorMessages.push(item.error);
            }
          }
          for (let i = 0; i < chunk.length; i += 1) {
            if (!handledIndices.has(i)) {
              failedCount += 1;
            }
          }
        } else {
          for (const entry of chunk) {
            confirmedTorrentIds.add(entry.id);
          }
        }
        emitRemaining();
        continue;
      }
      if (isDownloadTransportUncertain(torrentRes)) {
        for (const entry of chunk) {
          unconfirmedTorrentIds.add(entry.id);
          unconfirmedLabels.push(entry.filename);
        }
        errorMessages.push(torrentRes.error ?? '网络中断或请求超时，部分种子上传状态待核实');
        transportInterrupted = true;
        emitRemaining();
        break;
      }
      failedCount += chunk.length;
      errorMessages.push(torrentRes.error ?? '上传 .torrent 种子文件失败。');
    }
  }

  const finalRemaining = computeRemaining();
  return {
    createdTasks,
    retryUris: finalRemaining.retryUris,
    unconfirmedUris: options.uris.filter((_, idx) => unconfirmedUriIndices.has(idx)),
    retryTorrentIds: finalRemaining.retryTorrentIds,
    unconfirmedTorrentIds: options.torrents
      .filter((item) => unconfirmedTorrentIds.has(item.id))
      .map((item) => item.id),
    unconfirmedLabels,
    failedCount,
    unconfirmedCount: unconfirmedLabels.length,
    errorMessages,
  };
}

export interface UnconfirmedDownloadSubmitItem {
  kind: 'uri' | 'torrent';
  label: string;
  sourceUri?: string;
  savePath: string;
  existingTaskIds: readonly string[];
}

function normalizeDownloadPathForMatch(path: string | undefined): string {
  const trimmed = typeof path === 'string' ? path.trim() : '';
  if (!trimmed) return '';
  return trimmed.replace(/\/+$/, '') || '/';
}

export function mergeUnconfirmedDownloadItems(
  existing: readonly UnconfirmedDownloadSubmitItem[],
  incoming: readonly UnconfirmedDownloadSubmitItem[],
): UnconfirmedDownloadSubmitItem[] {
  if (incoming.length === 0) {
    return [...existing];
  }
  return [...existing, ...incoming];
}

export function recordConfirmedTaskIdsOnUnconfirmedItems(
  pendingItems: readonly UnconfirmedDownloadSubmitItem[],
  confirmedTaskIds: readonly string[],
): UnconfirmedDownloadSubmitItem[] {
  if (pendingItems.length === 0 || confirmedTaskIds.length === 0) {
    return [...pendingItems];
  }
  return pendingItems.map((item) => {
    const merged = new Set(item.existingTaskIds);
    for (const id of confirmedTaskIds) {
      if (id) merged.add(id);
    }
    return {
      ...item,
      existingTaskIds: [...merged],
    };
  });
}

export function reconcileUnconfirmedDownloadItemsAfterRefresh(
  pendingItems: readonly UnconfirmedDownloadSubmitItem[],
  refreshOk: boolean,
  refreshedTasks: readonly Pick<DownloadTaskItem, 'id' | 'sourceUri' | 'savePath'>[],
): UnconfirmedDownloadSubmitItem[] {
  if (!refreshOk || pendingItems.length === 0) {
    return [...pendingItems];
  }
  const consumedTaskIds = new Set<string>();
  const remaining: UnconfirmedDownloadSubmitItem[] = [];
  for (const item of pendingItems) {
    if (item.kind !== 'uri') {
      remaining.push(item);
      continue;
    }
    const itemUri = (item.sourceUri ?? item.label).trim();
    const expectedSavePath = normalizeDownloadPathForMatch(item.savePath);
    if (!itemUri || !expectedSavePath) {
      remaining.push(item);
      continue;
    }
    const excludedIds = new Set(item.existingTaskIds);
    const matchedTask = refreshedTasks.find((task) => {
      if (typeof task.id !== 'string' || !task.id.trim()) return false;
      if (consumedTaskIds.has(task.id) || excludedIds.has(task.id)) return false;
      if (typeof task.sourceUri !== 'string' || task.sourceUri.trim() !== itemUri) return false;
      return normalizeDownloadPathForMatch(task.savePath) === expectedSavePath;
    });
    if (matchedTask) {
      consumedTaskIds.add(matchedTask.id);
    } else {
      remaining.push(item);
    }
  }
  return recordConfirmedTaskIdsOnUnconfirmedItems(remaining, [...consumedTaskIds]);
}

export function computeSettledDownloadUris(
  prevRetryUris: readonly string[],
  nextRetryUris: readonly string[],
): string[] {
  const remainingCounts = new Map<string, number>();
  for (const uri of nextRetryUris) {
    remainingCounts.set(uri, (remainingCounts.get(uri) ?? 0) + 1);
  }
  const settled: string[] = [];
  for (const uri of prevRetryUris) {
    const count = remainingCounts.get(uri) ?? 0;
    if (count > 0) {
      remainingCounts.set(uri, count - 1);
    } else {
      settled.push(uri);
    }
  }
  return settled;
}

export function removeSettledDownloadUrisFromInput(
  currentInput: string,
  settledUris: readonly string[],
): string {
  if (settledUris.length === 0) {
    return currentInput;
  }
  const toRemove = new Map<string, number>();
  for (const uri of settledUris) {
    const trimmed = uri.trim();
    if (!trimmed) continue;
    toRemove.set(trimmed, (toRemove.get(trimmed) ?? 0) + 1);
  }
  const keptLines: string[] = [];
  for (const rawLine of currentInput.split(/\r?\n/)) {
    const trimmed = rawLine.trim();
    if (!trimmed) continue;
    const count = toRemove.get(trimmed) ?? 0;
    if (count > 0) {
      toRemove.set(trimmed, count - 1);
      continue;
    }
    keptLines.push(trimmed);
  }
  return keptLines.join('\n');
}

export const DOWNLOAD_SORT_OPTIONS: readonly AdaptivePickerOption<DownloadTaskSortBy>[] = [
  { value: 'default', label: '默认排序' },
  { value: 'name', label: '按名称' },
  { value: 'progress', label: '按进度' },
  { value: 'size', label: '按大小' },
  { value: 'status', label: '按状态' },
] as const;

export function parseBatchDownloadUris(rawText: string): string[] {
  return String(rawText ?? '')
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line.length > 0);
}

export function parseDownloadSizeBytes(
  task: Pick<DownloadTaskItem, 'totalBytes' | 'sizeText'>,
): number {
  if (typeof task.totalBytes === 'number' && Number.isFinite(task.totalBytes) && task.totalBytes > 0) {
    return task.totalBytes;
  }
  const raw = String(task.sizeText ?? '').trim();
  const match = /^([0-9]+(?:\.[0-9]+)?)\s*(B|KiB|KB|MiB|MB|GiB|GB|TiB|TB)$/i.exec(raw);
  if (!match) {
    return 0;
  }
  const val = Number(match[1]);
  if (!Number.isFinite(val) || val < 0) {
    return 0;
  }
  const unit = match[2].toLowerCase();
  const mult: Record<string, number> = {
    b: 1,
    kb: 1000,
    kib: 1024,
    mb: 1000 ** 2,
    mib: 1024 ** 2,
    gb: 1000 ** 3,
    gib: 1024 ** 3,
    tb: 1000 ** 4,
    tib: 1024 ** 4,
  };
  return Math.round(val * (mult[unit] ?? 1));
}

export function searchDownloadTasks(
  tasks: readonly DownloadTaskItem[],
  query: string,
): DownloadTaskItem[] {
  const needle = String(query ?? '').trim().toLowerCase();
  if (!needle) {
    return [...tasks];
  }
  return tasks.filter((task) => {
    const name = String(task.name ?? '').toLowerCase();
    const uri = String(task.sourceUri ?? '').toLowerCase();
    const savePath = String(task.savePath ?? '').toLowerCase();
    return name.includes(needle) || uri.includes(needle) || savePath.includes(needle);
  });
}

const DOWNLOAD_STATUS_SORT_RANK: Record<string, number> = {
  transferring: 0,
  confirming: 1,
  queued: 2,
  paused: 3,
  error: 4,
  completed: 5,
};

export function sortDownloadTasks(
  tasks: readonly DownloadTaskItem[],
  sortBy: DownloadTaskSortBy,
  direction: DownloadTaskSortDirection = 'asc',
): DownloadTaskItem[] {
  if (sortBy === 'default') {
    return direction === 'desc' ? [...tasks].reverse() : [...tasks];
  }
  const factor = direction === 'desc' ? -1 : 1;
  return tasks
    .map((task, idx) => ({ task, idx }))
    .sort((a, b) => {
      let cmp = 0;
      if (sortBy === 'name') {
        cmp = String(a.task.name ?? '').localeCompare(String(b.task.name ?? ''), 'zh-CN', {
          numeric: true,
          sensitivity: 'base',
        });
      } else if (sortBy === 'progress') {
        const pa = a.task.serverConfirmedCompleted ? 100 : Math.max(0, Math.min(100, Number(a.task.percent) || 0));
        const pb = b.task.serverConfirmedCompleted ? 100 : Math.max(0, Math.min(100, Number(b.task.percent) || 0));
        cmp = pa - pb;
      } else if (sortBy === 'size') {
        cmp = parseDownloadSizeBytes(a.task) - parseDownloadSizeBytes(b.task);
      } else if (sortBy === 'status') {
        const ra = a.task.serverConfirmedCompleted ? 5 : (DOWNLOAD_STATUS_SORT_RANK[a.task.status] ?? 99);
        const rb = b.task.serverConfirmedCompleted ? 5 : (DOWNLOAD_STATUS_SORT_RANK[b.task.status] ?? 99);
        cmp = ra - rb;
      }
      if (cmp !== 0) {
        return cmp * factor;
      }
      return a.idx - b.idx;
    })
    .map((entry) => entry.task);
}

export function filterAndSortDownloadTasks(
  tasks: readonly DownloadTaskItem[],
  options: {
    filter: DownloadTaskFilter;
    searchQuery?: string;
    sortBy?: DownloadTaskSortBy;
    sortDirection?: DownloadTaskSortDirection;
  },
): DownloadTaskItem[] {
  const byCategory = filterDownloadTasks(tasks, options.filter);
  const bySearch = searchDownloadTasks(byCategory, options.searchQuery ?? '');
  return sortDownloadTasks(bySearch, options.sortBy ?? 'default', options.sortDirection ?? 'asc');
}
