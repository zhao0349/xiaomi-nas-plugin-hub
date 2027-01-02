import {
  isNotificationActive,
  isPlainTextNotification,
  normalizeNotificationItem,
  sortNotifications,
  type NotificationItem,
  type NotificationStatus,
} from '../../../../frontend/src/lib/notificationCenter';
import { errorResponse, jsonResponse, type DemoRequestContext } from '../types';

const NOTIF_ID_REGEX = /^[A-Za-z0-9:._-]{1,96}$/;
const NOTIF_OWNER_REGEX = /^(?:hub|[a-z0-9][a-z0-9-]{0,63})$/;
const NOTIF_TERMINAL_RETENTION_MS = 24 * 60 * 60 * 1000;

type DemoStoredNotification = NotificationItem & {
  dismissed: boolean;
  lastHeartbeatAtMs: number;
};

export class DemoNotificationStore {
  private readonly records = new Map<string, DemoStoredNotification>();
  private seq = 0;

  clear(): void {
    this.records.clear();
    this.seq = 0;
  }

  pruneExpired(nowMs = Date.now()): void {
    for (const [id, rec] of this.records.entries()) {
      if (isNotificationActive(rec) || rec.status === 'interrupted' || isPlainTextNotification(rec)) {
        continue;
      }
      if (rec.finishedAtMs !== null && nowMs - rec.finishedAtMs > NOTIF_TERMINAL_RETENTION_MS) {
        this.records.delete(id);
      }
    }
  }

  listVisible(nowMs = Date.now()): NotificationItem[] {
    this.pruneExpired(nowMs);
    const visible: NotificationItem[] = [];
    for (const rec of this.records.values()) {
      if (rec.dismissed) continue;
      const { dismissed: _dismissed, lastHeartbeatAtMs: _hb, ...pub } = rec;
      visible.push(pub);
    }
    return sortNotifications(visible);
  }

  evictByOwner(ownerPluginId: string): void {
    for (const [id, rec] of this.records.entries()) {
      if (rec.ownerPluginId === ownerPluginId) {
        this.records.delete(id);
      }
    }
  }

  upsert(
    raw: Record<string, unknown>,
    nowMs = Date.now(),
  ): { ok: true; item: NotificationItem } | { ok: false; error: string; status: number } {
    const id = typeof raw.id === 'string' ? raw.id.trim() : '';
    if (!NOTIF_ID_REGEX.test(id)) {
      return { ok: false, error: '通知 id 格式无效', status: 400 };
    }
    const ownerPluginId = typeof raw.ownerPluginId === 'string' ? raw.ownerPluginId.trim() : '';
    if (!NOTIF_OWNER_REGEX.test(ownerPluginId)) {
      return { ok: false, error: 'ownerPluginId 格式无效', status: 400 };
    }
    const existing = this.records.get(id);
    if (existing && existing.ownerPluginId !== ownerPluginId) {
      return { ok: false, error: '通知归属发布者不匹配', status: 400 };
    }
    const rawStatus = (typeof raw.status === 'string' ? raw.status.trim() : '') as NotificationStatus;
    const statusProbe = { status: rawStatus };
    const createdAtMs = existing?.createdAtMs ?? nowMs;
    const finishedAtMs =
      isNotificationActive(statusProbe) || isPlainTextNotification(statusProbe)
        ? null
        : existing && existing.finishedAtMs !== null && existing.status === rawStatus
          ? existing.finishedAtMs
          : nowMs;
    const normalized = normalizeNotificationItem({
      ...raw,
      id,
      ownerPluginId,
      createdAtMs,
      updatedAtMs: nowMs,
      finishedAtMs,
    });
    if (!normalized) {
      return { ok: false, error: '通知内容格式无效', status: 400 };
    }
    const dismissed = Boolean(existing?.dismissed && !isNotificationActive(normalized));
    this.records.set(id, { ...normalized, dismissed, lastHeartbeatAtMs: nowMs });
    this.pruneExpired(nowMs);
    return { ok: true, item: normalized };
  }

  recordHubOperation(op: string, title: string, detail: string, nowMs = Date.now()): void {
    this.upsert(
      {
        id: `hub:op:${op}-${++this.seq}`,
        ownerPluginId: 'hub',
        ownerLabel: '插件中心',
        title,
        status: 'succeeded',
        stage: '已完成',
        progressMode: 'determinate',
        percent: 100,
        detail,
      },
      nowMs,
    );
  }

  remove(id: string, owner: string): boolean {
    return this.records.get(id)?.ownerPluginId === owner && this.records.delete(id);
  }

  private visibleResponse(nowMs: number, extra: Record<string, unknown> = {}): Response {
    return jsonResponse({
      ok: true,
      ...extra,
      notifications: this.listVisible(nowMs),
      serverNowMs: nowMs,
    });
  }

  handle(req: DemoRequestContext): Response | null {
    const p = req.path;
    if (p === '/api/notifications' && req.method === 'GET') {
      return this.visibleResponse(Date.now(), { csrfToken: 'demo-hub-csrf' });
    }
    if (p === '/api/notifications/upsert' && req.method === 'POST') {
      const nowMs = Date.now();
      const result = this.upsert(req.bodyJson<Record<string, unknown>>(), nowMs);
      if (!result.ok) return errorResponse(result.error, result.status);
      return this.visibleResponse(nowMs, { notification: result.item });
    }
    if (p === '/api/notifications/heartbeat' && req.method === 'POST') {
      const nowMs = Date.now();
      const body = req.bodyJson<{ id?: string; ownerPluginId?: string }>();
      const id = typeof body.id === 'string' ? body.id.trim() : '';
      if (!NOTIF_ID_REGEX.test(id)) return errorResponse('id 格式无效', 400);
      const ownerFilter = typeof body.ownerPluginId === 'string' ? body.ownerPluginId.trim() : null;
      const existing = this.records.get(id);
      if (
        !existing ||
        !isNotificationActive(existing) ||
        existing.dismissed ||
        (ownerFilter && existing.ownerPluginId !== ownerFilter)
      ) {
        return jsonResponse({ ok: true, alive: false });
      }
      existing.lastHeartbeatAtMs = nowMs;
      return jsonResponse({ ok: true, alive: true });
    }
    if (p === '/api/notifications/remove' && req.method === 'POST') {
      const nowMs = Date.now();
      const body = req.bodyJson<{ id?: string; ownerPluginId?: string }>();
      const id = typeof body.id === 'string' ? body.id.trim() : '';
      if (!NOTIF_ID_REGEX.test(id)) return errorResponse('id 格式无效', 400);
      const ownerFilter = typeof body.ownerPluginId === 'string' ? body.ownerPluginId.trim() : '';
      if (!NOTIF_OWNER_REGEX.test(ownerFilter)) {
        return errorResponse('ownerPluginId 格式无效', 400);
      }
      return this.visibleResponse(nowMs, { removed: this.remove(id, ownerFilter) });
    }
    if (p === '/api/notifications/dismiss' && req.method === 'POST') {
      const nowMs = Date.now();
      const body = req.bodyJson<{ id?: string; clearFinished?: boolean }>();
      let dismissedCount = 0;
      if (body.clearFinished === true) {
        for (const rec of this.records.values()) {
          if (!rec.dismissed && !isNotificationActive(rec)) {
            rec.dismissed = true;
            dismissedCount += 1;
          }
        }
      } else {
        const id = typeof body.id === 'string' ? body.id.trim() : '';
        if (!id) return errorResponse('必须指定 id 或 clearFinished=true', 400);
        if (!NOTIF_ID_REGEX.test(id)) return errorResponse('id 格式无效', 400);
        const rec = this.records.get(id);
        if (rec) {
          if (isNotificationActive(rec)) {
            return errorResponse('进行中的通知暂不可清除', 409, {
              errorCode: 'NOTIFICATION_ACTIVE',
            });
          }
          if (!rec.dismissed) {
            rec.dismissed = true;
            dismissedCount = 1;
          }
        }
      }
      return this.visibleResponse(nowMs, { dismissedCount });
    }
    return null;
  }
}
