export type OperationStatus = 'queued' | 'running' | 'succeeded' | 'failed' | 'interrupted';
export type OperationProgressMode = 'determinate' | 'indeterminate';

export const OPERATION_POLL_INTERVAL_MS = 1200;
export const RECENT_TERMINAL_OP_WINDOW_MS = 5 * 60 * 1000;

export interface OperationSnapshot {
  operationId: string;
  kind: string;
  target: string;
  resourceKey: string;
  title: string;
  operationStatus: OperationStatus;
  stage: string;
  progressMode: OperationProgressMode;
  percent: number | null;
  detail: string;
  startedAtMs: number;
  updatedAtMs: number;
  finishedAtMs: number | null;
  errorCode: string | null;
  error: string | null;
}

const VALID_STATUSES = new Set<OperationStatus>([
  'queued',
  'running',
  'succeeded',
  'failed',
  'interrupted',
]);

export function isOperationActive(
  op: Pick<OperationSnapshot, 'operationStatus'> | null | undefined,
): boolean {
  if (!op) {
    return false;
  }
  return op.operationStatus === 'queued' || op.operationStatus === 'running';
}

export function normalizeOperationSnapshot(raw: unknown): OperationSnapshot | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  const operationId = typeof obj.operationId === 'string' ? obj.operationId.trim() : '';
  if (!operationId) {
    return null;
  }
  const rawStatus =
    typeof obj.operationStatus === 'string'
      ? obj.operationStatus.trim()
      : typeof obj.status === 'string'
        ? obj.status.trim()
        : 'running';
  const operationStatus: OperationStatus = VALID_STATUSES.has(rawStatus as OperationStatus)
    ? (rawStatus as OperationStatus)
    : 'running';

  const rawPercent =
    typeof obj.percent === 'number' && Number.isFinite(obj.percent)
      ? Math.max(0, Math.min(100, Math.round(obj.percent * 10) / 10))
      : null;
  const rawMode =
    obj.progressMode === 'determinate' || obj.progressMode === 'indeterminate'
      ? obj.progressMode
      : rawPercent !== null
        ? 'determinate'
        : 'indeterminate';
  const progressMode: OperationProgressMode =
    rawMode === 'determinate' && rawPercent !== null ? 'determinate' : 'indeterminate';
  const percent = progressMode === 'determinate' ? rawPercent : null;

  const kind = typeof obj.kind === 'string' ? obj.kind.trim() : '';
  const target = typeof obj.target === 'string' ? obj.target : '';
  const resourceKey =
    typeof obj.resourceKey === 'string' && obj.resourceKey.trim()
      ? obj.resourceKey.trim()
      : target;
  const title =
    typeof obj.title === 'string' && obj.title.trim() ? obj.title.trim() : target || kind || '后台任务';
  const stage = typeof obj.stage === 'string' ? obj.stage : '';
  const detail = typeof obj.detail === 'string' ? obj.detail : '';
  const startedAtMs =
    typeof obj.startedAtMs === 'number' && Number.isFinite(obj.startedAtMs)
      ? obj.startedAtMs
      : typeof obj.createdAtMs === 'number' && Number.isFinite(obj.createdAtMs)
        ? obj.createdAtMs
        : 0;
  const updatedAtMs =
    typeof obj.updatedAtMs === 'number' && Number.isFinite(obj.updatedAtMs)
      ? obj.updatedAtMs
      : startedAtMs;
  const finishedAtMs =
    typeof obj.finishedAtMs === 'number' && Number.isFinite(obj.finishedAtMs)
      ? obj.finishedAtMs
      : null;

  return {
    operationId,
    kind,
    target,
    resourceKey,
    title,
    operationStatus,
    stage,
    progressMode,
    percent,
    detail,
    startedAtMs,
    updatedAtMs,
    finishedAtMs,
    errorCode: typeof obj.errorCode === 'string' ? obj.errorCode : null,
    error: typeof obj.error === 'string' ? obj.error : null,
  };
}

export function normalizeOperationList(raw: unknown): OperationSnapshot[] {
  if (!Array.isArray(raw)) {
    return [];
  }
  const seen = new Set<string>();
  const out: OperationSnapshot[] = [];
  for (const item of raw) {
    const norm = normalizeOperationSnapshot(item);
    if (norm && !seen.has(norm.operationId)) {
      seen.add(norm.operationId);
      out.push(norm);
    }
  }
  return out;
}

export function mergeOperationSnapshot(
  existing: readonly OperationSnapshot[],
  incoming: OperationSnapshot,
): OperationSnapshot[] {
  const next = existing.filter((item) => item.operationId !== incoming.operationId);
  return [incoming, ...next].slice(0, 24);
}

export function extractActiveOperationFromPayload(payload: unknown): OperationSnapshot | null {
  if (!payload || typeof payload !== 'object') {
    return null;
  }
  const obj = payload as Record<string, unknown>;
  if (obj.activeOperation) {
    return normalizeOperationSnapshot(obj.activeOperation);
  }
  if (obj.accepted === true && obj.operationId) {
    return normalizeOperationSnapshot(obj);
  }
  return null;
}

export function findConflictingOperation(
  operations: readonly OperationSnapshot[],
  filter?: {
    kinds?: readonly string[];
    resourceKeys?: readonly string[];
    resourcePrefixes?: readonly string[];
  },
): OperationSnapshot | null {
  for (const op of operations) {
    if (!isOperationActive(op)) {
      continue;
    }
    if (!filter) {
      return op;
    }
    if (filter.kinds && filter.kinds.includes(op.kind)) {
      return op;
    }
    if (filter.resourceKeys && filter.resourceKeys.includes(op.resourceKey)) {
      return op;
    }
    if (
      filter.resourcePrefixes &&
      filter.resourcePrefixes.some((prefix) => op.resourceKey.startsWith(prefix))
    ) {
      return op;
    }
  }
  return null;
}

export function selectVisibleOperations(
  operations: readonly OperationSnapshot[],
  opts?: {
    dismissedIds?: ReadonlySet<string> | readonly string[];
    sessionOpIds?: ReadonlySet<string>;
    kinds?: readonly string[];
    excludeKinds?: readonly string[];
    nowMs?: number;
    recentWindowMs?: number;
  },
): OperationSnapshot[] {
  const dismissed =
    opts?.dismissedIds instanceof Set
      ? opts.dismissedIds
      : new Set(opts?.dismissedIds ?? []);
  const sessionOps = opts?.sessionOpIds;
  const kinds = opts?.kinds;
  const excludeKinds = opts?.excludeKinds;
  const nowMs = opts?.nowMs ?? Date.now();
  const recentWindowMs = opts?.recentWindowMs ?? RECENT_TERMINAL_OP_WINDOW_MS;

  const seenTerminalBuckets = new Set<string>();
  const visible: OperationSnapshot[] = [];
  for (const op of operations) {
    if (kinds && !kinds.includes(op.kind)) {
      continue;
    }
    if (excludeKinds && excludeKinds.includes(op.kind)) {
      continue;
    }
    if (isOperationActive(op)) {
      visible.push(op);
      continue;
    }
    if (dismissed.has(op.operationId)) {
      continue;
    }
    if (op.operationStatus === 'interrupted') {
      visible.push(op);
      continue;
    }
    const ts = op.finishedAtMs ?? op.updatedAtMs;
    const isSessionOp = Boolean(sessionOps?.has(op.operationId));
    const isRecent = ts > 0 && nowMs >= ts && nowMs - ts <= recentWindowMs;
    if (!isSessionOp && !isRecent) {
      continue;
    }
    const bucketKey = op.resourceKey || op.kind || op.operationId;
    if (!seenTerminalBuckets.has(bucketKey)) {
      seenTerminalBuckets.add(bucketKey);
      visible.push(op);
    }
  }
  return visible;
}
