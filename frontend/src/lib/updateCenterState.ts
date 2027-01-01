import type { AutoUpdateStatusPayload } from './autoUpdateState';

export type UpdateIgnoreMode = 'none' | 'version' | 'all';

export interface UpdateIgnoreRule {
  mode: 'version' | 'all';
  version?: string;
  ignoredAt?: number;
}

export interface HubUpdateItem {
  targetKey: 'hub';
  id: 'hub';
  name: string;
  currentVersion: string;
  latestVersion: string | null;
  status: 'idle' | 'no_release' | 'up_to_date' | 'available' | 'installing' | 'succeeded' | 'failed';
  message: string;
  error?: string | null;
  checkedAt?: number | null;
  refreshing?: boolean;
  hasUpdate: boolean;
  ignored: boolean;
  ignoreRule: UpdateIgnoreRule | null;
  suppressed?: boolean;
  autoUpdateAllowed?: boolean;
  eligible: boolean;
  ineligibleReason: string;
  canCheck: boolean;
}

export interface PluginUpdateItem {
  targetKey: string;
  id: string;
  name: string;
  icon: string;
  categoryLabel: string;
  installedVersion: string;
  latestVersion: string;
  sourceId: string;
  sourceName: string;
  sourceIssue?: string | null;
  signatureStatus?: 'official' | 'thirdParty' | 'unsigned' | null;
  hasUpdate: boolean;
  ignored: boolean;
  ignoreRule: UpdateIgnoreRule | null;
  suppressed?: boolean;
  eligible: boolean;
  ineligibleReason: string;
  requiresHubUpgrade?: boolean;
  canCheck: boolean;
}

export type BatchItemStatus =
  | 'queued'
  | 'running'
  | 'waiting_restart'
  | 'succeeded'
  | 'failed'
  | 'skipped'
  | 'cancelled'
  | 'interrupted';

export interface BatchUpdateItem {
  targetKey: string;
  targetType: 'hub' | 'plugin';
  targetId: string;
  name: string;
  sourceId: string;
  sourceName: string;
  fromVersion: string;
  toVersion: string;
  status: BatchItemStatus;
  stage: string;
  detail: string;
  percent: number | null;
  progressMode: 'determinate' | 'indeterminate';
  errorCode?: string | null;
  error?: string | null;
  operationId?: string | null;
}

export type BatchUpdateStatus =
  | 'running'
  | 'waiting_hub_restart'
  | 'completed'
  | 'cancelled'
  | 'failed';

export interface BatchUpdateSnapshot {
  batchId: string;
  status: BatchUpdateStatus;
  createdAt: number;
  updatedAt: number;
  finishedAt: number | null;
  cancelRequested: boolean;
  currentTarget: string | null;
  hubFromVersion: string | null;
  hubTargetVersion: string | null;
  items: BatchUpdateItem[];
}

export interface UpdateCenterSnapshot {
  checking: boolean;
  lastCheckedAt: number | null;
  badgeCount: number;
  sourceError?: string | null;
  hub: HubUpdateItem;
  plugins: PluginUpdateItem[];
  batch: BatchUpdateSnapshot | null;
  auto: AutoUpdateStatusPayload | null;
}

export interface SingleCheckOutcome {
  kind:
    | 'update_available'
    | 'ignored_version'
    | 'up_to_date'
    | 'no_release'
    | 'installing'
    | 'manual_only'
    | 'source_unavailable'
    | 'suppressed'
    | 'failed';
  targetKey: string;
  targetName: string;
  latestVersion: string | null;
  ignoredVersion: string | null;
  message: string;
}

export type UnifiedUpdateEntry =
  | { kind: 'hub'; item: HubUpdateItem }
  | { kind: 'plugin'; item: PluginUpdateItem };

export function isHubDisconnectError(
  status: number,
  body: Record<string, unknown> | null | undefined,
): boolean {
  if (status !== 502 && status !== 503 && status !== 504) {
    return false;
  }
  if (!body) {
    return true;
  }
  if (typeof body.errorCode === 'string' && body.errorCode.length > 0) {
    return false;
  }
  if (body.ok === false && typeof body.error === 'string' && body.error.length > 0) {
    return false;
  }
  return true;
}

export function isBatchActive(
  batch: Pick<BatchUpdateSnapshot, 'status'> | null | undefined,
): boolean {
  return batch?.status === 'running' || batch?.status === 'waiting_hub_restart';
}

export function partitionUpdateItems(snapshot: UpdateCenterSnapshot | null): {
  pendingUpdates: UnifiedUpdateEntry[];
  ignoredItems: UnifiedUpdateEntry[];
  upToDateItems: UnifiedUpdateEntry[];
} {
  const pendingUpdates: UnifiedUpdateEntry[] = [];
  const ignoredItems: UnifiedUpdateEntry[] = [];
  const upToDateItems: UnifiedUpdateEntry[] = [];

  if (!snapshot) {
    return { pendingUpdates, ignoredItems, upToDateItems };
  }

  const hub = snapshot.hub;
  const hubEntry: UnifiedUpdateEntry = { kind: 'hub', item: hub };
  if (hub.hasUpdate && hub.ignored) {
    ignoredItems.push(hubEntry);
  } else if (hub.hasUpdate && !hub.ignored) {
    pendingUpdates.push(hubEntry);
  } else if (hub.ignoreRule) {
    ignoredItems.push(hubEntry);
  } else {
    upToDateItems.push(hubEntry);
  }

  for (const plugin of snapshot.plugins) {
    const entry: UnifiedUpdateEntry = { kind: 'plugin', item: plugin };
    if (plugin.hasUpdate && plugin.ignored) {
      ignoredItems.push(entry);
    } else if (plugin.hasUpdate && !plugin.ignored) {
      pendingUpdates.push(entry);
    } else if (plugin.ignoreRule) {
      ignoredItems.push(entry);
    } else {
      upToDateItems.push(entry);
    }
  }

  return { pendingUpdates, ignoredItems, upToDateItems };
}

export function defaultSelectedTargets(pendingUpdates: ReadonlyArray<UnifiedUpdateEntry>): string[] {
  return pendingUpdates
    .filter((entry) => entry.item.eligible && !entry.item.ignored)
    .map((entry) => entry.item.targetKey);
}

export type FocusedBatchVerificationState = 'idle' | 'checking' | 'verified' | 'unverified';
export type FocusedBatchMatchStatus = 'none' | 'checking' | 'unverified' | 'matched' | 'stale';

export function resolveFocusedBatchStatus(
  snapshot: UpdateCenterSnapshot | null | undefined,
  focusedBatchId: string | null | undefined,
  verificationState: FocusedBatchVerificationState = 'verified',
): FocusedBatchMatchStatus {
  const targetId = focusedBatchId?.trim();
  if (!targetId) {
    return 'none';
  }
  if (verificationState === 'checking') {
    return 'checking';
  }
  if (verificationState === 'unverified') {
    return 'unverified';
  }
  if (!snapshot) {
    return verificationState === 'idle' ? 'unverified' : 'none';
  }
  const currentBatchId = snapshot.batch?.batchId?.trim() || '';
  return currentBatchId === targetId ? 'matched' : 'stale';
}

export function collectRetryableBatchTargets(
  snapshot: UpdateCenterSnapshot | null | undefined,
  expectedBatchId?: string | null,
): string[] {
  const batch = snapshot?.batch;
  if (!snapshot || !batch || batch.items.length === 0) {
    return [];
  }
  const normalizedExpected = expectedBatchId?.trim();
  if (normalizedExpected && batch.batchId?.trim() !== normalizedExpected) {
    return [];
  }
  const { pendingUpdates } = partitionUpdateItems(snapshot);
  const eligibleByKey = new Map<string, UnifiedUpdateEntry>();
  for (const entry of pendingUpdates) {
    if (entry.item.eligible && !entry.item.ignored) {
      eligibleByKey.set(entry.item.targetKey, entry);
    }
  }
  const candidates: string[] = [];
  const seen = new Set<string>();
  for (const item of batch.items) {
    if (item.status !== 'failed' && item.status !== 'interrupted') {
      continue;
    }
    if (seen.has(item.targetKey) || !eligibleByKey.has(item.targetKey)) {
      continue;
    }
    seen.add(item.targetKey);
    candidates.push(item.targetKey);
  }
  const includesHub = seen.has('hub');
  return candidates.filter((key) => {
    const entry = eligibleByKey.get(key);
    if (!entry) {
      return false;
    }
    if (entry.kind === 'plugin' && entry.item.requiresHubUpgrade && !includesHub) {
      return false;
    }
    return true;
  });
}

export function formatIgnoreRuleLabel(rule: UpdateIgnoreRule | null | undefined): string {
  if (!rule) {
    return '';
  }
  if (rule.mode === 'all') {
    return '已永久忽略更新';
  }
  return rule.version ? `已忽略 ${rule.version}` : '已忽略当前版本';
}

export function formatUpdateSummaryText(snapshot: UpdateCenterSnapshot | null): string {
  if (!snapshot) {
    return '正在读取更新状态…';
  }
  const batch = snapshot.batch;
  if (isBatchActive(batch) && batch) {
    const total = batch.items.length;
    const done = batch.items.filter((it) => it.status === 'succeeded').length;
    if (batch.status === 'waiting_hub_restart') {
      return `正在更新 Hub 本体（${done + 1}/${total}）`;
    }
    return `正在批量更新（${Math.min(done + 1, total)}/${total}）`;
  }
  if (snapshot.checking) {
    return '正在检查可用更新…';
  }
  const { pendingUpdates } = partitionUpdateItems(snapshot);
  const eligibleCount = pendingUpdates.filter((e) => e.item.eligible).length;
  if (eligibleCount > 0) {
    return `发现 ${eligibleCount} 项可用更新`;
  }
  if (pendingUpdates.length > 0) {
    return `发现 ${pendingUpdates.length} 项更新（暂不可一键安装）`;
  }
  return '所有组件均为最新版本';
}

export function formatSingleCheckToast(outcome: SingleCheckOutcome): string {
  if (outcome.kind === 'ignored_version' && outcome.latestVersion) {
    return `最新版本为 ${outcome.latestVersion}，已配置为忽略该版本`;
  }
  return outcome.message || '已完成更新检查';
}

export function formatBatchTerminalToast(batch: BatchUpdateSnapshot): string {
  const done = batch.items.filter((it) => it.status === 'succeeded').length;
  const failed = batch.items.filter((it) => it.status === 'failed' || it.status === 'interrupted').length;
  const skipped = batch.items.filter((it) => it.status === 'skipped').length;
  const cancelled = batch.items.filter((it) => it.status === 'cancelled').length;

  if (batch.status === 'cancelled') {
    return `批量更新已取消：已完成 ${done} 项，已取消 ${cancelled} 项`;
  }
  if (failed > 0 || skipped > 0) {
    const parts = [`成功 ${done} 项`, `失败 ${failed} 项`];
    if (skipped > 0) {
      parts.push(`跳过 ${skipped} 项`);
    }
    return `批量更新结束（${parts.join('，')}）`;
  }
  return `批量更新已完成，共更新 ${done} 项`;
}

export function computeBatchOverallPercent(batch: BatchUpdateSnapshot): {
  mode: 'determinate' | 'indeterminate';
  percent: number;
  doneCount: number;
  totalCount: number;
} {
  const totalCount = batch.items.length;
  if (totalCount === 0) {
    return { mode: 'indeterminate', percent: 0, doneCount: 0, totalCount: 0 };
  }
  const doneCount = batch.items.filter((it) => it.status === 'succeeded').length;
  const failedCount = batch.items.filter((it) => it.status === 'failed' || it.status === 'interrupted').length;
  const active = batch.items.find((it) => it.status === 'running' || it.status === 'waiting_restart');
  if (batch.status === 'waiting_hub_restart' && doneCount === 0 && failedCount === 0) {
    return { mode: 'indeterminate', percent: 0, doneCount, totalCount };
  }
  const activeFraction =
    active && typeof active.percent === 'number' && Number.isFinite(active.percent)
      ? Math.max(0, Math.min(100, active.percent)) / 100
      : 0;
  const percent = Math.max(0, Math.min(100, ((doneCount + failedCount + activeFraction) / totalCount) * 100));
  if (!isBatchActive(batch)) {
    return { mode: 'determinate', percent: Math.round(percent), doneCount, totalCount };
  }
  return {
    mode: doneCount + failedCount > 0 || activeFraction > 0 ? 'determinate' : 'indeterminate',
    percent: Math.min(99, Math.round(percent)),
    doneCount,
    totalCount,
  };
}
