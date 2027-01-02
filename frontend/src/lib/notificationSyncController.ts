import {
  NOTIFICATION_CHANNEL_NAME,
  formatNotificationTransitionAnnouncement,
  isNotificationActive,
  mergeNotificationItem,
  normalizeNotificationItem,
  type NotificationBroadcastEvent,
  type NotificationItem,
  type NotificationPublishInput,
} from './notificationCenter';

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
