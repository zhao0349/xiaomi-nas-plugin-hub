import assert from 'node:assert/strict';
import test from 'node:test';
import { DemoBackendRouter } from '../src/mocks/router.ts';

test('Demo Hub auth loop supports logout, login, password reset validation, and reset recovery', async () => {
  const router = new DemoBackendRouter();

  const initSession = (await (await router.handleFetch('./api/auth/session')).json()) as {
    ok: boolean;
    authenticated: boolean;
    userId: string | null;
  };
  assert.equal(initSession.ok, true);
  assert.equal(initSession.authenticated, true);
  assert.equal(initSession.userId, 'u10001');

  const logoutRes = await router.handleFetch('./api/auth/logout', { method: 'POST', bodyText: '{}' });
  assert.equal(logoutRes.status, 200);
  const logoutBody = (await logoutRes.json()) as { ok: boolean; loggedOut: boolean };
  assert.equal(logoutBody.ok, true);
  assert.equal(logoutBody.loggedOut, true);

  const afterLogoutSession = (await (await router.handleFetch('./api/auth/session')).json()) as {
    ok: boolean;
    authenticated: boolean;
    userId: string | null;
  };
  assert.equal(afterLogoutSession.authenticated, false);
  assert.equal(afterLogoutSession.userId, null);

  assert.equal((await router.handleFetch('./api/catalog')).status, 401);
  assert.equal((await router.handleFetch('./api/auth/security')).status, 401);
  assert.equal(
    (
      await router.handleFetch('./api/auth/password', {
        method: 'POST',
        bodyText: JSON.stringify({ newPassword: 'LongEnoughPassword123', confirmPassword: 'LongEnoughPassword123' }),
      })
    ).status,
    401,
  );

  assert.equal(
    (
      await router.handleFetch('./api/auth/login', {
        method: 'POST',
        bodyText: JSON.stringify({ userId: 'u10001', password: '   ' }),
      })
    ).status,
    400,
  );
  assert.equal(
    (
      await router.handleFetch('./api/auth/login', {
        method: 'POST',
        bodyText: JSON.stringify({ userId: '   ', password: 'demo-password' }),
      })
    ).status,
    400,
  );

  const loginRes = await router.handleFetch('./api/auth/login', {
    method: 'POST',
    bodyText: JSON.stringify({ userId: 'u10001', password: 'demo-any-password' }),
  });
  assert.equal(loginRes.status, 200);
  const loginBody = (await loginRes.json()) as {
    ok: boolean;
    userId: string;
    sessionToken: string;
    csrfToken: string;
  };
  assert.equal(loginBody.ok, true);
  assert.equal(loginBody.userId, 'u10001');
  assert.ok(loginBody.sessionToken.startsWith('demo-hub-session-'));
  assert.ok(loginBody.csrfToken.startsWith('demo-hub-csrf-'));
  assert.equal((await router.handleFetch('./api/catalog')).status, 200);
  const healthySecRes = await router.handleFetch('./api/auth/security');
  assert.equal(healthySecRes.status, 200);
  assert.deepEqual(await healthySecRes.json(), { ok: true, customPasswordConfigured: true });
  router.hubStore.setAuthConfigCorrupted(true);
  const corruptedSecRes = await router.handleFetch('./api/auth/security');
  assert.equal(corruptedSecRes.status, 200);
  assert.deepEqual(await corruptedSecRes.json(), {
    ok: true,
    customPasswordConfigured: false,
    corrupted: true,
    error: '管理密码记录损坏，请重新设置密码',
  });

  assert.equal(
    (
      await router.handleFetch('./api/auth/password', {
        method: 'POST',
        bodyText: JSON.stringify({ newPassword: 'short', confirmPassword: 'short' }),
      })
    ).status,
    400,
  );
  assert.equal(
    (
      await router.handleFetch('./api/auth/password', {
        method: 'POST',
        bodyText: JSON.stringify({
          newPassword: 'ValidPassphrase#2026',
          confirmPassword: 'DifferentPassphrase#2026',
        }),
      })
    ).status,
    400,
  );

  const pwdRes = await router.handleFetch('./api/auth/password', {
    method: 'POST',
    bodyText: JSON.stringify({
      newPassword: 'ValidPassphrase#2026',
      confirmPassword: 'ValidPassphrase#2026',
    }),
  });
  assert.equal(pwdRes.status, 200);
  const pwdBody = (await pwdRes.json()) as { ok: boolean; sessionToken: string; csrfToken: string };
  assert.equal(pwdBody.ok, true);
  assert.notEqual(pwdBody.sessionToken, loginBody.sessionToken);
  assert.notEqual(pwdBody.csrfToken, loginBody.csrfToken);
  const recoveredSecRes = await router.handleFetch('./api/auth/security');
  assert.equal(recoveredSecRes.status, 200);
  assert.deepEqual(await recoveredSecRes.json(), { ok: true, customPasswordConfigured: true });

  await router.handleFetch('./api/auth/logout', { method: 'POST', bodyText: '{}' });
  assert.equal((await router.handleFetch('./api/catalog')).status, 401);
  router.reset();
  assert.equal((await router.handleFetch('./api/catalog')).status, 200);
  const resetSession = (await (await router.handleFetch('./api/auth/session')).json()) as { authenticated: boolean };
  assert.equal(resetSession.authenticated, true);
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

test('UpdateCenter mock coordinates ignores, single checks, batch start/cancel, and reset', async () => {
  const router = new DemoBackendRouter();
  const initial = (await (await router.handleFetch('./api/updates')).json()) as {
    ok: boolean;
    badgeCount: number;
    hub: { hasUpdate: boolean; currentVersion: string; latestVersion: string };
    plugins: Array<{ id: string; hasUpdate: boolean; ignored: boolean }>;
    batch: { status: string; cancelRequested: boolean } | null;
  };
  assert.equal(initial.ok, true);
  assert.equal(initial.hub.hasUpdate, true);
  assert.equal(initial.badgeCount, 2); // Hub + dockerctl

  // Version ignore hides update from /api/catalog and reduces badgeCount
  const ignVer = (await (
    await router.handleFetch('./api/updates/ignore', {
      method: 'POST',
      bodyText: JSON.stringify({ target: 'plugin:dockerctl', mode: 'version', version: '1.0.4' }),
    })
  ).json()) as typeof initial;
  assert.equal(ignVer.badgeCount, 1);

  const catIgnored = (await (await router.handleFetch('./api/catalog')).json()) as {
    catalog: { packages: Array<{ id: string; status: string; updateIgnored?: boolean }> };
  };
  const dkIgnored = catIgnored.catalog.packages.find((p) => p.id === 'dockerctl');
  assert.equal(dkIgnored?.status, 'installed');
  assert.equal(dkIgnored?.updateIgnored, true);

  const chkIgnoredVer = (await (
    await router.handleFetch('./api/updates/check', {
      method: 'POST',
      bodyText: JSON.stringify({ target: 'plugin:dockerctl' }),
    })
  ).json()) as { checkOutcome: { kind: string; message: string } };
  assert.equal(chkIgnoredVer.checkOutcome.kind, 'ignored_version');
  assert.equal(chkIgnoredVer.checkOutcome.message, '最新版本为 1.0.4，已配置为忽略该版本');

  // Permanent ignore blocks check until clearPermanentIgnore=true
  await router.handleFetch('./api/updates/ignore', {
    method: 'POST',
    bodyText: JSON.stringify({ target: 'plugin:dockerctl', mode: 'all' }),
  });
  const blockedRes = await router.handleFetch('./api/updates/check', {
    method: 'POST',
    bodyText: JSON.stringify({ target: 'plugin:dockerctl' }),
  });
  assert.equal(blockedRes.status, 409);
  const cleared = (await (
    await router.handleFetch('./api/updates/check', {
      method: 'POST',
      bodyText: JSON.stringify({ target: 'plugin:dockerctl', clearPermanentIgnore: true }),
    })
  ).json()) as { badgeCount: number; checkOutcome: { kind: string } };
  assert.equal(cleared.checkOutcome.kind, 'update_available');
  assert.equal(cleared.badgeCount, 2);

  // Batch start (Hub + dockerctl) creates aggregate notification, cancel stops it cleanly
  const startRes = await router.handleFetch('./api/updates/batch/start', {
    method: 'POST',
    bodyText: JSON.stringify({ targets: ['plugin:dockerctl', 'hub'] }),
  });
  assert.equal(startRes.status, 202);
  const startBody = (await startRes.json()) as {
    batch: { batchId: string; status: string; items: Array<{ targetKey: string }> };
  };
  assert.equal(startBody.batch.status, 'waiting_hub_restart');
  assert.deepEqual(
    startBody.batch.items.map((it) => it.targetKey),
    ['hub', 'plugin:dockerctl'],
  );

  const notifs = (await (await router.handleFetch('./api/notifications')).json()) as {
    notifications: Array<{ id: string; actionKind: string | null }>;
  };
  const agg = notifs.notifications.find((n) => n.id === `hub:batch-update:${startBody.batch.batchId}`);
  assert.ok(agg);
  assert.equal(agg.actionKind, 'hub_cancel_batch_update');

  const cancelBody = (await (
    await router.handleFetch('./api/updates/batch/cancel', { method: 'POST', bodyText: '{}' })
  ).json()) as { batch: { status: string; cancelRequested: boolean } };
  assert.equal(cancelBody.batch.status, 'cancelled');
  assert.equal(cancelBody.batch.cancelRequested, true);

  // Reset restores clean initial snapshot
  router.reset();
  const afterReset = (await (await router.handleFetch('./api/updates')).json()) as typeof initial;
  assert.equal(afterReset.badgeCount, 2);
  assert.equal(afterReset.batch, null);
});

test('Hub developer mode mock enforces PENDING countdown, expiry, demo SSH approval, and revoke', async () => {
  const router = new DemoBackendRouter();
  const states: string[] = [];
  const unsubscribe = router.hubStore.subscribeDeveloperMode((s) => states.push(s));

  const initRes = (await (await router.handleFetch('/api/developer-mode')).json()) as {
    ok: boolean;
    developerMode: {
      state: string;
      enabled: boolean;
      pendingCode: string;
      pendingRemainingSec: number;
      sshRequestCommand: string;
      sshRevokeCommand: string;
    };
  };
  assert.equal(initRes.ok, true);
  assert.equal(initRes.developerMode.state, 'DISABLED');
  assert.equal(initRes.developerMode.enabled, false);
  assert.equal(initRes.developerMode.pendingRemainingSec, 0);
  assert.ok(initRes.developerMode.sshRequestCommand.includes('hub.developer_mode request'));
  assert.ok(initRes.developerMode.sshRevokeCommand.includes('hub.developer_mode revoke'));

  const realNow = Date.now;
  let fakeNow = realNow();
  Date.now = () => fakeNow;
  try {
    // DISABLED guards match hub/root_approval.py
    const revInitDisabled = await router.handleFetch('/api/developer-mode/revoke/init', {
      method: 'POST',
      bodyText: '{}',
    });
    assert.equal(revInitDisabled.status, 409);
    assert.equal(((await revInitDisabled.json()) as { errorCode: string }).errorCode, 'DEVELOPER_MODE_NOT_ENABLED');
    const revDisabled = await router.handleFetch('/api/developer-mode/revoke', {
      method: 'POST',
      bodyText: '{}',
    });
    assert.equal(revDisabled.status, 409);
    assert.equal(((await revDisabled.json()) as { errorCode: string }).errorCode, 'DEVELOPER_MODE_NOT_ENABLED');
    const cancelDisabled = await router.handleFetch('/api/developer-mode/pending/cancel', {
      method: 'POST',
      bodyText: '{}',
    });
    assert.equal(cancelDisabled.status, 200);
    assert.equal(
      ((await cancelDisabled.json()) as { developerMode: { state: string } }).developerMode.state,
      'DISABLED',
    );

    const reqRes = (await (
      await router.handleFetch('/api/developer-mode/request', { method: 'POST', bodyText: '{}' })
    ).json()) as {
      ok: boolean;
      developerMode: {
        state: string;
        pendingCode: string;
        pendingRemainingSec: number;
        sshApproveCommand: string;
      };
    };
    assert.equal(reqRes.ok, true);
    assert.equal(reqRes.developerMode.state, 'PENDING');
    assert.ok(reqRes.developerMode.pendingCode.length > 0);
    assert.equal(reqRes.developerMode.pendingRemainingSec, 600);
    assert.ok(reqRes.developerMode.sshApproveCommand.includes(reqRes.developerMode.pendingCode));

    // PENDING conflict guards
    const reqInitPending = await router.handleFetch('/api/developer-mode/request/init', {
      method: 'POST',
      bodyText: '{}',
    });
    assert.equal(reqInitPending.status, 409);
    assert.equal(
      ((await reqInitPending.json()) as { errorCode: string }).errorCode,
      'DEVELOPER_MODE_ALREADY_PENDING',
    );
    const reqPending = await router.handleFetch('/api/developer-mode/request', {
      method: 'POST',
      bodyText: '{}',
    });
    assert.equal(reqPending.status, 409);
    assert.equal(
      ((await reqPending.json()) as { errorCode: string }).errorCode,
      'DEVELOPER_MODE_ALREADY_PENDING',
    );
    const revInitPending = await router.handleFetch('/api/developer-mode/revoke/init', {
      method: 'POST',
      bodyText: '{}',
    });
    assert.equal(revInitPending.status, 409);
    assert.equal(
      ((await revInitPending.json()) as { errorCode: string }).errorCode,
      'DEVELOPER_MODE_NOT_ENABLED',
    );

    fakeNow += 125_000;
    const midRes = (await (await router.handleFetch('/api/developer-mode')).json()) as {
      developerMode: { state: string; pendingRemainingSec: number };
    };
    assert.equal(midRes.developerMode.state, 'PENDING');
    assert.equal(midRes.developerMode.pendingRemainingSec, 475);

    fakeNow += 480_000;
    const expRes = (await (await router.handleFetch('/api/developer-mode')).json()) as {
      developerMode: { state: string; pendingCode: string; pendingRemainingSec: number };
    };
    assert.equal(expRes.developerMode.state, 'DISABLED');
    assert.equal(expRes.developerMode.pendingCode, '');
    assert.equal(expRes.developerMode.pendingRemainingSec, 0);

    // pending/cancel transitions PENDING -> DISABLED cleanly
    await router.handleFetch('/api/developer-mode/request', { method: 'POST', bodyText: '{}' });
    const cancelPending = await router.handleFetch('/api/developer-mode/pending/cancel', {
      method: 'POST',
      bodyText: '{}',
    });
    assert.equal(cancelPending.status, 200);
    assert.equal(
      ((await cancelPending.json()) as { developerMode: { state: string } }).developerMode.state,
      'DISABLED',
    );

    await router.handleFetch('/api/developer-mode/request', { method: 'POST', bodyText: '{}' });
    assert.equal(router.hubStore.getDeveloperModeState(), 'PENDING');
    const approved = router.hubStore.approveDeveloperModeForDemo();
    assert.equal(approved.state, 'ENABLED');
    assert.equal(approved.enabled, true);
    assert.equal(approved.enabledVia, 'ssh_approve');
    assert.equal(approved.expiresAtMs, null);

    // ENABLED conflict guards
    const reqInitEnabled = await router.handleFetch('/api/developer-mode/request/init', {
      method: 'POST',
      bodyText: '{}',
    });
    assert.equal(reqInitEnabled.status, 409);
    assert.equal(
      ((await reqInitEnabled.json()) as { errorCode: string }).errorCode,
      'DEVELOPER_MODE_ALREADY_ENABLED',
    );
    const reqEnabled = await router.handleFetch('/api/developer-mode/request', {
      method: 'POST',
      bodyText: '{}',
    });
    assert.equal(reqEnabled.status, 409);
    assert.equal(
      ((await reqEnabled.json()) as { errorCode: string }).errorCode,
      'DEVELOPER_MODE_ALREADY_ENABLED',
    );
    const cancelEnabled = await router.handleFetch('/api/developer-mode/pending/cancel', {
      method: 'POST',
      bodyText: '{}',
    });
    assert.equal(cancelEnabled.status, 409);
    assert.equal(
      ((await cancelEnabled.json()) as { errorCode: string }).errorCode,
      'DEVELOPER_MODE_ENABLED_REQUIRES_REVOKE',
    );

    const revRes = (await (
      await router.handleFetch('/api/developer-mode/revoke', { method: 'POST', bodyText: '{}' })
    ).json()) as {
      developerMode: { state: string; enabled: boolean };
    };
    assert.equal(revRes.developerMode.state, 'DISABLED');
    assert.equal(revRes.developerMode.enabled, false);
    assert.deepEqual(states, [
      'PENDING',
      'DISABLED',
      'PENDING',
      'DISABLED',
      'PENDING',
      'ENABLED',
      'DISABLED',
    ]);
  } finally {
    Date.now = realNow;
    unsubscribe();
  }
});
