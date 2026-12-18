import { isOperationActive, type OperationSnapshot } from './operationState.ts';

export type NotificationStatus = 'queued' | 'running' | 'succeeded' | 'failed' | 'interrupted';
export type NotificationProgressMode = 'determinate' | 'indeterminate';
export type NotificationActionKind = 'hub_cancel_download';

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
]);

export const NOTIFICATION_CHANNEL_NAME = 'xiaomi_nas_notifications_v1';
export const NOTIFICATION_ACTIVE_POLL_MS = 1200;
export const NOTIFICATION_IDLE_POLL_MS = 15000;
export const NOTIFICATION_HEARTBEAT_INTERVAL_MS = 20000;
export const TOAST_AUTO_DISMISS_MS = 5000;

export function isNotificationActive(
  item: Pick<NotificationItem, 'status'> | null | undefined,
): boolean {
  if (!item) {
    return false;
  }
  return item.status === 'queued' || item.status === 'running';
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
  const progressMode: NotificationProgressMode =
    rawMode === 'determinate' && rawPercent !== null ? 'determinate' : 'indeterminate';
  const percent = progressMode === 'determinate' ? rawPercent : null;

  const actionKind: NotificationActionKind | null =
    isNotificationActive({ status }) && obj.actionKind === 'hub_cancel_download'
      ? 'hub_cancel_download'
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
    typeof obj.finishedAtMs === 'number' && Number.isFinite(obj.finishedAtMs)
      ? obj.finishedAtMs
      : null;
  const leaseMs =
    typeof obj.leaseMs === 'number' && Number.isFinite(obj.leaseMs)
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
  return sortNotifications(next).slice(0, 64);
}

export function summarizeNotifications(items: readonly NotificationItem[]): NotificationSummary {
  const totalCount = items.length;
  let activeCount = 0;
  let hasError = false;
  let hasClearable = false;
  for (const item of items) {
    if (isNotificationActive(item)) {
      activeCount += 1;
    } else {
      hasClearable = true;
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
  };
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
    };
  }
  if (raw === '/') {
    return {
      prefixKey: '/',
      notificationsBase: joinAsset('/api/notifications'),
      cancelDownloadUrl: joinAsset('/api/install/cancel'),
    };
  }
  const trimmed = raw.replace(/\/+$/, '');
  const prefixKey = trimmed || '/';
  return {
    prefixKey,
    notificationsBase: joinAsset(`${trimmed}/api/notifications`),
    cancelDownloadUrl: joinAsset(`${trimmed}/api/install/cancel`),
  };
}

export function operationToNotificationInput(
  op: OperationSnapshot,
  opts: {
    idPrefix: string;
    ownerPluginId: string;
    ownerLabel: string;
    testId?: string;
    testIdMap?: Readonly<Record<string, string>>;
    leaseMs?: number | null;
  },
): NotificationPublishInput {
  const mappedTestId = opts.testIdMap?.[op.kind] ?? opts.testId ?? null;
  const safeOpId = String(op.operationId ?? '').replace(/[^A-Za-z0-9:._-]/g, '_');
  const id = `${opts.idPrefix}:${safeOpId}`.slice(0, 96);
  return {
    id,
    ownerPluginId: opts.ownerPluginId,
    ownerLabel: opts.ownerLabel,
    title: op.title,
    status: op.operationStatus,
    stage: op.stage,
    progressMode: op.progressMode,
    percent: op.percent,
    detail: op.detail,
    error: op.error,
    testId: mappedTestId,
    leaseMs: opts.leaseMs !== undefined ? opts.leaseMs : isOperationActive(op) ? 180_000 : null,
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

export interface SerialDismissQueue {
  enqueue(id: string): void;
  drain(): Promise<void>;
  size(): number;
  isDraining(): boolean;
}

export function createSerialDismissQueue(opts: {
  canRun: () => boolean;
  runItem: (id: string) => Promise<boolean>;
  onItemFailed?: (id: string) => void;
}): SerialDismissQueue {
  const queue: string[] = [];
  let activeDrain: Promise<void> | null = null;
  let drainToken = 0;

  const drain = (): Promise<void> => {
    if (activeDrain) {
      return activeDrain;
    }
    const myToken = ++drainToken;
    activeDrain = (async () => {
      let stoppedOnFailure = false;
      try {
        while (queue.length > 0 && opts.canRun()) {
          const nextId = queue[0];
          let ok = false;
          try {
            ok = await opts.runItem(nextId);
          } catch {
            ok = false;
          }
          if (queue[0] === nextId) {
            queue.shift();
          }
          if (!ok) {
            stoppedOnFailure = true;
            opts.onItemFailed?.(nextId);
            break;
          }
        }
      } finally {
        if (drainToken === myToken) {
          activeDrain = null;
        }
        if (!stoppedOnFailure && queue.length > 0 && opts.canRun()) {
          void drain();
        }
      }
    })();
    return activeDrain;
  };

  return {
    enqueue(id: string) {
      if (!id || queue.includes(id)) {
        return;
      }
      queue.push(id);
      void drain();
    },
    drain,
    size() {
      return queue.length;
    },
    isDraining() {
      return activeDrain !== null;
    },
  };
}
