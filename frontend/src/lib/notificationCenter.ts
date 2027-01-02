export type NotificationStatus =
  | 'queued'
  | 'running'
  | 'succeeded'
  | 'failed'
  | 'interrupted'
  | 'notice';
export type NotificationProgressMode = 'determinate' | 'indeterminate';
export type NotificationActionKind =
  | 'hub_cancel_download'
  | 'hub_cancel_batch_update'
  | 'hub_open_update_center';

export interface NotificationLinkAction {
  label: string;
  href: string;
  download?: string;
}

export interface NotificationItem {
  id: string;
  ownerPluginId: string;
  ownerLabel: string;
  title: string;
  status: NotificationStatus;
  stage: string;
  progressMode: NotificationProgressMode;
  percent: number | null;
  detail: string;
  error: string | null;
  actionKind: NotificationActionKind | null;
  actionTarget: string | null;
  linkAction: NotificationLinkAction | null;
  testId: string | null;
  leaseMs: number | null;
  createdAtMs: number;
  updatedAtMs: number;
  finishedAtMs: number | null;
}

export interface NotificationPublishInput {
  id: string;
  title: string;
  status: NotificationStatus;
  stage?: string;
  progressMode?: NotificationProgressMode;
  percent?: number | null;
  detail?: string;
  error?: string | null;
  actionKind?: NotificationActionKind | null;
  actionTarget?: string | null;
  linkAction?: NotificationLinkAction | null;
  testId?: string | null;
  leaseMs?: number | null;
  ownerPluginId?: string;
  ownerLabel?: string;
}

export interface NotificationSummary {
  totalCount: number;
  badgeText: string;
  activeCount: number;
  hasError: boolean;
  badgeTone: 'danger' | 'primary';
  hasClearable: boolean;
  clearableNoticeCount: number;
  clearableTerminalCount: number;
}

export interface NotificationBroadcastEvent {
  type: 'sync' | 'dismiss';
  ids?: string[];
  sourceTabId: string;
  ts: number;
}

const VALID_STATUSES = new Set<NotificationStatus>([
  'queued',
  'running',
  'succeeded',
  'failed',
  'interrupted',
  'notice',
]);

export const NOTIFICATION_CHANNEL_NAME = 'xiaomi_nas_notifications_v1';
export const NOTIFICATION_ACTIVE_POLL_MS = 1200;
export const NOTIFICATION_IDLE_POLL_MS = 15000;
export const NOTIFICATION_HEARTBEAT_INTERVAL_MS = 20000;
export const MAX_RETAINED_NOTIFICATIONS = 64;
export const TOAST_AUTO_DISMISS_MS = 5000;
export const NOTIFICATION_RETENTION_HINT = `普通通知无时间期限，长期保留直至手动清除；通知中心最多保留 ${MAX_RETAINED_NOTIFICATIONS} 条，达到容量上限时可能清除最旧记录（批量清空会保留进行中任务）。`;

export function isNotificationActive(
  item: Pick<NotificationItem, 'status'> | null | undefined,
): boolean {
  if (!item) {
    return false;
  }
  return item.status === 'queued' || item.status === 'running';
}

export function isPlainTextNotification(
  item: Pick<NotificationItem, 'status'> | null | undefined,
): boolean {
  return item?.status === 'notice';
}

const TRANSITION_STATUS_LABELS: Partial<Record<NotificationStatus, string>> = {
  succeeded: '已完成',
  failed: '已失败',
  interrupted: '重启中断',
};

/**
 * Formats a concise screen-reader announcement for meaningful notification status transitions
 * (e.g. entering succeeded / failed / interrupted) while ignoring routine progress ticks.
 */
export function formatNotificationTransitionAnnouncement(
  prev: readonly NotificationItem[],
  next: readonly NotificationItem[],
): string | null {
  const prevById = new Map<string, NotificationStatus>();
  for (const item of prev) {
    prevById.set(item.id, item.status);
  }
  const messages: string[] = [];
  for (const item of next) {
    const prevStatus = prevById.get(item.id);
    if (prevStatus === item.status) {
      continue;
    }
    if (item.status === 'notice') {
      if (prevStatus === undefined) {
        messages.push(item.detail ? `${item.title}：${item.detail}` : item.title);
      }
      continue;
    }
    const label = TRANSITION_STATUS_LABELS[item.status];
    if (!label) {
      continue;
    }
    const detail =
      item.status === 'failed' || item.status === 'interrupted'
        ? item.error || item.detail
        : '';
    messages.push(detail ? `${item.title}：${label}，${detail}` : `${item.title}：${label}`);
  }
  return messages.length > 0 ? messages.join('；') : null;
}

export function sanitizeNotificationLinkAction(raw: unknown): NotificationLinkAction | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  const label = typeof obj.label === 'string' ? obj.label.trim().slice(0, 48) : '';
  const href = typeof obj.href === 'string' ? obj.href.trim() : '';
  if (!label || !href || href.length > 512) {
    return null;
  }
  // eslint-disable-next-line no-control-regex -- reject ASCII control characters in notification hrefs
  if (/[\x00-\x1f\x7f\\<>"]/.test(href) || !href.startsWith('/') || href.startsWith('//')) {
    return null;
  }
  const pathOnly = href.split(/[?#]/)[0];
  let decodedPath = pathOnly;
  try {
    decodedPath = decodeURIComponent(pathOnly);
  } catch {
    return null;
  }
  if (
    decodedPath.includes('\\') ||
    pathOnly.split('/').includes('..') ||
    decodedPath.split('/').includes('..')
  ) {
    return null;
  }
  const download =
    typeof obj.download === 'string' && obj.download.trim()
      ? obj.download.trim().slice(0, 128)
      : undefined;
  // eslint-disable-next-line no-control-regex -- reject ASCII control characters in download filenames
  if (download && (/[\\/]/.test(download) || /[\x00-\x1f\x7f<>"]/.test(download))) {
    return null;
  }
  return download ? { label, href, download } : { label, href };
}

export function normalizeNotificationItem(raw: unknown): NotificationItem | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  const id = typeof obj.id === 'string' ? obj.id.trim() : '';
  if (!id || id.length > 96) {
    return null;
  }
  const ownerPluginId =
    typeof obj.ownerPluginId === 'string' && obj.ownerPluginId.trim()
      ? obj.ownerPluginId.trim().slice(0, 64)
      : 'hub';
  const ownerLabel =
    typeof obj.ownerLabel === 'string' && obj.ownerLabel.trim()
      ? obj.ownerLabel.trim().slice(0, 64)
      : ownerPluginId === 'hub'
        ? '插件中心'
        : ownerPluginId;
  const title =
    typeof obj.title === 'string' && obj.title.trim()
      ? obj.title.trim().slice(0, 160)
      : id;
  const rawStatus = typeof obj.status === 'string' ? obj.status.trim() : 'running';
  const status: NotificationStatus = VALID_STATUSES.has(rawStatus as NotificationStatus)
    ? (rawStatus as NotificationStatus)
    : 'running';

  const isNotice = status === 'notice';
  const rawPercent =
    !isNotice && typeof obj.percent === 'number' && Number.isFinite(obj.percent)
      ? Math.max(0, Math.min(100, Math.round(obj.percent * 10) / 10))
      : null;
  const rawMode = isNotice
    ? 'indeterminate'
    : obj.progressMode === 'determinate' || obj.progressMode === 'indeterminate'
      ? obj.progressMode
      : rawPercent !== null
        ? 'determinate'
        : 'indeterminate';
  const progressMode: NotificationProgressMode =
    !isNotice && rawMode === 'determinate' && rawPercent !== null ? 'determinate' : 'indeterminate';
  const percent = progressMode === 'determinate' ? rawPercent : null;

  const actionKind: NotificationActionKind | null =
    isNotificationActive({ status }) &&
    (obj.actionKind === 'hub_cancel_download' || obj.actionKind === 'hub_cancel_batch_update')
      ? obj.actionKind
      : (status === 'failed' || status === 'interrupted') &&
          obj.actionKind === 'hub_open_update_center'
        ? obj.actionKind
        : null;
  const actionTarget =
    actionKind && typeof obj.actionTarget === 'string' && obj.actionTarget.trim()
      ? obj.actionTarget.trim().slice(0, 96)
      : null;

  const createdAtMs =
    typeof obj.createdAtMs === 'number' && Number.isFinite(obj.createdAtMs)
      ? obj.createdAtMs
      : 0;
  const updatedAtMs =
    typeof obj.updatedAtMs === 'number' && Number.isFinite(obj.updatedAtMs)
      ? obj.updatedAtMs
      : createdAtMs;
  const finishedAtMs =
    !isNotice && typeof obj.finishedAtMs === 'number' && Number.isFinite(obj.finishedAtMs)
      ? obj.finishedAtMs
      : null;
  const leaseMs =
    isNotificationActive({ status }) &&
    typeof obj.leaseMs === 'number' &&
    Number.isFinite(obj.leaseMs)
      ? obj.leaseMs
      : null;

  return {
    id,
    ownerPluginId,
    ownerLabel,
    title,
    status,
    stage: typeof obj.stage === 'string' ? obj.stage : '',
    progressMode,
    percent,
    detail: typeof obj.detail === 'string' ? obj.detail : '',
    error: typeof obj.error === 'string' && obj.error ? obj.error : null,
    actionKind: actionTarget ? actionKind : null,
    actionTarget,
    linkAction: sanitizeNotificationLinkAction(obj.linkAction),
    testId:
      typeof obj.testId === 'string' && obj.testId.trim()
        ? obj.testId.trim().slice(0, 96)
        : null,
    leaseMs,
    createdAtMs,
    updatedAtMs,
    finishedAtMs,
  };
}

export interface NotificationRelativeTime {
  label: string;
  title: string;
  dateTime: string;
}

export function formatNotificationRelativeTime(
  item: Pick<NotificationItem, 'createdAtMs' | 'updatedAtMs' | 'finishedAtMs'>,
  nowMs: number = Date.now(),
): NotificationRelativeTime | null {
  const candidates = [item.finishedAtMs, item.updatedAtMs, item.createdAtMs];
  let tsMs = 0;
  for (const cand of candidates) {
    if (typeof cand === 'number' && Number.isFinite(cand) && cand > 0) {
      tsMs = cand;
      break;
    }
  }
  if (tsMs <= 0) {
    return null;
  }
  const date = new Date(tsMs);
  if (Number.isNaN(date.getTime())) {
    return null;
  }
  const yyyy = date.getFullYear();
  const mm = String(date.getMonth() + 1).padStart(2, '0');
  const dd = String(date.getDate()).padStart(2, '0');
  const hh = String(date.getHours()).padStart(2, '0');
  const mi = String(date.getMinutes()).padStart(2, '0');
  const ss = String(date.getSeconds()).padStart(2, '0');
  const title = `${yyyy}-${mm}-${dd} ${hh}:${mi}:${ss}`;
  const dateTime = date.toISOString();

  const effectiveNow = Number.isFinite(nowMs) ? nowMs : Date.now();
  const diffMs = Math.max(0, effectiveNow - tsMs);
  let label: string;
  if (diffMs < 60_000) {
    label = '刚刚';
  } else if (diffMs < 3_600_000) {
    label = `${Math.floor(diffMs / 60_000)} 分钟前`;
  } else if (diffMs < 86_400_000) {
    label = `${Math.floor(diffMs / 3_600_000)} 小时前`;
  } else if (diffMs < 7 * 86_400_000) {
    label = `${Math.floor(diffMs / 86_400_000)} 天前`;
  } else {
    label = `${yyyy}-${mm}-${dd} ${hh}:${mi}`;
  }
  return { label, title, dateTime };
}

export function sortNotifications(items: readonly NotificationItem[]): NotificationItem[] {
  return [...items].sort((a, b) => {
    const aActive = isNotificationActive(a) ? 0 : 1;
    const bActive = isNotificationActive(b) ? 0 : 1;
    if (aActive !== bActive) {
      return aActive - bActive;
    }
    if (b.updatedAtMs !== a.updatedAtMs) {
      return b.updatedAtMs - a.updatedAtMs;
    }
    return b.createdAtMs - a.createdAtMs;
  });
}

export function normalizeNotificationList(raw: unknown): NotificationItem[] {
  if (!Array.isArray(raw)) {
    return [];
  }
  const byId = new Map<string, NotificationItem>();
  for (const entry of raw) {
    const item = normalizeNotificationItem(entry);
    if (item && !byId.has(item.id)) {
      byId.set(item.id, item);
    }
  }
  return sortNotifications(Array.from(byId.values()));
}

export function mergeNotificationItem(
  existing: readonly NotificationItem[],
  incoming: NotificationItem,
): NotificationItem[] {
  const next = existing.filter((item) => item.id !== incoming.id);
  next.unshift(incoming);
  return sortNotifications(next).slice(0, MAX_RETAINED_NOTIFICATIONS);
}

export function summarizeNotifications(items: readonly NotificationItem[]): NotificationSummary {
  const totalCount = items.length;
  let activeCount = 0;
  let hasError = false;
  let hasClearable = false;
  let clearableNoticeCount = 0;
  let clearableTerminalCount = 0;
  for (const item of items) {
    if (isNotificationActive(item)) {
      activeCount += 1;
    } else {
      hasClearable = true;
      if (isPlainTextNotification(item)) {
        clearableNoticeCount += 1;
      } else {
        clearableTerminalCount += 1;
      }
    }
    if (item.status === 'failed' || item.status === 'interrupted') {
      hasError = true;
    }
  }
  return {
    totalCount,
    badgeText: totalCount > 99 ? '99+' : totalCount > 0 ? String(totalCount) : '',
    activeCount,
    hasError,
    badgeTone: hasError ? 'danger' : 'primary',
    hasClearable,
    clearableNoticeCount,
    clearableTerminalCount,
  };
}

export interface NotificationClearActionCopy {
  label: string;
  title: string;
  ariaLabel: string;
}

export function getNotificationClearActionCopy(
  summary: Pick<
    NotificationSummary,
    'activeCount' | 'clearableNoticeCount' | 'clearableTerminalCount'
  >,
): NotificationClearActionCopy {
  const keepActiveSuffix = summary.activeCount > 0 ? '（进行中任务保留）' : '';
  if (summary.clearableNoticeCount > 0 && summary.clearableTerminalCount > 0) {
    const desc = `清空已结束任务和普通通知${keepActiveSuffix}`;
    return { label: '清空通知', title: desc, ariaLabel: desc };
  }
  if (summary.clearableNoticeCount > 0) {
    const desc = `清空所有普通通知${keepActiveSuffix}`;
    return { label: '清空通知', title: desc, ariaLabel: desc };
  }
  const desc = `清空所有已结束任务通知${keepActiveSuffix}`;
  return { label: '清空已结束', title: desc, ariaLabel: desc };
}

function normalizeSafeAssetBase(rawAssetBase?: string | null): string {
  const trimmed = (rawAssetBase ?? '').trim();
  if (!trimmed || /^__[A-Z0-9_]+__$/.test(trimmed)) {
    return '';
  }
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
      return '';
    }
    return parsed.href;
  } catch {
    return '';
  }
}

export function resolveHubNotificationsBase(
  hubBasePrefix?: string | null,
  assetBase?: string | null,
): {
  prefixKey: string;
  notificationsBase: string;
  cancelDownloadUrl: string;
  cancelBatchUpdateUrl: string;
} {
  let raw = (hubBasePrefix ?? '').trim().replace(/^\/[A-Za-z]:(?=\/|$)/, '');
  if (/^__[A-Z0-9_]+__$/.test(raw)) {
    raw = '';
  }
  if (
    raw &&
    (raw.includes('\\') ||
      /^\/\//.test(raw) ||
      /^[A-Za-z][A-Za-z0-9+.-]*:/.test(raw) ||
      raw.split(/[?#]/)[0].split('/').includes('..'))
  ) {
    raw = '';
  }
  raw = raw.split(/[?#]/)[0];

  const safeAssetBase = normalizeSafeAssetBase(assetBase);
  const joinAsset = (rel: string): string => {
    if (!safeAssetBase || typeof URL !== 'function') {
      return rel;
    }
    try {
      return new URL(rel, safeAssetBase).href;
    } catch {
      return rel;
    }
  };

  if (!raw) {
    return {
      prefixKey: '/',
      notificationsBase: joinAsset('./api/notifications'),
      cancelDownloadUrl: joinAsset('./api/install/cancel'),
      cancelBatchUpdateUrl: joinAsset('./api/updates/batch/cancel'),
    };
  }
  if (raw === '/') {
    return {
      prefixKey: '/',
      notificationsBase: joinAsset('/api/notifications'),
      cancelDownloadUrl: joinAsset('/api/install/cancel'),
      cancelBatchUpdateUrl: joinAsset('/api/updates/batch/cancel'),
    };
  }
  const trimmed = raw.replace(/\/+$/, '');
  const prefixKey = trimmed || '/';
  return {
    prefixKey,
    notificationsBase: joinAsset(`${trimmed}/api/notifications`),
    cancelDownloadUrl: joinAsset(`${trimmed}/api/install/cancel`),
    cancelBatchUpdateUrl: joinAsset(`${trimmed}/api/updates/batch/cancel`),
  };
}

export interface NotificationBroadcastChannelHandle {
  post: (event: Omit<NotificationBroadcastEvent, 'sourceTabId' | 'ts'>) => void;
  subscribe: (listener: (event: NotificationBroadcastEvent) => void) => () => void;
  close: () => void;
}

export function createNotificationBroadcastChannel(
  tabId: string,
): NotificationBroadcastChannelHandle | null {
  if (typeof BroadcastChannel === 'undefined') {
    return null;
  }
  try {
    const channel = new BroadcastChannel(NOTIFICATION_CHANNEL_NAME);
    return {
      post(event) {
        try {
          channel.postMessage({
            ...event,
            sourceTabId: tabId,
            ts: Date.now(),
          } satisfies NotificationBroadcastEvent);
        } catch {
          // Ignore closed channel errors
        }
      },
      subscribe(listener) {
        const onMessage = (ev: MessageEvent<unknown>) => {
          const data = ev.data as Partial<NotificationBroadcastEvent> | null;
          if (!data || typeof data !== 'object' || data.sourceTabId === tabId) {
            return;
          }
          if (data.type !== 'sync' && data.type !== 'dismiss') {
            return;
          }
          listener({
            type: data.type,
            ids: Array.isArray(data.ids) ? data.ids.filter((v): v is string => typeof v === 'string') : undefined,
            sourceTabId: String(data.sourceTabId || ''),
            ts: typeof data.ts === 'number' ? data.ts : Date.now(),
          });
        };
        channel.addEventListener('message', onMessage);
        return () => channel.removeEventListener('message', onMessage);
      },
      close() {
        try {
          channel.close();
        } catch {
          // Ignore close errors
        }
      },
    };
  } catch {
    return null;
  }
}

export type NotificationPublishResult = 'ok' | 'dismissed' | 'failed';

export interface NotificationSyncListResponse {
  ok: boolean;
  notifications: NotificationItem[] | null;
}

export interface NotificationSyncMutationResponse {
  ok: boolean;
  notifications?: NotificationItem[] | null;
  dismissedCount?: number;
  conflict?: boolean;
  error?: string;
}

export interface NotificationSyncClient {
  fetchList: () => Promise<NotificationSyncListResponse>;
  upsert: (input: NotificationPublishInput) => Promise<NotificationSyncMutationResponse>;
  heartbeat: (id: string, ownerPluginId: string) => Promise<{ ok: boolean; alive: boolean }>;
  remove: (id: string, ownerPluginId: string) => Promise<NotificationSyncMutationResponse>;
  dismiss: (opts: { id?: string; clearFinished?: boolean }) => Promise<NotificationSyncMutationResponse>;
}

export interface NotificationSyncControllerOptions {
  ownerPluginId: string;
  ownerLabel: string;
  client: NotificationSyncClient;
  onNotificationsChange: (items: NotificationItem[]) => void;
  onAnnounce?: (message: string) => void;
  onToast?: (message: string) => void;
  onBroadcast?: (event: Omit<NotificationBroadcastEvent, 'sourceTabId' | 'ts'>) => void;
}

export class NotificationSyncController {
  private ownerPluginId: string;
  private ownerLabel: string;
  private suspended = false;
  private notifications: NotificationItem[] = [];
  private baselineInitialized = false;
  private baselineNotifications: NotificationItem[] = [];
  private syncSeq = 0;
  private activeTokenSeq = 0;
  private readonly publishedActiveOwners = new Map<string, string>();
  private readonly activeTokens = new Map<string, number>();
  private readonly locallyDismissedIds = new Set<string>();
  private readonly opts: NotificationSyncControllerOptions;

  constructor(opts: NotificationSyncControllerOptions) {
    this.opts = opts;
    this.ownerPluginId = opts.ownerPluginId;
    this.ownerLabel = opts.ownerLabel;
  }

  configure(next: { ownerPluginId: string; ownerLabel: string; suspended: boolean }): void {
    this.ownerPluginId = next.ownerPluginId;
    this.ownerLabel = next.ownerLabel;
    this.suspended = next.suspended;
  }

  getNotifications(): readonly NotificationItem[] {
    return this.notifications;
  }

  getPublishedActiveOwners(): ReadonlyMap<string, string> {
    return this.publishedActiveOwners;
  }

  resetAnnouncementBaseline(): void {
    this.baselineInitialized = false;
    this.baselineNotifications = [];
  }

  clearNotifications(): void {
    this.syncSeq += 1;
    this.resetAnnouncementBaseline();
    if (this.notifications.length > 0) {
      this.notifications = [];
      this.opts.onNotificationsChange([]);
    }
  }

  applyExternalDismiss(ids: readonly string[]): void {
    if (ids.length === 0) {
      return;
    }
    const idSet = new Set(ids);
    for (const id of ids) {
      this.locallyDismissedIds.add(id);
    }
    this.syncSeq += 1;
    const filtered = this.notifications.filter((item) => !idSet.has(item.id));
    if (filtered.length !== this.notifications.length) {
      this.commitNotifications(filtered, 'optimistic');
    }
  }

  private commitNotifications(
    next: NotificationItem[],
    mode: 'sync' | 'optimistic' | 'rollback' = 'sync',
  ): void {
    this.notifications = next;
    if (mode === 'sync') {
      if (!this.baselineInitialized) {
        this.baselineInitialized = true;
        this.baselineNotifications = next;
      } else {
        const message = formatNotificationTransitionAnnouncement(this.baselineNotifications, next);
        this.baselineNotifications = next;
        if (message) {
          this.opts.onAnnounce?.(message);
        }
      }
    } else if (mode === 'optimistic') {
      if (this.baselineInitialized) {
        const message = formatNotificationTransitionAnnouncement(this.baselineNotifications, next);
        this.baselineNotifications = next;
        if (message) {
          this.opts.onAnnounce?.(message);
        }
      }
    } else if (this.baselineInitialized) {
      this.baselineNotifications = next;
    }
    this.opts.onNotificationsChange(next);
  }

  async refresh(): Promise<void> {
    if (this.suspended) {
      return;
    }
    const seq = ++this.syncSeq;
    const res = await this.opts.client.fetchList();
    if (this.suspended || seq !== this.syncSeq) {
      return;
    }
    if (res.ok && res.notifications) {
      this.commitNotifications(res.notifications, 'sync');
    }
  }

  async publish(input: NotificationPublishInput): Promise<NotificationPublishResult> {
    const effectiveOwner = input.ownerPluginId ?? this.ownerPluginId;
    const effectiveOwnerLabel = input.ownerLabel ?? this.ownerLabel;
    const isActive = isNotificationActive({ status: input.status });

    if (!isActive && this.locallyDismissedIds.has(input.id)) {
      return 'dismissed';
    }

    const prevOwner = this.publishedActiveOwners.get(input.id);
    const wasActive = prevOwner !== undefined;
    const prevToken = this.activeTokens.get(input.id);
    const myToken = ++this.activeTokenSeq;
    this.activeTokens.set(input.id, myToken);

    if (isActive) {
      this.locallyDismissedIds.delete(input.id);
      this.publishedActiveOwners.set(input.id, effectiveOwner);
    } else {
      this.publishedActiveOwners.delete(input.id);
    }

    const reqSeq = ++this.syncSeq;
    if (isActive || wasActive) {
      const nowMs = Date.now();
      const optimistic = normalizeNotificationItem({
        ...input,
        ownerPluginId: effectiveOwner,
        ownerLabel: effectiveOwnerLabel,
        createdAtMs: nowMs,
        updatedAtMs: nowMs,
        finishedAtMs: isActive ? null : nowMs,
      });
      if (optimistic) {
        this.commitNotifications(mergeNotificationItem(this.notifications, optimistic), 'optimistic');
      }
    }

    const res = await this.opts.client.upsert({
      ...input,
      ownerPluginId: effectiveOwner,
      ownerLabel: effectiveOwnerLabel,
    });
    if (!res.ok) {
      if (this.activeTokens.get(input.id) === myToken) {
        if (wasActive && prevOwner !== undefined) {
          this.publishedActiveOwners.set(input.id, prevOwner);
          if (prevToken !== undefined) {
            this.activeTokens.set(input.id, prevToken);
          }
        } else {
          this.publishedActiveOwners.delete(input.id);
          this.activeTokens.delete(input.id);
        }
      }
      if (isActive || wasActive) {
        if (!wasActive && reqSeq === this.syncSeq) {
          this.syncSeq += 1;
          this.commitNotifications(
            this.notifications.filter((item) => item.id !== input.id),
            'rollback',
          );
        }
        void this.refresh();
      }
      return 'failed';
    }
    if (res.notifications) {
      if (reqSeq === this.syncSeq) {
        this.commitNotifications(res.notifications, 'sync');
      } else {
        void this.refresh();
      }
      this.opts.onBroadcast?.({ type: 'sync' });
      return res.notifications.some((item) => item.id === input.id) ? 'ok' : 'dismissed';
    }
    return 'ok';
  }

  async remove(id: string): Promise<void> {
    this.publishedActiveOwners.delete(id);
    this.activeTokens.delete(id);
    this.locallyDismissedIds.delete(id);
    const reqSeq = ++this.syncSeq;
    this.commitNotifications(
      this.notifications.filter((item) => item.id !== id),
      'optimistic',
    );

    const res = await this.opts.client.remove(id, this.ownerPluginId);
    if (res.ok && res.notifications) {
      if (reqSeq === this.syncSeq) {
        this.commitNotifications(res.notifications, 'sync');
      } else {
        void this.refresh();
      }
      this.opts.onBroadcast?.({ type: 'sync' });
    }
  }

  async dismiss(id: string): Promise<boolean> {
    const target = this.notifications.find((item) => item.id === id) ?? null;
    if (target && isNotificationActive(target)) {
      return false;
    }
    this.locallyDismissedIds.add(id);
    const reqSeq = ++this.syncSeq;
    this.commitNotifications(
      this.notifications.filter((item) => item.id !== id),
      'optimistic',
    );

    const res = await this.opts.client.dismiss({ id });
    if (!res.ok) {
      this.locallyDismissedIds.delete(id);
      this.syncSeq += 1;
      if (target) {
        this.commitNotifications(mergeNotificationItem(this.notifications, target), 'rollback');
      }
      this.opts.onToast?.(
        res.error || (res.conflict ? '进行中的通知暂不可清除' : '清除通知失败，请稍后重试'),
      );
      await this.refresh();
      return false;
    }
    if (res.notifications) {
      if (reqSeq === this.syncSeq) {
        this.commitNotifications(res.notifications, 'sync');
      } else {
        void this.refresh();
      }
    }
    this.opts.onBroadcast?.({ type: 'dismiss', ids: [id] });
    return true;
  }

  async clearFinished(): Promise<number> {
    const clearableItems = this.notifications.filter((item) => !isNotificationActive(item));
    const clearableIds = clearableItems.map((item) => item.id);
    if (clearableIds.length === 0) {
      return 0;
    }
    const clearableSet = new Set(clearableIds);
    for (const id of clearableIds) {
      this.locallyDismissedIds.add(id);
    }
    const reqSeq = ++this.syncSeq;
    this.commitNotifications(
      this.notifications.filter((item) => !clearableSet.has(item.id)),
      'optimistic',
    );

    const res = await this.opts.client.dismiss({ clearFinished: true });
    if (!res.ok) {
      for (const id of clearableIds) {
        this.locallyDismissedIds.delete(id);
      }
      this.syncSeq += 1;
      let restored = this.notifications;
      const existingIds = new Set(restored.map((item) => item.id));
      for (const item of clearableItems) {
        if (!existingIds.has(item.id)) {
          restored = mergeNotificationItem(restored, item);
        }
      }
      this.commitNotifications(restored, 'rollback');
      this.opts.onToast?.(res.error || '清空通知失败，请稍后重试');
      await this.refresh();
      return 0;
    }
    if (res.notifications) {
      if (reqSeq === this.syncSeq) {
        this.commitNotifications(res.notifications, 'sync');
      } else {
        void this.refresh();
      }
    }
    this.opts.onBroadcast?.({ type: 'dismiss', ids: clearableIds });
    return res.dismissedCount ?? clearableIds.length;
  }

  async runHeartbeats(): Promise<void> {
    if (this.suspended || this.publishedActiveOwners.size === 0) {
      return;
    }
    const snapshot = Array.from(this.publishedActiveOwners.entries()).map(([id, owner]) => ({
      id,
      owner,
      token: this.activeTokens.get(id),
    }));
    await Promise.all(
      snapshot.map(async ({ id, owner, token }) => {
        const res = await this.opts.client.heartbeat(id, owner);
        if (res.ok && res.alive === false && this.activeTokens.get(id) === token) {
          this.publishedActiveOwners.delete(id);
        }
      }),
    );
  }
}

export type ToastTone = 'info' | 'success' | 'warn' | 'error';

export type LiveAnnouncementPoliteness = 'polite' | 'assertive';

export interface ToastOptions {
  tone?: ToastTone;
  durationMs?: number;
}

export function getToastAnnouncementPoliteness(tone: ToastTone): LiveAnnouncementPoliteness {
  return tone === 'warn' || tone === 'error' ? 'assertive' : 'polite';
}

export function resolveToastDurationMs(options?: ToastOptions): number {
  const custom = options?.durationMs;
  if (typeof custom === 'number' && Number.isFinite(custom) && custom > 0) {
    return custom;
  }
  return TOAST_AUTO_DISMISS_MS;
}

export type ToastPauseReason = 'hover' | 'focus' | 'hidden';

export interface ToastAutoDismissControllerOptions {
  onExpire: () => void;
  scheduleTimer: (fn: () => void, delayMs: number) => number;
  clearTimer: (id: number) => void;
  now?: () => number;
  initiallyHidden?: boolean;
}

export class ToastAutoDismissController {
  private readonly onExpire: () => void;
  private readonly scheduleTimer: (fn: () => void, delayMs: number) => number;
  private readonly clearTimer: (id: number) => void;
  private readonly now: () => number;

  private active = false;
  private remainingMs = 0;
  private startedAtMs: number | null = null;
  private timerId: number | null = null;
  private hovered = false;
  private focused = false;
  private hidden: boolean;

  constructor(opts: ToastAutoDismissControllerOptions) {
    this.onExpire = opts.onExpire;
    this.scheduleTimer = opts.scheduleTimer;
    this.clearTimer = opts.clearTimer;
    this.now = opts.now ?? (() => Date.now());
    this.hidden = Boolean(opts.initiallyHidden);
  }

  isPaused(): boolean {
    return this.hovered || this.focused || this.hidden;
  }

  getRemainingMs(): number {
    if (!this.active) {
      return 0;
    }
    if (this.timerId !== null && this.startedAtMs !== null) {
      const elapsed = Math.max(0, this.now() - this.startedAtMs);
      return Math.max(0, this.remainingMs - elapsed);
    }
    return this.remainingMs;
  }

  private clearActiveTimer(): void {
    if (this.timerId !== null) {
      this.clearTimer(this.timerId);
      this.timerId = null;
    }
    this.startedAtMs = null;
  }

  private armTimer(): void {
    if (!this.active || this.isPaused() || this.timerId !== null) {
      return;
    }
    const delay = Math.max(0, this.remainingMs);
    this.startedAtMs = this.now();
    this.timerId = this.scheduleTimer(() => {
      this.timerId = null;
      this.startedAtMs = null;
      this.active = false;
      this.remainingMs = 0;
      this.hovered = false;
      this.focused = false;
      this.onExpire();
    }, delay);
  }

  start(durationMs: number): void {
    this.clearActiveTimer();
    this.active = true;
    this.hovered = false;
    this.focused = false;
    this.remainingMs = Math.max(0, durationMs);
    if (!this.isPaused()) {
      this.armTimer();
    }
  }

  setPausedReason(reason: ToastPauseReason, value: boolean): void {
    if (reason === 'hover') {
      this.hovered = value;
    } else if (reason === 'focus') {
      this.focused = value;
    } else {
      this.hidden = value;
    }

    if (!this.active) {
      return;
    }

    if (this.isPaused()) {
      if (this.timerId !== null && this.startedAtMs !== null) {
        const elapsed = Math.max(0, this.now() - this.startedAtMs);
        this.remainingMs = Math.max(0, this.remainingMs - elapsed);
        this.clearActiveTimer();
      }
      return;
    }

    if (this.timerId === null) {
      this.armTimer();
    }
  }

  stop(): void {
    this.clearActiveTimer();
    this.active = false;
    this.remainingMs = 0;
    this.hovered = false;
    this.focused = false;
  }
}

export type ToastHandler = (message: string, options?: ToastOptions) => void;

export interface GlobalToastHost {
  __hgShowToast?: ToastHandler;
}

const globalToastStacks = new WeakMap<GlobalToastHost, Array<ToastHandler>>();

/** Bind a global Toast callback onto `target`, restoring the previous live callback on unbind. */
export function bindGlobalToastHandler(
  target: GlobalToastHost | null | undefined,
  handler: ToastHandler,
): () => void {
  if (!target) {
    return () => {};
  }
  let stack = globalToastStacks.get(target);
  if (!stack) {
    stack = [];
    globalToastStacks.set(target, stack);
  }
  stack.push(handler);
  target.__hgShowToast = handler;
  let active = true;
  return () => {
    if (!active) {
      return;
    }
    active = false;
    const currentStack = globalToastStacks.get(target);
    if (!currentStack) {
      if (target.__hgShowToast === handler) {
        delete target.__hgShowToast;
      }
      return;
    }
    const idx = currentStack.lastIndexOf(handler);
    if (idx !== -1) {
      currentStack.splice(idx, 1);
    }
    if (currentStack.length > 0) {
      target.__hgShowToast = currentStack[currentStack.length - 1];
    } else {
      globalToastStacks.delete(target);
      if (target.__hgShowToast === handler) {
        delete target.__hgShowToast;
      }
    }
  };
}
