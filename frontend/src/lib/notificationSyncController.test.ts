import assert from 'node:assert/strict';
import test from 'node:test';
import type { NotificationItem } from './notificationCenter.ts';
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
