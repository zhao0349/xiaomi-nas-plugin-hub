import assert from 'node:assert/strict';
import test from 'node:test';
import { DemoBackendRouter } from '../src/mocks/router.ts';

test('MiCloudBackup runtime mock supports albums, private folders, media filter, verify/repair, realtime, QR relogin, and recorder', async () => {
  const router = new DemoBackendRouter();

  // State, albums excluding 1000, two-stage private folder check, failed retry
  const mcbState = (await (await router.handleFetch('/demo/micloudbackup/api/state')).json()) as {
    ok: boolean;
    accounts: Array<{ accountId: string; e2eeUnlocked: boolean }>;
    tasks: Array<{ id: string; failedCount: number }>;
  };
  assert.equal(mcbState.ok, true);
  assert.equal(mcbState.accounts.length, 2);
  const mcbAlbums = (await (await router.handleFetch('/demo/micloudbackup/api/accounts/albums?accountId=mi_demo_main')).json()) as {
    ok: boolean;
    albums: Array<{ albumId: string }>;
    privateAlbum: { present: boolean; albumId: string };
  };
  assert.equal(mcbAlbums.ok, true);
  assert.equal(mcbAlbums.albums.some((a) => a.albumId === '1000'), false);
  assert.equal(mcbAlbums.privateAlbum.present, true);
  const mcbBadDot = await router.handleFetch('/demo/micloudbackup/api/tasks/save', {
    method: 'POST',
    bodyText: JSON.stringify({
      name: 'bad',
      accountId: 'mi_demo_main',
      targetDir: '/nas/pool0/u10001/data/小米云相册',
      includePrivateAlbum: true,
      privateAlbumConfirmed: true,
      privateParentPath: '/nas/pool0/u10001/data/小米云相册',
      privateFolderName: '../escape',
      privateHideDot: true,
    }),
  });
  assert.equal(mcbBadDot.status, 400);
  const mcbRetry = (await (
    await router.handleFetch('/demo/micloudbackup/api/tasks/retry-failed', {
      method: 'POST',
      bodyText: JSON.stringify({ taskId: 'task_demo_1', retryFailedOnly: true }),
    })
  ).json()) as { ok: boolean; queued: boolean; mode?: string };
  assert.equal(mcbRetry.ok, true);
  assert.equal(mcbRetry.queued, true);
  assert.equal(mcbRetry.mode, 'retry_failed');

  // New dirPreset, mediaFilter cursor reset, xmpSidecar, verify & repair flows
  const mcbSaveFiltered = (await (
    await router.handleFetch('/demo/micloudbackup/api/tasks/save', {
      method: 'POST',
      bodyText: JSON.stringify({
        name: '仅图片归档',
        accountId: 'mi_demo_main',
        targetDir: '/nas/pool0/u10001/data/仅图片归档',
        selectedAlbumIds: ['1'],
        dirPreset: 'ym_album',
        mediaFilter: 'image',
        xmpSidecar: true,
        schedule: 'manual',
      }),
    })
  ).json()) as {
    ok: boolean;
    task: { id: string; dirPreset: string; mediaFilter: string; xmpSidecar: boolean };
    cursorReset: boolean;
  };
  assert.equal(mcbSaveFiltered.ok, true);
  assert.equal(mcbSaveFiltered.task.dirPreset, 'ym_album');
  assert.equal(mcbSaveFiltered.task.mediaFilter, 'image');
  assert.equal(mcbSaveFiltered.task.xmpSidecar, true);
  assert.equal(mcbSaveFiltered.cursorReset, false);
  const mcbExpandFilter = (await (
    await router.handleFetch('/demo/micloudbackup/api/tasks/save', {
      method: 'POST',
      bodyText: JSON.stringify({
        id: mcbSaveFiltered.task.id,
        name: '仅图片归档',
        accountId: 'mi_demo_main',
        targetDir: '/nas/pool0/u10001/data/仅图片归档',
        selectedAlbumIds: ['1'],
        dirPreset: 'ym_album',
        mediaFilter: 'all',
        xmpSidecar: true,
        schedule: 'manual',
      }),
    })
  ).json()) as { ok: boolean; cursorReset: boolean };
  assert.equal(mcbExpandFilter.ok, true);
  assert.equal(mcbExpandFilter.cursorReset, true);
  const mcbVerify = (await (
    await router.handleFetch('/demo/micloudbackup/api/tasks/verify', {
      method: 'POST',
      bodyText: JSON.stringify({ taskId: 'task_demo_1', mode: 'deep' }),
    })
  ).json()) as { ok: boolean; queued: boolean };
  assert.equal(mcbVerify.ok, true);
  const mcbReport = (await (
    await router.handleFetch('/demo/micloudbackup/api/tasks/verify-report?taskId=task_demo_1')
  ).json()) as {
    ok: boolean;
    report: {
      missingCount: number;
      suspectedCorruptedCount: number;
      items: Array<{ itemId: string; defaultAction: string }>;
    };
  };
  assert.equal(mcbReport.ok, true);
  assert.equal(mcbReport.report.missingCount, 1);
  assert.equal(mcbReport.report.suspectedCorruptedCount, 1);
  const mcbRepair = (await (
    await router.handleFetch('/demo/micloudbackup/api/tasks/repair', {
      method: 'POST',
      bodyText: JSON.stringify({
        taskId: 'task_demo_1',
        actions: [{ itemId: 'demo_miss_1', action: 'redownload' }],
      }),
    })
  ).json()) as { ok: boolean; queued: boolean };
  assert.equal(mcbRepair.ok, true);
  const mcbReportAfter = (await (
    await router.handleFetch('/demo/micloudbackup/api/tasks/verify-report?taskId=task_demo_1')
  ).json()) as { ok: boolean; report: { missingCount: number; totalChecked: number; prunedDeletedCount: number } };
  assert.equal(mcbReportAfter.report.missingCount, 0);
  const prevTotalChecked = mcbReportAfter.report.totalChecked;
  const mcbForget = (await (
    await router.handleFetch('/demo/micloudbackup/api/tasks/repair', {
      method: 'POST',
      bodyText: JSON.stringify({
        taskId: 'task_demo_1',
        actions: [{ itemId: 'demo_edited_1', action: 'forget' }],
      }),
    })
  ).json()) as { ok: boolean; queued: boolean };
  assert.equal(mcbForget.ok, true);
  const mcbReportAfterForget = (await (
    await router.handleFetch('/demo/micloudbackup/api/tasks/verify-report?taskId=task_demo_1')
  ).json()) as { ok: boolean; report: { totalChecked: number; prunedDeletedCount: number } };
  assert.equal(mcbReportAfterForget.report.totalChecked, prevTotalChecked - 1);
  assert.equal(mcbReportAfterForget.report.prunedDeletedCount, 1);

  // Realtime push toggle dynamically reflects account realtimeStatus
  const mcbSaveRt = (await (
    await router.handleFetch('/demo/micloudbackup/api/tasks/save', {
      method: 'POST',
      bodyText: JSON.stringify({
        id: mcbSaveFiltered.task.id,
        name: '仅图片归档',
        accountId: 'mi_demo_main',
        targetDir: '/nas/pool0/u10001/data/仅图片归档',
        selectedAlbumIds: ['1'],
        dirPreset: 'ym_album',
        mediaFilter: 'all',
        xmpSidecar: true,
        realtimeEnabled: true,
        schedule: 'manual',
        enabled: true,
      }),
    })
  ).json()) as { ok: boolean; task: { realtimeEnabled: boolean } };
  assert.equal(mcbSaveRt.ok, true);
  assert.equal(mcbSaveRt.task.realtimeEnabled, true);
  const mcbStateRtOn = (await (await router.handleFetch('/demo/micloudbackup/api/state')).json()) as {
    accounts: Array<{ accountId: string; realtimeStatus: string; realtimeLastEventAt: number | null }>;
  };
  const mcbAcctOn = mcbStateRtOn.accounts.find((a) => a.accountId === 'mi_demo_main');
  assert.equal(mcbAcctOn?.realtimeStatus, 'connected');
  assert.equal(typeof mcbAcctOn?.realtimeLastEventAt, 'number');

  const mcbRefreshRtOn = (await (
    await router.handleFetch('/demo/micloudbackup/api/accounts/refresh', {
      method: 'POST',
      bodyText: JSON.stringify({ accountId: 'mi_demo_main' }),
    })
  ).json()) as { ok: boolean; account: { realtimeStatus: string; realtimeLastEventAt: number | null } };
  assert.equal(mcbRefreshRtOn.ok, true);
  assert.equal(mcbRefreshRtOn.account.realtimeStatus, 'connected');
  assert.equal(typeof mcbRefreshRtOn.account.realtimeLastEventAt, 'number');

  // enabled: false && realtimeEnabled: true -> account realtimeStatus must be disabled
  await router.handleFetch('/demo/micloudbackup/api/tasks/save', {
    method: 'POST',
    bodyText: JSON.stringify({
      id: mcbSaveFiltered.task.id,
      name: '仅图片归档',
      accountId: 'mi_demo_main',
      targetDir: '/nas/pool0/u10001/data/仅图片归档',
      selectedAlbumIds: ['1'],
      dirPreset: 'ym_album',
      mediaFilter: 'all',
      xmpSidecar: true,
      realtimeEnabled: true,
      schedule: 'manual',
      enabled: false,
    }),
  });
  const mcbStateRtPaused = (await (await router.handleFetch('/demo/micloudbackup/api/state')).json()) as {
    accounts: Array<{ accountId: string; realtimeStatus: string; realtimeLastEventAt: number | null }>;
  };
  const mcbAcctPaused = mcbStateRtPaused.accounts.find((a) => a.accountId === 'mi_demo_main');
  assert.equal(mcbAcctPaused?.realtimeStatus, 'disabled');
  assert.equal(mcbAcctPaused?.realtimeLastEventAt, null);

  // Re-enable then delete task -> account realtimeStatus must return to disabled
  await router.handleFetch('/demo/micloudbackup/api/tasks/save', {
    method: 'POST',
    bodyText: JSON.stringify({
      id: mcbSaveFiltered.task.id,
      name: '仅图片归档',
      accountId: 'mi_demo_main',
      targetDir: '/nas/pool0/u10001/data/仅图片归档',
      selectedAlbumIds: ['1'],
      dirPreset: 'ym_album',
      mediaFilter: 'all',
      xmpSidecar: true,
      realtimeEnabled: true,
      schedule: 'manual',
      enabled: true,
    }),
  });
  await router.handleFetch('/demo/micloudbackup/api/tasks/delete', {
    method: 'POST',
    bodyText: JSON.stringify({ taskId: mcbSaveFiltered.task.id }),
  });
  const mcbStateRtOff = (await (await router.handleFetch('/demo/micloudbackup/api/state')).json()) as {
    accounts: Array<{ accountId: string; realtimeStatus: string; realtimeLastEventAt: number | null }>;
  };
  const mcbAcctOff = mcbStateRtOff.accounts.find((a) => a.accountId === 'mi_demo_main');
  assert.equal(mcbAcctOff?.realtimeStatus, 'disabled');
  assert.equal(mcbAcctOff?.realtimeLastEventAt, null);

  // QR relogin for an existing account must update it in place without duplicating accounts
  const qrStartRes = (await (
    await router.handleFetch('/demo/micloudbackup/api/accounts/login-qr/start', {
      method: 'POST',
      bodyText: JSON.stringify({ reloginAccountId: 'mi_demo_main' }),
    })
  ).json()) as { ok: boolean; flowId: string };
  assert.equal(qrStartRes.ok, true);
  await router.handleFetch(`/demo/micloudbackup/api/accounts/login-qr/status?flowId=${qrStartRes.flowId}`);
  await router.handleFetch(`/demo/micloudbackup/api/accounts/login-qr/status?flowId=${qrStartRes.flowId}`);
  const qrDoneRes = (await (
    await router.handleFetch(`/demo/micloudbackup/api/accounts/login-qr/status?flowId=${qrStartRes.flowId}`)
  ).json()) as { ok: boolean; status: string; account: { accountId: string; status: string; realtimeStatus: string } };
  assert.equal(qrDoneRes.ok, true);
  assert.equal(qrDoneRes.status, 'completed');
  assert.equal(qrDoneRes.account.accountId, 'mi_demo_main');
  assert.equal(qrDoneRes.account.status, 'ok');
  assert.equal(qrDoneRes.account.realtimeStatus, 'disabled');
  const mcbStateAfterRelogin = (await (await router.handleFetch('/demo/micloudbackup/api/state')).json()) as {
    accounts: Array<{ accountId: string; status: string; loginMethod: string }>;
  };
  assert.equal(mcbStateAfterRelogin.accounts.length, 2);
  assert.equal(mcbStateAfterRelogin.accounts.find((a) => a.accountId === 'mi_demo_main')?.status, 'ok');
  assert.equal(mcbStateAfterRelogin.accounts.find((a) => a.accountId === 'mi_demo_main')?.loginMethod, 'qr');
  assert.equal(mcbRetry.queued, true);

  // Recorder summary, seeded task_demo_2, create/validate recorder task, immutability, realtime forced false
  const recSummary = (await (
    await router.handleFetch('/demo/micloudbackup/api/accounts/recorder-summary?accountId=mi_demo_main')
  ).json()) as {
    ok: boolean;
    totalCount: number;
    categories: Array<{ category: string; count: number }>;
  };
  assert.equal(recSummary.ok, true);
  assert.equal(recSummary.totalCount, 110);
  assert.equal(recSummary.categories.length, 4);
  const mcbStateWithRec = (await (await router.handleFetch('/demo/micloudbackup/api/state')).json()) as {
    tasks: Array<{ id: string; taskType: string; dirPreset: string }>;
  };
  assert.ok(mcbStateWithRec.tasks.some((t) => t.id === 'task_demo_2' && t.taskType === 'recorder'));

  const recImmutable = await router.handleFetch('/demo/micloudbackup/api/tasks/save', {
    method: 'POST',
    bodyText: JSON.stringify({
      id: 'task_demo_2',
      name: 'try change type',
      accountId: 'mi_demo_main',
      taskType: 'gallery',
      targetDir: '/nas/pool0/u10001/data/小米云录音',
      selectedAlbumIds: ['1'],
    }),
  });
  assert.equal(recImmutable.status, 400);

  const recSave = (await (
    await router.handleFetch('/demo/micloudbackup/api/tasks/save', {
      method: 'POST',
      bodyText: JSON.stringify({
        name: '通话录音归档',
        accountId: 'mi_demo_main',
        taskType: 'recorder',
        targetDir: '/nas/pool0/u10001/data/通话录音归档',
        selectedCategories: ['phonecall', 'app'],
        dirPreset: 'category_ym',
        metadataSidecar: true,
        audioTagBackfillMp3: true,
        realtimeEnabled: true,
        schedule: 'manual',
      }),
    })
  ).json()) as {
    ok: boolean;
    task: {
      id: string;
      taskType: string;
      realtimeEnabled: boolean;
      metadataSidecar: boolean;
      audioTagBackfillMp3: boolean;
    };
  };
  assert.equal(recSave.ok, true);
  assert.equal(recSave.task.taskType, 'recorder');
  assert.equal(recSave.task.realtimeEnabled, false);
  assert.equal(recSave.task.metadataSidecar, true);
  assert.equal(recSave.task.audioTagBackfillMp3, true);

  const recVerify = (await (
    await router.handleFetch('/demo/micloudbackup/api/tasks/verify', {
      method: 'POST',
      bodyText: JSON.stringify({ taskId: recSave.task.id, mode: 'quick' }),
    })
  ).json()) as { ok: boolean };
  assert.equal(recVerify.ok, true);
  const recReport = (await (
    await router.handleFetch(`/demo/micloudbackup/api/tasks/verify-report?taskId=${recSave.task.id}`)
  ).json()) as {
    ok: boolean;
    report: { items: Array<{ itemId: string; cloudDeleted?: boolean }> };
  };
  assert.equal(recReport.ok, true);
  assert.ok(recReport.report.items.some((it) => it.cloudDeleted === true));
});
