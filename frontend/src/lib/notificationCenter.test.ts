import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { NotificationBell } from '../components/NotificationBell.tsx';
import { NotificationCenterProvider } from '../components/NotificationCenterProvider.tsx';
import { ToastBanner } from '../components/ToastBanner.tsx';
import {
  MAX_RETAINED_NOTIFICATIONS,
  NOTIFICATION_RETENTION_HINT,
  NotificationSyncController,
  TOAST_AUTO_DISMISS_MS,
  ToastAutoDismissController,
  bindGlobalToastHandler,
  formatNotificationRelativeTime,
  formatNotificationTransitionAnnouncement,
  getNotificationClearActionCopy,
  getToastAnnouncementPoliteness,
  isNotificationActive,
  isPlainTextNotification,
  mergeNotificationItem,
  normalizeNotificationItem,
  resolveHubNotificationsBase,
  resolveToastDurationMs,
  sanitizeNotificationLinkAction,
  sortNotifications,
  summarizeNotifications,
  type GlobalToastHost,
  type NotificationItem,
  type NotificationSyncClient,
  type ToastOptions,
  type ToastTone,
} from './notificationCenter.ts';
import { NVR_NOTIFICATION_STAGES } from './nvrState.ts';

function makeItem(overrides: Partial<NotificationItem> = {}): NotificationItem {
  return {
    id: 'nvr:op:1',
    ownerPluginId: 'nvr',
    ownerLabel: '摄像头录像',
    title: '导出录像',
    status: 'running',
    stage: '准备中',
    progressMode: 'indeterminate',
    percent: null,
    detail: '',
    error: null,
    actionKind: null,
    actionTarget: null,
    linkAction: null,
    testId: null,
    leaseMs: 90_000,
    createdAtMs: 1000,
    updatedAtMs: 1000,
    finishedAtMs: null,
    ...overrides,
  };
}

test('sanitizeNotificationLinkAction enforces safe same-origin relative URLs', () => {
  assert.deepEqual(
    sanitizeNotificationLinkAction({
      label: '直链下载 MP4',
      href: '/apps/nvr/media/rec-1/file?download=1',
      download: 'rec-1.mp4',
    }),
    {
      label: '直链下载 MP4',
      href: '/apps/nvr/media/rec-1/file?download=1',
      download: 'rec-1.mp4',
    },
  );

  assert.equal(sanitizeNotificationLinkAction({ label: 'ext', href: 'https://evil.example/a' }), null);
  assert.equal(sanitizeNotificationLinkAction({ label: 'proto', href: '//evil.example/a' }), null);
  assert.equal(sanitizeNotificationLinkAction({ label: 'trav', href: '/apps/../etc/passwd' }), null);
  assert.equal(sanitizeNotificationLinkAction({ label: 'encoded', href: '/apps/%2e%2e/secret' }), null);
  assert.equal(sanitizeNotificationLinkAction({ label: 'slash', href: '/ok', download: 'dir/evil.mp4' }), null);
});

test('normalizeNotificationItem clamps progress and strips cancel actions when terminal', () => {
  const active = normalizeNotificationItem({
    id: 'hub:op:dl-1',
    ownerPluginId: 'hub',
    title: '安装 nvr',
    status: 'running',
    progressMode: 'determinate',
    percent: 142.38,
    actionKind: 'hub_cancel_download',
    actionTarget: 'dl-1',
  });
  assert.ok(active);
  assert.equal(active.ownerLabel, '插件中心');
  assert.equal(active.percent, 100);
  assert.equal(active.actionKind, 'hub_cancel_download');
  assert.equal(active.actionTarget, 'dl-1');

  const done = normalizeNotificationItem({
    id: 'hub:op:dl-1',
    ownerPluginId: 'hub',
    title: '安装 nvr',
    status: 'succeeded',
    actionKind: 'hub_cancel_download',
    actionTarget: 'dl-1',
  });
  assert.ok(done);
  assert.equal(done.actionKind, null);
  assert.equal(done.actionTarget, null);

  // Terminal recovery action hub_open_update_center is preserved on failed/interrupted only
  const failedBatch = normalizeNotificationItem({
    id: 'hub:batch-update:b1',
    ownerPluginId: 'hub',
    title: '批量更新完成（成功 1，失败 1）',
    status: 'failed',
    actionKind: 'hub_open_update_center',
    actionTarget: 'b1',
  });
  assert.ok(failedBatch);
  assert.equal(failedBatch.actionKind, 'hub_open_update_center');
  assert.equal(failedBatch.actionTarget, 'b1');

  const interruptedBatch = normalizeNotificationItem({
    id: 'hub:batch-update:b2',
    ownerPluginId: 'hub',
    title: '批量更新已中断',
    status: 'interrupted',
    actionKind: 'hub_open_update_center',
    actionTarget: 'b2',
  });
  assert.ok(interruptedBatch);
  assert.equal(interruptedBatch.actionKind, 'hub_open_update_center');
  assert.equal(interruptedBatch.actionTarget, 'b2');

  const succeededBatch = normalizeNotificationItem({
    id: 'hub:batch-update:b3',
    ownerPluginId: 'hub',
    title: '批量更新已完成',
    status: 'succeeded',
    actionKind: 'hub_open_update_center',
    actionTarget: 'b3',
  });
  assert.ok(succeededBatch);
  assert.equal(succeededBatch.actionKind, null);
  assert.equal(succeededBatch.actionTarget, null);

  const runningBatch = normalizeNotificationItem({
    id: 'hub:batch-update:b4',
    ownerPluginId: 'hub',
    title: '批量更新中',
    status: 'running',
    actionKind: 'hub_open_update_center',
    actionTarget: 'b4',
  });
  assert.ok(runningBatch);
  assert.equal(runningBatch.actionKind, null);
  assert.equal(runningBatch.actionTarget, null);
});

test('formatNotificationRelativeTime handles precedence, buckets, and missing timestamps', () => {
  const baseNow = Date.UTC(2026, 4, 10, 12, 0, 0);

  assert.equal(
    formatNotificationRelativeTime(
      { createdAtMs: 0, updatedAtMs: 0, finishedAtMs: null },
      baseNow,
    ),
    null,
  );

  // finishedAtMs takes precedence over updatedAtMs and createdAtMs
  const justNow = formatNotificationRelativeTime(
    {
      createdAtMs: baseNow - 3_600_000,
      updatedAtMs: baseNow - 600_000,
      finishedAtMs: baseNow - 20_000,
    },
    baseNow,
  );
  assert.ok(justNow);
  assert.equal(justNow.label, '刚刚');
  assert.equal(justNow.dateTime, new Date(baseNow - 20_000).toISOString());
  assert.match(justNow.title, /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/);

  const minsAgo = formatNotificationRelativeTime(
    { createdAtMs: baseNow - 3_600_000, updatedAtMs: baseNow - 5 * 60_000, finishedAtMs: null },
    baseNow,
  );
  assert.equal(minsAgo?.label, '5 分钟前');

  const hoursAgo = formatNotificationRelativeTime(
    { createdAtMs: baseNow - 3 * 3_600_000, updatedAtMs: 0, finishedAtMs: null },
    baseNow,
  );
  assert.equal(hoursAgo?.label, '3 小时前');

  const daysAgo = formatNotificationRelativeTime(
    { createdAtMs: baseNow - 2 * 86_400_000, updatedAtMs: 0, finishedAtMs: null },
    baseNow,
  );
  assert.equal(daysAgo?.label, '2 天前');

  const older = formatNotificationRelativeTime(
    { createdAtMs: baseNow - 10 * 86_400_000, updatedAtMs: 0, finishedAtMs: null },
    baseNow,
  );
  assert.ok(older);
  assert.match(older.label, /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/);
});

test('sortNotifications orders active first then newest updatedAtMs', () => {
  const items = [
    makeItem({ id: 'done-new', status: 'succeeded', updatedAtMs: 5000 }),
    makeItem({ id: 'active-old', status: 'queued', updatedAtMs: 2000 }),
    makeItem({ id: 'active-new', status: 'running', updatedAtMs: 4000 }),
    makeItem({ id: 'done-old', status: 'failed', updatedAtMs: 1000 }),
  ];
  assert.deepEqual(
    sortNotifications(items).map((i) => i.id),
    ['active-new', 'active-old', 'done-new', 'done-old'],
  );

  const merged = mergeNotificationItem(
    [makeItem({ id: 'active-old', status: 'running', updatedAtMs: 2000 })],
    makeItem({ id: 'active-old', status: 'succeeded', updatedAtMs: 6000 }),
  );
  assert.equal(merged.length, 1);
  assert.equal(merged[0].status, 'succeeded');
});

test('summarizeNotifications computes badgeText, danger override tone, 99+, and clearable flags', () => {
  const empty = summarizeNotifications([]);
  assert.equal(empty.totalCount, 0);
  assert.equal(empty.badgeText, '');
  assert.equal(empty.badgeTone, 'primary');
  assert.equal(empty.hasClearable, false);

  const okSummary = summarizeNotifications([
    makeItem({ id: '1', status: 'running' }),
    makeItem({ id: '2', status: 'succeeded' }),
  ]);
  assert.equal(okSummary.totalCount, 2);
  assert.equal(okSummary.badgeText, '2');
  assert.equal(okSummary.activeCount, 1);
  assert.equal(okSummary.badgeTone, 'primary');
  assert.equal(okSummary.hasClearable, true);

  const errorSummary = summarizeNotifications([
    makeItem({ id: '1', status: 'running' }),
    makeItem({ id: '2', status: 'interrupted' }),
  ]);
  assert.equal(errorSummary.badgeTone, 'danger');
  assert.equal(errorSummary.hasError, true);

  const failedOnly = summarizeNotifications([makeItem({ id: 'f', status: 'failed' })]);
  assert.equal(failedOnly.badgeTone, 'danger');

  const overflow = summarizeNotifications(
    Array.from({ length: 105 }, (_, idx) => makeItem({ id: `n-${idx}`, status: 'succeeded' })),
  );
  assert.equal(overflow.badgeText, '99+');
});

test('resolveHubNotificationsBase supports LAN, proxy, micro-app assetBase, and demo hash', () => {
  assert.deepEqual(resolveHubNotificationsBase('/'), {
    prefixKey: '/',
    notificationsBase: '/api/notifications',
    cancelDownloadUrl: '/api/install/cancel',
    cancelBatchUpdateUrl: '/api/updates/batch/cancel',
  });

  assert.deepEqual(resolveHubNotificationsBase('/plugin/u10001/pluginhub/'), {
    prefixKey: '/plugin/u10001/pluginhub',
    notificationsBase: '/plugin/u10001/pluginhub/api/notifications',
    cancelDownloadUrl: '/plugin/u10001/pluginhub/api/install/cancel',
    cancelBatchUpdateUrl: '/plugin/u10001/pluginhub/api/updates/batch/cancel',
  });

  assert.deepEqual(
    resolveHubNotificationsBase('', 'http://nas.local/plugin/u10001/pluginhub/index.html'),
    {
      prefixKey: '/',
      notificationsBase: 'http://nas.local/plugin/u10001/pluginhub/api/notifications',
      cancelDownloadUrl: 'http://nas.local/plugin/u10001/pluginhub/api/install/cancel',
      cancelBatchUpdateUrl: 'http://nas.local/plugin/u10001/pluginhub/api/updates/batch/cancel',
    },
  );

  assert.deepEqual(resolveHubNotificationsBase('#/'), {
    prefixKey: '/',
    notificationsBase: './api/notifications',
    cancelDownloadUrl: './api/install/cancel',
    cancelBatchUpdateUrl: './api/updates/batch/cancel',
  });

  // Malicious prefix falls back cleanly to relative path
  assert.equal(resolveHubNotificationsBase('https://evil.example/hub').notificationsBase, './api/notifications');
});

test('NotificationSyncController guards concurrent POST races, does incremental rollback, and prunes dead heartbeats', async () => {
  // 1. Out-of-order concurrent publish(X) returning stale list after dismiss(A)
  const itemA = makeItem({ id: 'nvr:a', ownerPluginId: 'nvr', status: 'succeeded', updatedAtMs: 100 });
  const itemB = makeItem({ id: 'nvr:b', ownerPluginId: 'nvr', status: 'succeeded', updatedAtMs: 200 });
  const itemX = makeItem({ id: 'nvr:x', ownerPluginId: 'nvr', status: 'running', updatedAtMs: 300 });

  let resolveUpsertX!: () => void;
  let listCalls = 0;
  let currentServerList: NotificationItem[] = [itemA, itemB];
  const toasts: string[] = [];

  const raceClient: NotificationSyncClient = {
    fetchList: async () => {
      listCalls += 1;
      return { ok: true, notifications: currentServerList };
    },
    upsert: async () => {
      await new Promise<void>((r) => {
        resolveUpsertX = r;
      });
      // Stale snapshot taken before dismiss(A)
      return { ok: true, notifications: [itemX, itemA, itemB] };
    },
    heartbeat: async () => ({ ok: true, alive: true }),
    remove: async () => ({ ok: true, notifications: currentServerList }),
    dismiss: async (opts) => {
      if (opts.id === 'nvr:a') {
        currentServerList = [itemX, itemB];
        return { ok: true, dismissedCount: 1, notifications: [itemX, itemB] };
      }
      return { ok: false, error: 'fail' };
    },
  };

  let latest: NotificationItem[] = [];
  const raceCtrl = new NotificationSyncController({
    ownerPluginId: 'nvr',
    ownerLabel: '摄像头录像',
    client: raceClient,
    onNotificationsChange: (items) => {
      latest = items;
    },
    onToast: (m) => toasts.push(m),
  });

  await raceCtrl.refresh();
  const listCallsBefore = listCalls;
  const pX = raceCtrl.publish({
    id: 'nvr:x',
    title: 'X',
    status: 'running',
  });
  const okA = await raceCtrl.dismiss('nvr:a');
  assert.equal(okA, true);
  assert.equal(latest.some((i) => i.id === 'nvr:a'), false);

  resolveUpsertX();
  await pX;
  await new Promise((r) => setTimeout(r, 10));
  // A must NOT be resurrected by stale upsert response, and follow-up refresh ran
  assert.equal(latest.some((i) => i.id === 'nvr:a'), false);
  assert.equal(listCalls, listCallsBefore + 1);

  // 2. Concurrent dismiss(A) failure & dismiss(B) success: incremental rollback preserves B dismissal
  let serverAfterBDismiss: NotificationItem[] = [itemA];
  const failDismissA = true;
  const rollbackClient: NotificationSyncClient = {
    fetchList: async () => ({ ok: true, notifications: serverAfterBDismiss }),
    upsert: async () => ({ ok: true, notifications: serverAfterBDismiss }),
    heartbeat: async () => ({ ok: true, alive: true }),
    remove: async () => ({ ok: true, notifications: serverAfterBDismiss }),
    dismiss: async (opts) => {
      if (opts.id === 'nvr:a' && failDismissA) {
        await new Promise((r) => setTimeout(r, 20));
        return { ok: false, error: '删除 A 失败' };
      }
      if (opts.id === 'nvr:b') {
        serverAfterBDismiss = [itemA];
        return { ok: true, dismissedCount: 1, notifications: [itemA] };
      }
      return { ok: true, dismissedCount: 0, notifications: serverAfterBDismiss };
    },
  };

  let rbItems: NotificationItem[] = [];
  const rbCtrl = new NotificationSyncController({
    ownerPluginId: 'nvr',
    ownerLabel: '摄像头录像',
    client: rollbackClient,
    onNotificationsChange: (items) => {
      rbItems = items;
    },
    onToast: (m) => toasts.push(m),
  });
  currentServerList = [itemA, itemB];
  serverAfterBDismiss = [itemA, itemB];
  await rbCtrl.refresh();

  const pDismissA = rbCtrl.dismiss('nvr:a');
  const pDismissB = rbCtrl.dismiss('nvr:b');
  const [resA, resB] = await Promise.all([pDismissA, pDismissB]);
  assert.equal(resA, false);
  assert.equal(resB, true);
  assert.equal(rbItems.some((i) => i.id === 'nvr:a'), true);
  assert.equal(rbItems.some((i) => i.id === 'nvr:b'), false);
  assert.ok(toasts.includes('删除 A 失败'));

  // 3. publish() failure restores publishedActiveOwners & heartbeat prunes only confirmed dead items
  let upsertShouldFail = false;
  const hbCalls: Array<{ id: string; owner: string }> = [];
  const hbResponses = new Map<string, { ok: boolean; alive: boolean }>();

  const hbClient: NotificationSyncClient = {
    fetchList: async () => ({ ok: true, notifications: [] }),
    upsert: async (input) => {
      if (upsertShouldFail) {
        return { ok: false, error: 'upsert fail' };
      }
      return {
        ok: true,
        notifications: [makeItem({ id: input.id, ownerPluginId: input.ownerPluginId || 'nvr', status: input.status })],
      };
    },
    heartbeat: async (id, owner) => {
      hbCalls.push({ id, owner });
      return hbResponses.get(id) ?? { ok: true, alive: true };
    },
    remove: async () => ({ ok: true, notifications: [] }),
    dismiss: async () => ({ ok: true, dismissedCount: 0, notifications: [] }),
  };

  const hbCtrl = new NotificationSyncController({
    ownerPluginId: 'nvr',
    ownerLabel: '摄像头录像',
    client: hbClient,
    onNotificationsChange: () => {},
  });

  // New active publish failure -> removed from publishedActiveOwners
  upsertShouldFail = true;
  assert.equal(
    await hbCtrl.publish({ id: 'nvr:new-fail', title: 'new', status: 'running', ownerPluginId: 'nvr' }),
    'failed',
  );
  assert.equal(hbCtrl.getPublishedActiveOwners().has('nvr:new-fail'), false);

  // Active success -> then active-to-terminal failure restores active owner
  upsertShouldFail = false;
  assert.equal(
    await hbCtrl.publish({ id: 'nvr:live', title: 'live', status: 'running', ownerPluginId: 'custom-owner' }),
    'ok',
  );
  assert.equal(hbCtrl.getPublishedActiveOwners().get('nvr:live'), 'custom-owner');

  upsertShouldFail = true;
  assert.equal(
    await hbCtrl.publish({ id: 'nvr:live', title: 'live', status: 'succeeded', ownerPluginId: 'custom-owner' }),
    'failed',
  );
  assert.equal(hbCtrl.getPublishedActiveOwners().get('nvr:live'), 'custom-owner');

  // Transient heartbeat failure (ok: false) retains entry; confirmed dead (ok: true, alive: false) prunes entry
  hbResponses.set('nvr:live', { ok: false, alive: false });
  await hbCtrl.runHeartbeats();
  assert.deepEqual(hbCalls, [{ id: 'nvr:live', owner: 'custom-owner' }]);
  assert.equal(hbCtrl.getPublishedActiveOwners().get('nvr:live'), 'custom-owner');

  hbResponses.set('nvr:live', { ok: true, alive: false });
  await hbCtrl.runHeartbeats();
  assert.equal(hbCtrl.getPublishedActiveOwners().has('nvr:live'), false);
});

test('bindGlobalToastHandler stacks live callbacks safely and NVR stages stay Chinese', () => {
  const host: GlobalToastHost = {};
  const callsA: string[] = [];
  const callsB: string[] = [];

  const unbindA = bindGlobalToastHandler(host, (msg) => callsA.push(msg));
  host.__hgShowToast?.('first');
  assert.deepEqual(callsA, ['first']);

  // Nested mount overrides active handler, then restores outer callback on unmount.
  const unbindB = bindGlobalToastHandler(host, (msg) => callsB.push(msg));
  host.__hgShowToast?.('second');
  assert.deepEqual(callsB, ['second']);

  unbindB();
  unbindB(); // idempotent repeat unbind must not remove outer handler
  host.__hgShowToast?.('restored');
  assert.deepEqual(callsA, ['first', 'restored']);

  // Out-of-order unmount must not clobber newer callback or resurrect unmounted callback.
  const callsC: string[] = [];
  const unbindC = bindGlobalToastHandler(host, (msg) => callsC.push(msg));
  unbindA();
  host.__hgShowToast?.('still-c');
  assert.deepEqual(callsC, ['still-c']);
  unbindC();
  assert.equal(host.__hgShowToast, undefined);

  const rawEnglish = new Set(['preparing', 'exporting', 'dispatched', 'scanning', 'completed', 'failed', 'running', 'queued']);
  const stageValues = Object.values(NVR_NOTIFICATION_STAGES);
  assert.ok(stageValues.length >= 6);
  for (const label of stageValues) {
    assert.ok(label.trim().length > 0);
    assert.equal(rawEnglish.has(label.toLowerCase()), false, `Unexpected raw English stage: ${label}`);
    assert.match(label, /[\u4e00-\u9fff]/, `Expected Chinese stage label, got: ${label}`);
  }
});

test('bindGlobalToastHandler forwards optional ToastOptions while preserving single-arg calls', () => {
  const host: GlobalToastHost = {};
  const received: Array<{ msg: string; options?: ToastOptions }> = [];
  const unbind = bindGlobalToastHandler(host, (msg, options) => {
    received.push({ msg, options });
  });

  host.__hgShowToast?.('neutral notice');
  host.__hgShowToast?.('unsigned warning', { tone: 'error' });
  host.__hgShowToast?.('third-party warning', { tone: 'warn' });
  unbind();

  assert.deepEqual(received, [
    { msg: 'neutral notice', options: undefined },
    { msg: 'unsigned warning', options: { tone: 'error' } },
    { msg: 'third-party warning', options: { tone: 'warn' } },
  ]);
});

test('ToastBanner maps tones to semantic classes and icons without duplicating live-region roles', () => {
  // Default tone (info) uses info-circle and omits live-region attributes (owned by NotificationCenterProvider)
  const defaultHtml = renderToStaticMarkup(
    React.createElement(ToastBanner, {
      message: '已发起更新检查',
      toastKey: 1,
      onDismiss: () => {},
    }),
  );
  assert.ok(defaultHtml.includes('hg-toast-tone-info'));
  assert.ok(defaultHtml.includes('data-tone="info"'));
  assert.ok(!defaultHtml.includes('role="status"'));
  assert.ok(!defaultHtml.includes('role="alert"'));
  assert.ok(!defaultHtml.includes('aria-live='));
  assert.ok(defaultHtml.includes('x1="12" y1="11" x2="12" y2="16"')); // info-circle
  assert.ok(!defaultHtml.includes('M12 3L4.5 6.2')); // must not render shield-check

  // Success uses check-circle and omits live-region attributes
  const successHtml = renderToStaticMarkup(
    React.createElement(ToastBanner, {
      message: '新密码已保存',
      toastKey: 2,
      tone: 'success',
      onDismiss: () => {},
    }),
  );
  assert.ok(successHtml.includes('hg-toast-tone-success'));
  assert.ok(successHtml.includes('data-tone="success"'));
  assert.ok(!successHtml.includes('role="status"'));
  assert.ok(!successHtml.includes('role="alert"'));
  assert.ok(!successHtml.includes('aria-live='));
  assert.ok(successHtml.includes('8.5 12.2 11 14.8 15.8 9.5')); // check-circle

  // Warn uses alert-triangle and omits live-region attributes
  const warnHtml = renderToStaticMarkup(
    React.createElement(ToastBanner, {
      message: '三方签名·来自其他作者',
      toastKey: 3,
      tone: 'warn',
      onDismiss: () => {},
    }),
  );
  assert.ok(warnHtml.includes('hg-toast-tone-warn'));
  assert.ok(warnHtml.includes('data-tone="warn"'));
  assert.ok(!warnHtml.includes('role="alert"'));
  assert.ok(!warnHtml.includes('role="status"'));
  assert.ok(!warnHtml.includes('aria-live='));
  assert.ok(warnHtml.includes('M10.3 4.2L2.8 17.2')); // alert-triangle

  // Error uses alert-triangle and omits live-region attributes
  const errorHtml = renderToStaticMarkup(
    React.createElement(ToastBanner, {
      message: '无签名·无法验证其来源与完整性',
      toastKey: 4,
      tone: 'error',
      onDismiss: () => {},
    }),
  );
  assert.ok(errorHtml.includes('hg-toast-tone-error'));
  assert.ok(errorHtml.includes('data-tone="error"'));
  assert.ok(!errorHtml.includes('role="alert"'));
  assert.ok(!errorHtml.includes('role="status"'));
  assert.ok(!errorHtml.includes('aria-live='));
  assert.ok(errorHtml.includes('M10.3 4.2L2.8 17.2')); // alert-triangle

  // Idle (message: null) also omits live-region attributes
  const idleHtml = renderToStaticMarkup(
    React.createElement(ToastBanner, {
      message: null,
      toastKey: 4,
      tone: 'warn',
      onDismiss: () => {},
    }),
  );
  assert.ok(!idleHtml.includes('role="alert"'));
  assert.ok(!idleHtml.includes('role="status"'));
  assert.ok(!idleHtml.includes('aria-live='));
});

test('NotificationCenterProvider mounts dual persistent polite and assertive hidden live regions', () => {
  const html = renderToStaticMarkup(
    React.createElement(NotificationCenterProvider, {
      ownerPluginId: 'hub',
      ownerLabel: '插件中心',
      pollSuspended: true,
      children: React.createElement('div', null, 'child'),
    }),
  );
  assert.match(
    html,
    /<div[^>]*class="hg-sr-only"[^>]*role="status"[^>]*aria-live="polite"[^>]*aria-atomic="true"[^>]*data-testid="hg-live-announcer"/,
  );
  assert.match(
    html,
    /<div[^>]*class="hg-sr-only"[^>]*role="alert"[^>]*aria-live="assertive"[^>]*aria-atomic="true"[^>]*data-testid="hg-live-announcer-assertive"/,
  );
  // Exactly one polite and one assertive live region exist
  assert.equal((html.match(/aria-live="polite"/g) ?? []).length, 1);
  assert.equal((html.match(/aria-live="assertive"/g) ?? []).length, 1);
});

test('all four toast tones route politeness properly and auto-dismiss by default', () => {
  const tones: ToastTone[] = ['info', 'success', 'warn', 'error'];
  assert.equal(getToastAnnouncementPoliteness('info'), 'polite');
  assert.equal(getToastAnnouncementPoliteness('success'), 'polite');
  assert.equal(getToastAnnouncementPoliteness('warn'), 'assertive');
  assert.equal(getToastAnnouncementPoliteness('error'), 'assertive');

  // Custom durationMs falls back to TOAST_AUTO_DISMISS_MS for invalid values
  assert.equal(resolveToastDurationMs(), TOAST_AUTO_DISMISS_MS);
  assert.equal(resolveToastDurationMs({ durationMs: 8000 }), 8000);
  assert.equal(resolveToastDurationMs({ durationMs: 0 }), TOAST_AUTO_DISMISS_MS);
  assert.equal(resolveToastDurationMs({ durationMs: -100 }), TOAST_AUTO_DISMISS_MS);
  assert.equal(resolveToastDurationMs({ durationMs: Number.NaN }), TOAST_AUTO_DISMISS_MS);

  // Every tone (info/success/warn/error) auto-dismisses cleanly when started with default duration
  for (const tone of tones) {
    let nowMs = 0;
    let nextTimerId = 1;
    let expired = 0;
    const timers = new Map<number, { fn: () => void; fireAt: number }>();
    const ctrl = new ToastAutoDismissController({
      now: () => nowMs,
      onExpire: () => {
        expired += 1;
      },
      scheduleTimer: (fn, delayMs) => {
        const id = nextTimerId++;
        timers.set(id, { fn, fireAt: nowMs + delayMs });
        return id;
      },
      clearTimer: (id) => {
        timers.delete(id);
      },
    });
    const duration = resolveToastDurationMs({ tone });
    ctrl.start(duration);
    assert.equal(timers.size, 1, `Expected auto-dismiss timer for tone=${tone}`);
    nowMs += duration;
    for (const [id, entry] of Array.from(timers.entries())) {
      if (entry.fireAt <= nowMs) {
        timers.delete(id);
        entry.fn();
      }
    }
    assert.equal(expired, 1, `Expected tone=${tone} to auto-dismiss after ${duration}ms`);
  }
});

test('ToastAutoDismissController pauses on hover, focus, and visibility change, resumes remaining time, and supports manual stop', () => {
  let nowMs = 1000;
  let nextTimerId = 1;
  const timers = new Map<number, { fn: () => void; fireAt: number }>();
  let expiredCount = 0;

  const ctrl = new ToastAutoDismissController({
    now: () => nowMs,
    onExpire: () => {
      expiredCount += 1;
    },
    scheduleTimer: (fn, delayMs) => {
      const id = nextTimerId++;
      timers.set(id, { fn, fireAt: nowMs + delayMs });
      return id;
    },
    clearTimer: (id) => {
      timers.delete(id);
    },
  });

  const advance = (ms: number) => {
    nowMs += ms;
    for (const [id, entry] of Array.from(timers.entries())) {
      if (entry.fireAt <= nowMs) {
        timers.delete(id);
        entry.fn();
      }
    }
  };

  // Start a 5000ms toast
  ctrl.start(5000);
  assert.equal(timers.size, 1);

  // Advance 2000ms, then hover -> pauses with 3000ms remaining
  advance(2000);
  ctrl.setPausedReason('hover', true);
  assert.equal(timers.size, 0);
  assert.equal(ctrl.getRemainingMs(), 3000);

  // Wait 10 seconds while hovered -> does not expire
  advance(10_000);
  assert.equal(expiredCount, 0);

  // Focus inside toast while still hovered, then mouse leaves -> still paused by focus
  ctrl.setPausedReason('focus', true);
  ctrl.setPausedReason('hover', false);
  assert.equal(timers.size, 0);
  advance(5000);
  assert.equal(expiredCount, 0);

  // Blur -> resumes with 3000ms remaining
  ctrl.setPausedReason('focus', false);
  assert.equal(timers.size, 1);
  advance(2999);
  assert.equal(expiredCount, 0);
  advance(1);
  assert.equal(expiredCount, 1);

  // Page visibility hidden pauses countdown and resumes when visible
  ctrl.start(4000);
  advance(1500);
  ctrl.setPausedReason('hidden', true);
  assert.equal(timers.size, 0);
  assert.equal(ctrl.getRemainingMs(), 2500);
  advance(8000);
  assert.equal(expiredCount, 1);
  ctrl.setPausedReason('hidden', false);
  advance(2500);
  assert.equal(expiredCount, 2);

  // Manual stop (dismiss button / Escape / click) cancels pending timer immediately
  ctrl.start(5000);
  assert.equal(timers.size, 1);
  ctrl.stop();
  assert.equal(timers.size, 0);
  assert.equal(ctrl.getRemainingMs(), 0);
  advance(10_000);
  assert.equal(expiredCount, 2);
});

test('stateless plain-text notice notifications retain independently without fabricated task status and can be dismissed', async () => {
  const notice = normalizeNotificationItem({
    id: 'hub:notice:disk-warn',
    ownerPluginId: 'hub',
    title: '存储空间提醒',
    status: 'notice',
    detail: '数据池剩余空间低于 10%，建议及时清理。',
    percent: 42,
    progressMode: 'determinate',
    actionKind: 'hub_open_update_center',
    actionTarget: 'b-1',
    leaseMs: 30_000,
    finishedAtMs: 9999,
    createdAtMs: 2000,
    updatedAtMs: 2000,
  });
  assert.ok(notice);
  assert.equal(notice.status, 'notice');
  assert.equal(isPlainTextNotification(notice), true);
  assert.equal(isNotificationActive(notice), false);
  assert.equal(notice.percent, null);
  assert.equal(notice.progressMode, 'indeterminate');
  assert.equal(notice.actionKind, null);
  assert.equal(notice.actionTarget, null);
  assert.equal(notice.leaseMs, null);
  assert.equal(notice.finishedAtMs, null);

  // Summary counts notice as clearable without marking it active or error
  const summary = summarizeNotifications([notice]);
  assert.equal(summary.totalCount, 1);
  assert.equal(summary.badgeText, '1');
  assert.equal(summary.activeCount, 0);
  assert.equal(summary.hasError, false);
  assert.equal(summary.badgeTone, 'primary');
  assert.equal(summary.hasClearable, true);
  assert.equal(summary.clearableNoticeCount, 1);
  assert.equal(summary.clearableTerminalCount, 0);

  // Dynamic clear action copy avoids misleading "清空已结束" when plain-text notices exist
  const noticeOnlyCopy = getNotificationClearActionCopy(summary);
  assert.equal(noticeOnlyCopy.label, '清空通知');
  assert.equal(noticeOnlyCopy.title, '清空所有普通通知');
  assert.equal(noticeOnlyCopy.ariaLabel, '清空所有普通通知');

  const noticeWithActiveCopy = getNotificationClearActionCopy(
    summarizeNotifications([makeItem({ id: 'run-1', status: 'running' }), notice]),
  );
  assert.equal(noticeWithActiveCopy.label, '清空通知');
  assert.ok(noticeWithActiveCopy.title.includes('进行中任务保留'));

  const mixedWithActiveCopy = getNotificationClearActionCopy(
    summarizeNotifications([
      makeItem({ id: 'run-1', status: 'running' }),
      makeItem({ id: 'done-1', status: 'succeeded' }),
      notice,
    ]),
  );
  assert.equal(mixedWithActiveCopy.label, '清空通知');
  assert.ok(mixedWithActiveCopy.title.includes('已结束任务和普通通知'));
  assert.ok(mixedWithActiveCopy.title.includes('进行中任务保留'));

  const terminalOnlyCopy = getNotificationClearActionCopy(
    summarizeNotifications([makeItem({ id: 'done-1', status: 'succeeded' })]),
  );
  assert.equal(terminalOnlyCopy.label, '清空已结束');
  assert.equal(terminalOnlyCopy.title, '清空所有已结束任务通知');

  const terminalWithActiveCopy = getNotificationClearActionCopy(
    summarizeNotifications([
      makeItem({ id: 'run-1', status: 'running' }),
      makeItem({ id: 'done-1', status: 'succeeded' }),
    ]),
  );
  assert.equal(terminalWithActiveCopy.label, '清空已结束');
  assert.ok(terminalWithActiveCopy.title.includes('进行中任务保留'));

  // Retention hint honestly explains no time limit, bounded 64-item cap, and active preservation
  assert.equal(MAX_RETAINED_NOTIFICATIONS, 64);
  assert.ok(NOTIFICATION_RETENTION_HINT.includes('无时间期限'));
  assert.ok(NOTIFICATION_RETENTION_HINT.includes('64'));
  assert.ok(NOTIFICATION_RETENTION_HINT.includes('最旧记录'));
  assert.ok(NOTIFICATION_RETENTION_HINT.includes('进行中任务'));

  // Transition announcement announces new notice once without fake task status label
  assert.equal(
    formatNotificationTransitionAnnouncement([], [notice]),
    '存储空间提醒：数据池剩余空间低于 10%，建议及时清理。',
  );
  assert.equal(formatNotificationTransitionAnnouncement([notice], [notice]), null);

  // SyncController retains notice alongside active task and supports individual dismissal
  const activeTask = makeItem({ id: 'nvr:op:run', status: 'running', updatedAtMs: 3000 });
  let serverItems: NotificationItem[] = [activeTask];
  const dismissedIds: string[] = [];
  const client: NotificationSyncClient = {
    fetchList: async () => ({ ok: true, notifications: serverItems }),
    upsert: async (input) => {
      const normalized = normalizeNotificationItem({
        ...input,
        createdAtMs: 4000,
        updatedAtMs: 4000,
      });
      if (normalized) {
        serverItems = mergeNotificationItem(serverItems, normalized);
      }
      return { ok: true, notifications: serverItems };
    },
    heartbeat: async () => ({ ok: true, alive: true }),
    remove: async () => ({ ok: true, notifications: serverItems }),
    dismiss: async (opts) => {
      if (opts.id) {
        dismissedIds.push(opts.id);
        serverItems = serverItems.filter((item) => item.id !== opts.id);
        return { ok: true, dismissedCount: 1, notifications: serverItems };
      }
      return { ok: true, dismissedCount: 0, notifications: serverItems };
    },
  };

  let observed: NotificationItem[] = [];
  const announcements: string[] = [];
  const ctrl = new NotificationSyncController({
    ownerPluginId: 'hub',
    ownerLabel: '插件中心',
    client,
    onNotificationsChange: (items) => {
      observed = items;
    },
    onAnnounce: (msg) => announcements.push(msg),
  });

  await ctrl.refresh();
  assert.equal(observed.length, 1);

  const pubRes = await ctrl.publish({
    id: 'hub:notice:disk-warn',
    title: '存储空间提醒',
    status: 'notice',
    detail: '数据池剩余空间低于 10%，建议及时清理。',
  });
  assert.equal(pubRes, 'ok');
  assert.deepEqual(
    observed.map((i) => i.id),
    ['nvr:op:run', 'hub:notice:disk-warn'],
  );
  assert.deepEqual(announcements, ['存储空间提醒：数据池剩余空间低于 10%，建议及时清理。']);

  // Active task cannot be dismissed; stateless notice can be dismissed independently
  assert.equal(await ctrl.dismiss('nvr:op:run'), false);
  assert.equal(await ctrl.dismiss('hub:notice:disk-warn'), true);
  assert.deepEqual(dismissedIds, ['hub:notice:disk-warn']);
  assert.deepEqual(
    observed.map((i) => i.id),
    ['nvr:op:run'],
  );

  // NotificationBell no longer renders the removed global keep-toasts-open switch
  const bellHtml = renderToStaticMarkup(
    React.createElement(NotificationCenterProvider, {
      ownerPluginId: 'hub',
      ownerLabel: '插件中心',
      pollSuspended: true,
      children: React.createElement(NotificationBell),
    }),
  );
  assert.ok(!bellHtml.includes('hg-keep-toasts-open-toggle'));
  assert.ok(!bellHtml.includes('保持提示常驻'));
});

test('formatNotificationTransitionAnnouncement announces terminal transitions without progress chatter', () => {
  const running = makeItem({ id: 'job-1', title: '安装插件 A', status: 'running', percent: 25 });
  const runningLater = makeItem({ id: 'job-1', title: '安装插件 A', status: 'running', percent: 80 });
  const succeeded = makeItem({ id: 'job-1', title: '安装插件 A', status: 'succeeded', percent: 100 });
  const failed = makeItem({ id: 'job-2', title: '备份任务', status: 'failed', error: '网络超时' });
  const interrupted = makeItem({ id: 'job-3', title: '批量更新', status: 'interrupted', detail: 'Hub 重启' });

  // Routine progress updates do not trigger announcements
  assert.equal(formatNotificationTransitionAnnouncement([running], [runningLater]), null);

  // Transition to succeeded announces once
  assert.equal(
    formatNotificationTransitionAnnouncement([runningLater], [succeeded]),
    '安装插件 A：已完成',
  );
  // Already succeeded on next poll does not repeat
  assert.equal(formatNotificationTransitionAnnouncement([succeeded], [succeeded]), null);

  // Failure and interruption transitions include detail/error
  assert.equal(
    formatNotificationTransitionAnnouncement([succeeded], [succeeded, failed, interrupted]),
    '备份任务：已失败，网络超时；批量更新：重启中断，Hub 重启',
  );
});

test('NotificationSyncController establishes baseline on first successful sync before announcing transitions', async () => {
  const histOk = makeItem({ id: 'hist-1', title: '历史任务 1', status: 'succeeded', updatedAtMs: 100 });
  const histFail = makeItem({
    id: 'hist-2',
    title: '历史任务 2',
    status: 'failed',
    error: '历史失败原因',
    updatedAtMs: 200,
  });
  const newTerminal = makeItem({ id: 'new-1', title: '新即时完成', status: 'succeeded', updatedAtMs: 300 });
  const activeTask = makeItem({ id: 'live-1', title: '安装插件 B', status: 'running', updatedAtMs: 400 });
  const activeDone = makeItem({ id: 'live-1', title: '安装插件 B', status: 'succeeded', updatedAtMs: 500 });

  let fetchOk = false;
  let serverList: NotificationItem[] = [histOk, histFail];
  const dismissOk = false;
  const announcements: string[] = [];

  const client: NotificationSyncClient = {
    fetchList: async () => (fetchOk ? { ok: true, notifications: serverList } : { ok: false, notifications: null }),
    upsert: async () => ({ ok: true, notifications: serverList }),
    heartbeat: async () => ({ ok: true, alive: true }),
    remove: async () => ({ ok: true, notifications: serverList }),
    dismiss: async () => (dismissOk ? { ok: true, notifications: serverList } : { ok: false, error: '失败' }),
  };

  const ctrl = new NotificationSyncController({
    ownerPluginId: 'hub',
    ownerLabel: '插件中心',
    client,
    onNotificationsChange: () => {},
    onAnnounce: (msg) => announcements.push(msg),
  });

  // 1. Failed initial sync does not establish baseline; first successful sync with historical items stays silent
  await ctrl.refresh();
  assert.deepEqual(announcements, []);
  fetchOk = true;
  await ctrl.refresh();
  assert.deepEqual(announcements, []);

  // 2. Subsequent newly-arriving terminal event and active->terminal transition are announced
  serverList = [histOk, histFail, newTerminal, activeTask];
  await ctrl.refresh();
  assert.deepEqual(announcements, ['新即时完成：已完成']);

  serverList = [histOk, histFail, newTerminal, activeDone];
  await ctrl.refresh();
  assert.deepEqual(announcements, ['新即时完成：已完成', '安装插件 B：已完成']);

  // 3. Failed dismiss rollback must not re-announce rolled-back historical failed item
  const ok = await ctrl.dismiss('hist-2');
  assert.equal(ok, false);
  assert.deepEqual(announcements, ['新即时完成：已完成', '安装插件 B：已完成']);

  // 4. Suspend/clear and resume only re-establishes baseline without repeating historical items
  ctrl.clearNotifications();
  await ctrl.refresh();
  assert.deepEqual(announcements, ['新即时完成：已完成', '安装插件 B：已完成']);

  // 5. Endpoint switch baseline reset with successful empty list establishes empty baseline,
  //    then a newly-arriving terminal event is announced
  ctrl.resetAnnouncementBaseline();
  serverList = [];
  await ctrl.refresh();
  assert.deepEqual(announcements, ['新即时完成：已完成', '安装插件 B：已完成']);

  const afterEmpty = makeItem({ id: 'after-empty', title: '空列表后新任务', status: 'failed', error: '超时' });
  serverList = [afterEmpty];
  await ctrl.refresh();
  assert.deepEqual(announcements, [
    '新即时完成：已完成',
    '安装插件 B：已完成',
    '空列表后新任务：已失败，超时',
  ]);
});
