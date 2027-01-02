import {
  isNotificationActive,
  isPlainTextNotification,
  normalizeNotificationItem,
  sortNotifications,
  type NotificationItem,
  type NotificationStatus,
} from '../../../../frontend/src/lib/notificationCenter';
import { errorResponse, jsonResponse, type DemoRequestContext } from '../types';
import {
  NOTIF_ID_REGEX,
  NOTIF_OWNER_REGEX,
  NOTIF_TERMINAL_RETENTION_MS,
  type DemoStoredNotification,
  type HubStoreState,
} from './types';

export function pruneExpiredNotifications(state: HubStoreState, nowMs = Date.now()): void {
  for (const [id, rec] of state.notifications.entries()) {
    if (isNotificationActive(rec) || rec.status === 'interrupted' || isPlainTextNotification(rec)) {
      continue;
    }
    if (rec.finishedAtMs !== null && nowMs - rec.finishedAtMs > NOTIF_TERMINAL_RETENTION_MS) {
      state.notifications.delete(id);
    }
  }
}

export function listVisibleNotifications(state: HubStoreState, nowMs = Date.now()): NotificationItem[] {
  pruneExpiredNotifications(state, nowMs);
  const visible: NotificationItem[] = [];
  for (const rec of state.notifications.values()) {
    if (rec.dismissed) {
      continue;
    }
    const { dismissed: _dismissed, lastHeartbeatAtMs: _hb, ...pub } = rec;
    visible.push(pub);
  }
  return sortNotifications(visible);
}

export function evictNotificationsByOwner(state: HubStoreState, ownerPluginId: string): void {
  for (const [id, rec] of state.notifications.entries()) {
    if (rec.ownerPluginId === ownerPluginId) {
      state.notifications.delete(id);
    }
  }
}

export function upsertDemoNotification(
  state: HubStoreState,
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
  const existing = state.notifications.get(id);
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
  const stored: DemoStoredNotification = {
    ...normalized,
    dismissed,
    lastHeartbeatAtMs: nowMs,
  };
  state.notifications.set(id, stored);
  pruneExpiredNotifications(state, nowMs);
  return { ok: true, item: normalized };
}

export function removePluginNotification(state: HubStoreState, id: string, owner: string): boolean {
  return state.notifications.get(id)?.ownerPluginId === owner && state.notifications.delete(id);
}

export function handleNotificationRoutes(state: HubStoreState, req: DemoRequestContext): Response | null {
  const p = req.path;

  if (p === '/api/notifications' && req.method === 'GET') {
    const nowMs = Date.now();
    return jsonResponse({
      ok: true,
      notifications: listVisibleNotifications(state, nowMs),
      serverNowMs: nowMs,
      csrfToken: 'demo-hub-csrf',
    });
  }

  if (p === '/api/notifications/upsert' && req.method === 'POST') {
    const nowMs = Date.now();
    const body = req.bodyJson<Record<string, unknown>>();
    const result = upsertDemoNotification(state, body, nowMs);
    if (!result.ok) {
      return errorResponse(result.error, result.status);
    }
    return jsonResponse({
      ok: true,
      notification: result.item,
      notifications: listVisibleNotifications(state, nowMs),
      serverNowMs: nowMs,
    });
  }

  if (p === '/api/notifications/heartbeat' && req.method === 'POST') {
    const nowMs = Date.now();
    const body = req.bodyJson<{ id?: string; ownerPluginId?: string }>();
    const id = typeof body.id === 'string' ? body.id.trim() : '';
    if (!NOTIF_ID_REGEX.test(id)) {
      return errorResponse('id 格式无效', 400);
    }
    const ownerFilter = typeof body.ownerPluginId === 'string' ? body.ownerPluginId.trim() : null;
    const existing = state.notifications.get(id);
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
    if (!NOTIF_ID_REGEX.test(id)) {
      return errorResponse('id 格式无效', 400);
    }
    const ownerFilter = typeof body.ownerPluginId === 'string' ? body.ownerPluginId.trim() : '';
    if (!NOTIF_OWNER_REGEX.test(ownerFilter)) {
      return errorResponse('ownerPluginId 格式无效', 400);
    }
    const removed = removePluginNotification(state, id, ownerFilter);
    return jsonResponse({
      ok: true,
      removed,
      notifications: listVisibleNotifications(state, nowMs),
      serverNowMs: nowMs,
    });
  }

  if (p === '/api/notifications/dismiss' && req.method === 'POST') {
    const nowMs = Date.now();
    const body = req.bodyJson<{ id?: string; clearFinished?: boolean }>();
    let dismissedCount = 0;
    if (body.clearFinished === true) {
      for (const rec of state.notifications.values()) {
        if (!rec.dismissed && !isNotificationActive(rec)) {
          rec.dismissed = true;
          dismissedCount += 1;
        }
      }
    } else {
      const id = typeof body.id === 'string' ? body.id.trim() : '';
      if (!id) {
        return errorResponse('必须指定 id 或 clearFinished=true', 400);
      }
      if (!NOTIF_ID_REGEX.test(id)) {
        return errorResponse('id 格式无效', 400);
      }
      const rec = state.notifications.get(id);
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
    return jsonResponse({
      ok: true,
      dismissedCount,
      notifications: listVisibleNotifications(state, nowMs),
      serverNowMs: nowMs,
    });
  }

  return null;
}
