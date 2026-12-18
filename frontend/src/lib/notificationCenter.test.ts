import assert from 'node:assert/strict';
import test from 'node:test';
import {
  createSerialDismissQueue,
  mergeNotificationItem,
  normalizeNotificationItem,
  operationToNotificationInput,
  resolveHubNotificationsBase,
  sanitizeNotificationLinkAction,
  sortNotifications,
  summarizeNotifications,
  type NotificationItem,
} from './notificationCenter.ts';
import type { OperationSnapshot } from './operationState.ts';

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
  });

  assert.deepEqual(resolveHubNotificationsBase('/plugin/u10001/pluginhub/'), {
    prefixKey: '/plugin/u10001/pluginhub',
    notificationsBase: '/plugin/u10001/pluginhub/api/notifications',
    cancelDownloadUrl: '/plugin/u10001/pluginhub/api/install/cancel',
  });

  assert.deepEqual(
    resolveHubNotificationsBase('', 'http://nas.local/plugin/u10001/pluginhub/index.html'),
    {
      prefixKey: '/',
      notificationsBase: 'http://nas.local/plugin/u10001/pluginhub/api/notifications',
      cancelDownloadUrl: 'http://nas.local/plugin/u10001/pluginhub/api/install/cancel',
    },
  );

  assert.deepEqual(resolveHubNotificationsBase('#/'), {
    prefixKey: '/',
    notificationsBase: './api/notifications',
    cancelDownloadUrl: './api/install/cancel',
  });

  // Malicious prefix falls back cleanly to relative path
  assert.equal(resolveHubNotificationsBase('https://evil.example/hub').notificationsBase, './api/notifications');
});

test('operationToNotificationInput sanitizes ID and clamps total ID length to 96 characters', () => {
  const longBadOpId = `op/${'x'.repeat(120)}?bad=1`;
  const op: OperationSnapshot = {
    operationId: longBadOpId,
    kind: 'pull_image',
    target: 'alpine:latest',
    resourceKey: 'image:alpine:latest',
    title: '拉取镜像 alpine:latest',
    operationStatus: 'running',
    stage: '拉取中',
    progressMode: 'determinate',
    percent: 42,
    detail: '1/2 层已完成',
    startedAtMs: 1000,
    updatedAtMs: 2000,
    finishedAtMs: null,
    errorCode: null,
    error: null,
  };
  const payload = operationToNotificationInput(op, {
    idPrefix: 'dockerctl:op',
    ownerPluginId: 'dockerctl',
    ownerLabel: 'Docker 控制台',
    testIdMap: { pull_image: 'docker-pull-operation-card' },
  });
  assert.ok(payload.id.length <= 96);
  assert.match(payload.id, /^[A-Za-z0-9:._-]+$/);
  assert.equal(payload.testId, 'docker-pull-operation-card');
  assert.equal(payload.leaseMs, 180_000);
});

test('createSerialDismissQueue drains sequentially and halts cleanly without tight retry on first-item failure', async () => {
  const executed: string[] = [];
  const failed: string[] = [];
  let failFirst = true;

  const queue = createSerialDismissQueue({
    canRun: () => true,
    runItem: async (id) => {
      executed.push(id);
      if (id === 'job-a' && failFirst) {
        failFirst = false;
        return false;
      }
      return true;
    },
    onItemFailed: (id) => failed.push(id),
  });

  queue.enqueue('job-a');
  queue.enqueue('job-a'); // duplicate ignored while queued
  queue.enqueue('job-b');
  await queue.drain();
  // Let any microtask in finally settle to ensure job-b did NOT run right after failure
  await new Promise((r) => setTimeout(r, 15));

  assert.deepEqual(executed, ['job-a']);
  assert.deepEqual(failed, ['job-a']);
  assert.equal(queue.size(), 1);
  assert.equal(queue.isDraining(), false);

  // Subsequent drain resumes cleanly with remaining job-b
  await queue.drain();
  assert.deepEqual(executed, ['job-a', 'job-b']);
  assert.equal(queue.size(), 0);
});
