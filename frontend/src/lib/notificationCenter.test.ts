import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { NotificationBell } from '../components/NotificationBell.tsx';
import { NotificationCenterProvider } from '../components/NotificationCenterProvider.tsx';
import {
  MAX_RETAINED_NOTIFICATIONS,
  NOTIFICATION_RETENTION_HINT,
  formatNotificationRelativeTime,
  formatNotificationTransitionAnnouncement,
  getNotificationClearActionCopy,
  isNotificationActive,
  isPlainTextNotification,
  mergeNotificationItem,
  normalizeNotificationItem,
  resolveHubNotificationsBase,
  sanitizeNotificationLinkAction,
  sortNotifications,
  summarizeNotifications,
  type NotificationItem,
} from './notificationCenter.ts';
import {
  NotificationSyncController,
  type NotificationSyncClient,
} from './notificationSyncController.ts';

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
