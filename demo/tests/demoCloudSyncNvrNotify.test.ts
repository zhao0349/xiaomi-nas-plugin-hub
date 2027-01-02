import assert from 'node:assert/strict';
import test from 'node:test';
import { DemoBackendRouter } from '../src/mocks/router.ts';

test('NVR demo mock answers state, media sessions, bounds, days, list, and prepare-playback', async () => {
  const router = new DemoBackendRouter();
  // 4. NVR: ok:true envelope, Unix-seconds media session, bounds, days, list, prepare-playback
  const nvrState = (await (await router.handleFetch('/demo/nvr/api/state')).json()) as {
    ok: boolean;
    cameras: Array<{ id: string }>;
    deviceTimeZone: string;
    legacyShm?: { count: number; files?: unknown[] };
  };
  assert.equal(nvrState.ok, true);
  assert.equal(nvrState.legacyShm?.count, 0);
  const clearShm = (await (
    await router.handleFetch('/demo/nvr/api/storage/legacy-shm/clear', { method: 'POST', bodyText: '{}' })
  ).json()) as { ok: boolean; cleared: number; legacyShm: { count: number } };
  assert.equal(clearShm.ok, true);
  assert.equal(clearShm.cleared, 0);
  assert.equal(clearShm.legacyShm.count, 0);
  const nvrCat = (await (await router.handleFetch('./api/catalog')).json()) as {
    catalog: { packages: Array<{ id: string; version: string }> };
  };
  const nvrPkg = nvrCat.catalog.packages.find((pkg) => pkg.id === 'nvr');
  assert.equal(nvrPkg?.version, '0.1.6');
  assert.ok(nvrState.cameras.length >= 2);
  const nowSec = Math.floor(Date.now() / 1000);
  const mediaSess = (await (
    await router.handleFetch('/demo/nvr/api/media/session', { method: 'POST', bodyText: '{}' })
  ).json()) as { ok: boolean; expiresAt: number };
  assert.equal(mediaSess.ok, true);
  assert.ok(mediaSess.expiresAt > nowSec && mediaSess.expiresAt < nowSec + 7200, 'media session expiresAt must be unix seconds');
  const bounds = (await (
    await router.handleFetch(`/demo/nvr/api/recordings/bounds?cameraId=${nvrState.cameras[0].id}`)
  ).json()) as { ok: boolean; firstStart: string | null };
  assert.equal(bounds.ok, true);
  assert.ok(bounds.firstStart);
  const days = (await (
    await router.handleFetch(`/demo/nvr/api/recordings/days?cameraId=${nvrState.cameras[0].id}`)
  ).json()) as { ok: boolean; days: string[] };
  assert.equal(days.ok, true);
  assert.ok(days.days.length >= 1);
  const recList = (await (
    await router.handleFetch(`/demo/nvr/api/recordings/list?cameraId=${nvrState.cameras[0].id}`)
  ).json()) as { ok: boolean; segments: unknown[] };
  assert.equal(recList.ok, true);
  assert.ok(recList.segments.length >= 1);
  const prep = (await (
    await router.handleFetch('/demo/nvr/api/recordings/prepare-playback', {
      method: 'POST',
      bodyText: JSON.stringify({ cameraId: nvrState.cameras[0].id, from: bounds.firstStart }),
    })
  ).json()) as { ok: boolean; state: string; mediaUrl: string };
  assert.equal(prep.ok, true);
  assert.equal(prep.state, 'ready');
  assert.ok(prep.mediaUrl.length > 0);

});

test('Demo notification center enforces active 409, anti-resurrection, clearFinished, and Hub owner eviction', async () => {
  const router = new DemoBackendRouter();

  // Upsert an active NVR notification
  const activeUpsert = await router.handleFetch('./api/notifications/upsert', {
    method: 'POST',
    bodyText: JSON.stringify({
      id: 'nvr:download:seg-1',
      ownerPluginId: 'nvr',
      ownerLabel: '摄像头录像',
      title: '下载录像 (10:00 – 10:05)',
      status: 'running',
      stage: 'preparing',
      progressMode: 'indeterminate',
      detail: '正在准备下载文件',
    }),
  });
  assert.equal(activeUpsert.status, 200);

  // Active notification cannot be dismissed (HTTP 409)
  const activeDismiss = await router.handleFetch('./api/notifications/dismiss', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'nvr:download:seg-1' }),
  });
  assert.equal(activeDismiss.status, 409);
  const activeDismissBody = (await activeDismiss.json()) as { errorCode?: string };
  assert.equal(activeDismissBody.errorCode, 'NOTIFICATION_ACTIVE');

  // Cross-owner overwrite is rejected
  const crossOwner = await router.handleFetch('./api/notifications/upsert', {
    method: 'POST',
    bodyText: JSON.stringify({
      id: 'nvr:download:seg-1',
      ownerPluginId: 'dockerctl',
      ownerLabel: 'Docker 控制台',
      title: 'hijack',
      status: 'failed',
    }),
  });
  assert.equal(crossOwner.status, 400);

  // Heartbeat is alive only for active notifications
  const activeHb = (await (
    await router.handleFetch('./api/notifications/heartbeat', {
      method: 'POST',
      bodyText: JSON.stringify({ id: 'nvr:download:seg-1', ownerPluginId: 'nvr' }),
    })
  ).json()) as { ok: boolean; alive: boolean };
  assert.equal(activeHb.alive, true);

  // Transition to terminal and dismiss
  const finishUpsert = await router.handleFetch('./api/notifications/upsert', {
    method: 'POST',
    bodyText: JSON.stringify({
      id: 'nvr:download:seg-1',
      ownerPluginId: 'nvr',
      ownerLabel: '摄像头录像',
      title: '下载录像 (10:00 – 10:05)',
      status: 'succeeded',
      progressMode: 'determinate',
      percent: 100,
    }),
  });
  assert.equal(finishUpsert.status, 200);

  const terminalHb = (await (
    await router.handleFetch('./api/notifications/heartbeat', {
      method: 'POST',
      bodyText: JSON.stringify({ id: 'nvr:download:seg-1', ownerPluginId: 'nvr' }),
    })
  ).json()) as { ok: boolean; alive: boolean };
  assert.equal(terminalHb.alive, false);

  // remove requires valid ownerPluginId and returns 200 removed=false on mismatch
  assert.equal(
    (
      await router.handleFetch('./api/notifications/remove', {
        method: 'POST',
        bodyText: JSON.stringify({ id: 'nvr:download:seg-1' }),
      })
    ).status,
    400,
  );
  const mismatchRmRes = await router.handleFetch('./api/notifications/remove', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'nvr:download:seg-1', ownerPluginId: 'dockerctl' }),
  });
  assert.equal(mismatchRmRes.status, 200);
  const mismatchRmBody = (await mismatchRmRes.json()) as { removed: boolean };
  assert.equal(mismatchRmBody.removed, false);

  // Empty dismiss body returns 400
  assert.equal(
    (
      await router.handleFetch('./api/notifications/dismiss', {
        method: 'POST',
        bodyText: JSON.stringify({}),
      })
    ).status,
    400,
  );

  const dismissDone = await router.handleFetch('./api/notifications/dismiss', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'nvr:download:seg-1' }),
  });
  assert.equal(dismissDone.status, 200);
  const dismissDoneBody = (await dismissDone.json()) as {
    dismissedCount: number;
    notifications: unknown[];
  };
  assert.equal(dismissDoneBody.dismissedCount, 1);
  assert.equal(dismissDoneBody.notifications.length, 0);

  // Anti-resurrection: stale terminal upsert keeps it dismissed
  const staleResend = await router.handleFetch('./api/notifications/upsert', {
    method: 'POST',
    bodyText: JSON.stringify({
      id: 'nvr:download:seg-1',
      ownerPluginId: 'nvr',
      ownerLabel: '摄像头录像',
      title: '下载录像 (10:00 – 10:05)',
      status: 'succeeded',
      progressMode: 'determinate',
      percent: 100,
    }),
  });
  assert.equal(staleResend.status, 200);
  const staleResendBody = (await staleResend.json()) as { notifications: unknown[] };
  assert.equal(staleResendBody.notifications.length, 0);

  // Stateless plain-text notice: no task status/progress/finishedAtMs, heartbeat false, independently dismissible
  const noticeUpsert = await router.handleFetch('./api/notifications/upsert', {
    method: 'POST',
    bodyText: JSON.stringify({
      id: 'hub:notice:plain-1',
      ownerPluginId: 'hub',
      ownerLabel: '插件中心',
      title: '系统提醒',
      status: 'notice',
      detail: '这是一条不依赖任务状态的普通文本通知',
      percent: 80,
      progressMode: 'determinate',
    }),
  });
  assert.equal(noticeUpsert.status, 200);
  const noticeBody = (await noticeUpsert.json()) as {
    notification: { status: string; percent: number | null; finishedAtMs: number | null };
    notifications: Array<{ id: string }>;
  };
  assert.equal(noticeBody.notification.status, 'notice');
  assert.equal(noticeBody.notification.percent, null);
  assert.equal(noticeBody.notification.finishedAtMs, null);
  assert.ok(noticeBody.notifications.some((n) => n.id === 'hub:notice:plain-1'));

  const noticeHb = (await (
    await router.handleFetch('./api/notifications/heartbeat', {
      method: 'POST',
      bodyText: JSON.stringify({ id: 'hub:notice:plain-1', ownerPluginId: 'hub' }),
    })
  ).json()) as { ok: boolean; alive: boolean };
  assert.equal(noticeHb.alive, false);

  const dismissNotice = await router.handleFetch('./api/notifications/dismiss', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'hub:notice:plain-1' }),
  });
  assert.equal(dismissNotice.status, 200);
  const dismissNoticeBody = (await dismissNotice.json()) as {
    dismissedCount: number;
    notifications: Array<{ id: string }>;
  };
  assert.equal(dismissNoticeBody.dismissedCount, 1);
  assert.equal(dismissNoticeBody.notifications.length, 0);

  // Hub install & uninstall: uninstalling nvr evicts nvr-owned notifications & emits hub notification
  await router.handleFetch('./api/notifications/upsert', {
    method: 'POST',
    bodyText: JSON.stringify({
      id: 'nvr:download:seg-2',
      ownerPluginId: 'nvr',
      ownerLabel: '摄像头录像',
      title: '下载录像 (11:00 – 11:05)',
      status: 'running',
      progressMode: 'indeterminate',
    }),
  });
  const uninstallRes = await router.handleFetch('./api/uninstall', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'nvr', cleanMode: 'none' }),
  });
  assert.equal(uninstallRes.status, 200);

  const afterUninstall = (await (
    await router.handleFetch('./api/notifications')
  ).json()) as {
    ok: boolean;
    notifications: Array<{ id: string; ownerPluginId: string; stage?: string }>;
  };
  assert.equal(afterUninstall.ok, true);
  assert.equal(
    afterUninstall.notifications.some((n) => n.ownerPluginId === 'nvr'),
    false,
  );
  const hubUninstallNotif = afterUninstall.notifications.find((n) => n.ownerPluginId === 'hub');
  assert.ok(hubUninstallNotif);
  assert.equal(hubUninstallNotif.stage, '已完成');

  // Demo NVR missing-cleanup follows real cumulative + jobId dismiss contract
  // and pushes single-run notifications directly to HubStoreMock
  const cleanupUnconfirmed = await router.handleFetch('/demo/nvr/api/recordings/missing-cleanup/start', {
    method: 'POST',
    bodyText: JSON.stringify({ confirmed: false }),
  });
  assert.equal(cleanupUnconfirmed.status, 400);

  const cleanupStart1 = await router.handleFetch('/demo/nvr/api/recordings/missing-cleanup/start', {
    method: 'POST',
    bodyText: JSON.stringify({ confirmed: true }),
  });
  assert.equal(cleanupStart1.status, 200);
  const body1 = (await cleanupStart1.json()) as {
    job: { id: string; status: string; removed: number } | null;
    notice: { id: string; removed: number; runs: number } | null;
  };
  assert.equal(body1.job?.status, 'completed');
  assert.equal(body1.job?.removed, 2);
  assert.equal(body1.notice?.id, body1.job?.id);
  assert.equal(body1.notice?.runs, 1);
  assert.equal(body1.notice?.removed, 2);

  const afterCleanup1 = (await (
    await router.handleFetch('./api/notifications')
  ).json()) as {
    notifications: Array<{ id: string; ownerPluginId: string; status: string; detail: string }>;
  };
  const cleanupNotif1 = afterCleanup1.notifications.find(
    (n) => n.id === `nvr:missing-cleanup:${body1.job?.id}`,
  );
  assert.ok(cleanupNotif1);
  assert.equal(cleanupNotif1.ownerPluginId, 'nvr');
  assert.equal(cleanupNotif1.status, 'succeeded');
  assert.equal(cleanupNotif1.detail, '已清除 2 条失效录像记录');

  const cleanupStatus1 = (await (
    await router.handleFetch('/demo/nvr/api/recordings/missing-cleanup/status')
  ).json()) as typeof body1;
  assert.deepEqual(cleanupStatus1.job, body1.job);
  assert.deepEqual(cleanupStatus1.notice, body1.notice);

  const cleanupStart2 = await router.handleFetch('/demo/nvr/api/recordings/missing-cleanup/start', {
    method: 'POST',
    bodyText: JSON.stringify({ confirmed: true }),
  });
  assert.equal(cleanupStart2.status, 200);
  const body2 = (await cleanupStart2.json()) as typeof body1;
  assert.ok(body2.job && body1.job && body2.job.id !== body1.job.id);
  assert.equal(body2.notice?.id, body2.job?.id);
  assert.equal(body2.notice?.runs, 2);
  assert.equal(body2.notice?.removed, 4);

  const dismissMissingId = await router.handleFetch('/demo/nvr/api/recordings/missing-cleanup/dismiss', {
    method: 'POST',
    bodyText: JSON.stringify({}),
  });
  assert.equal(dismissMissingId.status, 400);

  const dismissWrongId = await router.handleFetch('/demo/nvr/api/recordings/missing-cleanup/dismiss', {
    method: 'POST',
    bodyText: JSON.stringify({ jobId: 'cl-other-nonexistent' }),
  });
  assert.equal(dismissWrongId.status, 200);
  const wrongBody = (await dismissWrongId.json()) as typeof body1;
  assert.equal(wrongBody.job?.id, body2.job?.id);
  assert.equal(wrongBody.notice?.id, body2.notice?.id);

  const dismissMatched = await router.handleFetch('/demo/nvr/api/recordings/missing-cleanup/dismiss', {
    method: 'POST',
    bodyText: JSON.stringify({ jobId: body2.job?.id }),
  });
  assert.equal(dismissMatched.status, 200);
  const clearedBody = (await dismissMatched.json()) as typeof body1;
  assert.equal(clearedBody.job, null);
  assert.equal(clearedBody.notice, null);

  const cleanupStatusAfter = (await (
    await router.handleFetch('/demo/nvr/api/recordings/missing-cleanup/status')
  ).json()) as typeof body1;
  assert.equal(cleanupStatusAfter.job, null);
  assert.equal(cleanupStatusAfter.notice, null);

  // Docker & Download mocks push backend notifications directly to HubStoreMock
  const pullRes = await router.handleFetch('/demo/dockerctl/api/images/pull', {
    method: 'POST',
    bodyText: JSON.stringify({ image: 'alpine:3.20' }),
  });
  assert.equal(pullRes.status, 200);

  const deployRes = await router.handleFetch('/demo/qbittorrent/api/engine/deploy', {
    method: 'POST',
    bodyText: JSON.stringify({}),
  });
  assert.equal(deployRes.status, 200);

  const afterPluginPushes = (await (
    await router.handleFetch('./api/notifications')
  ).json()) as {
    notifications: Array<{ id: string; ownerPluginId: string; status: string; title: string }>;
  };
  assert.ok(
    afterPluginPushes.notifications.some(
      (n) => n.ownerPluginId === 'dockerctl' && n.title === '拉取镜像 alpine:3.20' && n.status === 'succeeded',
    ),
  );
  assert.ok(
    afterPluginPushes.notifications.some(
      (n) => n.ownerPluginId === 'qbittorrent' && n.title === '部署受管 qBittorrent 引擎' && n.status === 'succeeded',
    ),
  );

  // clearFinished clears all terminal items:
  // 1 hub uninstall + 2 nvr cleanup + 1 docker pull + 1 qbittorrent deploy = 5
  const clearAll = (await (
    await router.handleFetch('./api/notifications/dismiss', {
      method: 'POST',
      bodyText: JSON.stringify({ clearFinished: true }),
    })
  ).json()) as { ok: boolean; dismissedCount: number; notifications: unknown[] };
  assert.equal(clearAll.ok, true);
  assert.equal(clearAll.dismissedCount, 5);
  assert.equal(clearAll.notifications.length, 0);
});


test('CloudSync demo supports in-place task update, filters, throttling, bidirectional direction, and paginated history', async () => {
  const router = new DemoBackendRouter();
  for (const pluginId of ['115sync', 'aliyundrivesync'] as const) {
    const base = `/demo/${pluginId}/api/`;
    const status = await (await router.handleFetch(base + 'status')).json();
    assert.equal(status.ok, true);
    assert.ok(status.tasks.length >= 2);
    const target = status.tasks[0];

    // Paginated history
    const histRes = await router.handleFetch(`${base}tasks/history?taskId=${encodeURIComponent(target.id)}&page=1&pageSize=2`);
    assert.equal(histRes.status, 200);
    const hist = await histRes.json();
    assert.equal(hist.ok, true);
    assert.equal(hist.entries.length, 2);
    assert.ok(hist.total >= 3);
    assert.ok(hist.totalPages >= 2);
    assert.equal(hist.hasMore, true);
    assert.equal(typeof hist.entries[0].timestamp, 'number');
    assert.ok(hist.entries[0].timestamp > 1_700_000_000);

    // Non-structural update preserves completion state
    const upd1 = await (
      await router.handleFetch(base + 'tasks/update', {
        method: 'POST',
        bodyText: JSON.stringify({
          taskId: target.id,
          name: `${target.name}（已编辑）`,
          uploadLimitKbps: 512,
          downloadLimitKbps: 1024,
          filters: { excludeGlobs: ['*.tmp'], excludeExtensions: ['.log'], maxFileSizeBytes: 1048576 },
        }),
      })
    ).json();
    assert.equal(upd1.ok, true);
    assert.equal(upd1.task.percent, target.percent);
    assert.equal(upd1.task.uploadLimitKbps, 512);
    assert.equal(upd1.task.downloadLimitKbps, 1024);

    // Structural update (changing direction) resets progress
    const upd2 = await (
      await router.handleFetch(base + 'tasks/update', {
        method: 'POST',
        bodyText: JSON.stringify({
          taskId: target.id,
          direction: 'upload',
        }),
      })
    ).json();
    assert.equal(upd2.ok, true);
    assert.equal(upd2.task.direction, 'upload');
    assert.equal(upd2.task.percent, 0);
  }
});

test('NVR demo mock supports ONVIF LAN discovery, bounded RFC1918 range validation, and Profile S resolution', async () => {
  const router = new DemoBackendRouter();
  const base = '/demo/nvr/api/cameras/';

  // LAN auto-discovery marks already-added camera 192.168.31.120.
  const lanRes = await router.handleFetch(base + 'discover', {
    method: 'POST',
    bodyText: JSON.stringify({ mode: 'lan' }),
  });
  assert.equal(lanRes.status, 200);
  const lanData = await lanRes.json();
  assert.equal(lanData.ok, true);
  assert.ok(Array.isArray(lanData.devices) && lanData.devices.length >= 2);
  const existingCam = lanData.devices.find((d: { ip: string }) => d.ip === '192.168.31.120');
  const newCam = lanData.devices.find((d: { ip: string }) => d.ip === '192.168.31.126');
  assert.equal(existingCam?.alreadyAdded, true);
  assert.equal(newCam?.alreadyAdded, false);

  // Invalid, public, loopback, and oversized IP ranges return 400 or 403.
  assert.equal(
    (await router.handleFetch(base + 'discover', { method: 'POST', bodyText: JSON.stringify({ mode: 'range', ipRange: '8.8.8.0/28' }) })).status,
    403,
  );
  assert.equal(
    (await router.handleFetch(base + 'discover', { method: 'POST', bodyText: JSON.stringify({ mode: 'range', ipRange: '127.0.0.1-127.0.0.5' }) })).status,
    403,
  );
  assert.equal(
    (await router.handleFetch(base + 'discover', { method: 'POST', bodyText: JSON.stringify({ mode: 'range', ipRange: '192.168.0.0/22' }) })).status,
    400,
  );

  // Valid RFC1918 range succeeds.
  const rangeRes = await router.handleFetch(base + 'discover', {
    method: 'POST',
    bodyText: JSON.stringify({ mode: 'range', ipRange: '192.168.31.120-130' }),
  });
  assert.equal(rangeRes.status, 200);
  assert.equal((await rangeRes.json()).scannedHosts, 11);

  // Auth failure returns 401 ONVIF_AUTH_FAILED.
  const authFailRes = await router.handleFetch(base + 'onvif-resolve', {
    method: 'POST',
    bodyText: JSON.stringify({ xaddr: newCam.xaddr, username: 'admin', password: 'wrong' }),
  });
  assert.equal(authFailRes.status, 401);
  assert.equal((await authFailRes.json()).errorCode, 'ONVIF_AUTH_FAILED');

  // Valid resolve returns clean main and sub RTSP URLs.
  const resolveRes = await router.handleFetch(base + 'onvif-resolve', {
    method: 'POST',
    bodyText: JSON.stringify({ xaddr: newCam.xaddr, username: 'admin', password: 'secret' }),
  });
  assert.equal(resolveRes.status, 200);
  const resolved = await resolveRes.json();
  assert.equal(resolved.mainUrl, 'rtsp://192.168.31.126:554/stream1');
  assert.equal(resolved.subUrl, 'rtsp://192.168.31.126:554/stream2');
});

test('NVR demo mock supports alerts/webhook validation, maxArchiveGb, per-camera retentionDays, and motionEvents', async () => {
  const router = new DemoBackendRouter();
  const base = '/demo/nvr/api/';

  // Initial state includes alerts config (fault-only defaults), maxArchiveGb, and cam-living retentionDays.
  const stateResp = await (await router.handleFetch(base + 'state')).json();
  assert.equal(stateResp.ok, true);
  assert.equal(stateResp.storage.maxArchiveGb, 500);
  assert.equal(stateResp.alerts.enabled, true);
  assert.equal(stateResp.alerts.engineExit, true);
  assert.equal(stateResp.alerts.cameraOffline, true);
  assert.equal(stateResp.alerts.motionDetected, false);
  assert.equal(stateResp.alerts.storageQuota, false);
  const living = stateResp.cameras.find((c: { id: string }) => c.id === 'cam-living');
  assert.equal(living.retentionDays, 14);

  // Webhook validation rejects loopback and cloud metadata URLs.
  const badLoopback = await router.handleFetch(base + 'alerts/config', {
    method: 'POST',
    bodyText: JSON.stringify({ enabled: true, webhookUrl: 'http://127.0.0.1:8080/hook' }),
  });
  assert.equal(badLoopback.status, 400);

  const badMeta = await router.handleFetch(base + 'alerts/config', {
    method: 'POST',
    bodyText: JSON.stringify({ enabled: true, webhookUrl: 'http://169.254.169.254/latest/meta-data/' }),
  });
  assert.equal(badMeta.status, 400);

  // Valid HTTPS webhook and cooldown persist.
  const goodAlerts = await router.handleFetch(base + 'alerts/config', {
    method: 'POST',
    bodyText: JSON.stringify({
      enabled: true,
      engineExit: true,
      cameraOffline: true,
      motionDetected: true,
      storageQuota: true,
      cooldownMinutes: 10,
      webhookUrl: 'https://hooks.example.com/nvr',
    }),
  });
  assert.equal(goodAlerts.status, 200);
  const goodBody = await goodAlerts.json();
  assert.equal(goodBody.alerts.webhookUrl, 'https://hooks.example.com/nvr');
  assert.equal(goodBody.alerts.cooldownMinutes, 10);

  // Storage config updates maxArchiveGb.
  const storageResp = await (
    await router.handleFetch(base + 'storage/config', {
      method: 'POST',
      bodyText: JSON.stringify({
        recordingDir: stateResp.storage.recordingDir,
        retentionDays: 21,
        diskThresholdPercent: 85,
        maxArchiveGb: 300,
      }),
    })
  ).json();
  assert.equal(storageResp.storage.maxArchiveGb, 300);

  // Coverage returns motionEvents for motion-mode camera cam-living.
  const covResp = await (
    await router.handleFetch(
      `${base}recordings/coverage?cameraId=cam-living&from=2020-01-01T00:00:00Z&to=2030-01-01T00:00:00Z`,
    )
  ).json();
  assert.ok(Array.isArray(covResp.coverage) && covResp.coverage.length > 0);
  assert.ok(Array.isArray(covResp.motionEvents) && covResp.motionEvents.length > 0);
});
