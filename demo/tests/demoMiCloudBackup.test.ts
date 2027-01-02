import assert from 'node:assert/strict';
import test from 'node:test';
import { DemoBackendRouter } from '../src/mocks/router.ts';

test('MiCloudBackup demo mock covers state, albums, private folder guard, realtime toggle, relogin, and recorder', async () => {
  const router = new DemoBackendRouter();
  // 11: micloudbackup state, albums excluding 1000, two-stage private folder check, failed retry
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
  ).json()) as { ok: boolean; task: { id: string; dirPreset: string; mediaFilter: string; xmpSidecar: boolean }; cursorReset: boolean };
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
  ).json()) as { ok: boolean; report: { missingCount: number; suspectedCorruptedCount: number; items: Array<{ itemId: string; defaultAction: string }> } };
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

test('MiCloudBackup demo allocates non-colliding task IDs on first recorder creation', async () => {
  const router = new DemoBackendRouter();
  const res = await router.handleFetch('/demo/micloudbackup/api/tasks/save', {
    method: 'POST',
    bodyText: JSON.stringify({
      name: '首次创建云录音任务',
      accountId: 'mi_demo_main',
      taskType: 'recorder',
      targetDir: '/nas/pool0/u10001/data/首次创建云录音',
      selectedCategories: ['phonecall'],
      dirPreset: 'ym_flat',
      schedule: 'manual',
    }),
  });
  assert.equal(res.status, 200);
  const body = (await res.json()) as { ok: boolean; task: { id: string; taskType: string } };
  assert.equal(body.ok, true);
  assert.equal(body.task.taskType, 'recorder');
  assert.notEqual(body.task.id, 'task_demo_1');
  assert.notEqual(body.task.id, 'task_demo_2');

  const state = (await (await router.handleFetch('/demo/micloudbackup/api/state')).json()) as {
    tasks: Array<{ id: string; taskType: string }>;
  };
  assert.ok(state.tasks.some((t) => t.id === 'task_demo_1' && t.taskType === 'gallery'));
  assert.ok(state.tasks.some((t) => t.id === 'task_demo_2' && t.taskType === 'recorder'));
  assert.ok(state.tasks.some((t) => t.id === 'task_demo_3' && t.taskType === 'drive'));
  assert.ok(state.tasks.some((t) => t.id === body.task.id && t.taskType === 'recorder'));
});

test('MiCloudBackup demo supports drive folders, 3 sync modes, verify, and validation', async () => {
  const router = new DemoBackendRouter();
  const folderRes = await router.handleFetch('/demo/micloudbackup/api/accounts/drive-folders?accountId=mi_demo_main');
  assert.equal(folderRes.status, 200);
  const folderBody = (await folderRes.json()) as {
    ok: boolean;
    folders: Array<{ folderId: string; name: string }>;
    rootFileCount: number;
  };
  assert.equal(folderBody.ok, true);
  assert.ok(folderBody.folders.length >= 2);
  assert.ok(folderBody.rootFileCount > 0);

  const badRes = await router.handleFetch('/demo/micloudbackup/api/tasks/save', {
    method: 'POST',
    bodyText: JSON.stringify({
      name: '空范围云盘任务',
      accountId: 'mi_demo_main',
      taskType: 'drive',
      targetDir: '/nas/pool0/u10001/data/小米云盘',
      driveScope: 'selected',
      selectedDriveFolderIds: [],
      includeDriveRootFiles: false,
      driveSyncMode: 'smart',
    }),
  });
  assert.equal(badRes.status, 400);

  const saveRes = await router.handleFetch('/demo/micloudbackup/api/tasks/save', {
    method: 'POST',
    bodyText: JSON.stringify({
      name: '工作文档只增不减',
      accountId: 'mi_demo_main',
      taskType: 'drive',
      targetDir: '/nas/pool0/u10001/data/工作备份',
      driveScope: 'selected',
      selectedDriveFolderIds: [folderBody.folders[0].folderId],
      includeDriveRootFiles: true,
      driveSyncMode: 'append_only',
      realtimeEnabled: true,
      schedule: 'manual',
    }),
  });
  assert.equal(saveRes.status, 200);
  const saveBody = (await saveRes.json()) as {
    ok: boolean;
    task: { id: string; taskType: string; driveSyncMode: string; realtimeEnabled: boolean };
  };
  assert.equal(saveBody.ok, true);
  assert.equal(saveBody.task.taskType, 'drive');
  assert.equal(saveBody.task.driveSyncMode, 'append_only');
  assert.equal(saveBody.task.realtimeEnabled, true);
  assert.notEqual(saveBody.task.id, 'task_demo_3');

  const runRes = await router.handleFetch('/demo/micloudbackup/api/tasks/run', {
    method: 'POST',
    bodyText: JSON.stringify({ taskId: saveBody.task.id }),
  });
  assert.equal(runRes.status, 200);

  const verRes = await router.handleFetch('/demo/micloudbackup/api/tasks/verify', {
    method: 'POST',
    bodyText: JSON.stringify({ taskId: saveBody.task.id, mode: 'quick' }),
  });
  assert.equal(verRes.status, 200);
  const repRes = await router.handleFetch(
    `/demo/micloudbackup/api/tasks/verify-report?taskId=${encodeURIComponent(saveBody.task.id)}`,
  );
  const repBody = (await repRes.json()) as { ok: boolean; report: { missingCount: number } };
  assert.equal(repBody.ok, true);
  assert.equal(repBody.report.missingCount, 1);
});

const MICLOUD_DEMO_ROOT = '/nas/pool0/u10001/data';

async function saveMiCloudDemoTask(router: DemoBackendRouter, payload: Record<string, unknown>) {
  const response = await router.handleFetch('/demo/micloudbackup/api/tasks/save', {
    method: 'POST',
    bodyText: JSON.stringify({ accountId: 'mi_demo_main', ...payload }),
  });
  return {
    status: response.status,
    body: await response.json() as {
      ok: boolean; errorCode?: string; privateEffectivePath?: string;
      task?: {
        id: string; targetDir: string; runtimeState: string; realtimeEnabled: boolean;
        privateParentPath: string; privateFolderName: string; privateEffectivePath: string;
        syncedCount: number; lastRunAt: number | null;
      };
    },
  };
}

// Demo manual runs finish synchronously. Inject a running state only for tests
// of the asynchronous backend API's configuration-write contract.
function runningDemoTask(router: DemoBackendRouter, id: string) {
  const mock = router.plugins.micloudbackup as unknown as {
    tasks: Array<{ id: string; runtimeState: string; targetDir: string }>;
  };
  const task = mock.tasks.find((t) => t.id === id);
  assert.ok(task);
  task.runtimeState = 'running';
  return task;
}

test('MiCloudBackup demo supports note, contact, sms, and calllog tasks with guards', async () => {
  const router = new DemoBackendRouter();
  const save = (payload: Record<string, unknown>) => saveMiCloudDemoTask(router, payload);
  const base = MICLOUD_DEMO_ROOT;

  const summary = await router.handleFetch('/demo/micloudbackup/api/accounts/note-summary?accountId=mi_demo_main');
  assert.equal(summary.status, 200);
  const counts = (await summary.json()) as { ok: boolean; noteCount: number; todoCount: number };
  assert.equal(counts.ok, true);
  assert.ok(counts.noteCount > 0);
  assert.ok(counts.todoCount > 0);

  const noteConfig = {
    name: '笔记与待办归档', taskType: 'note', targetDir: `${base}/小米云笔记`,
    includeTodo: true, noteArchiveHistory: true, includePrivateNotes: true,
    privateNotesConfirmed: true, privateFolderName: '私密笔记', privateHideDot: true,
    realtimeEnabled: true,
  };
  const noConfirm = await save({ ...noteConfig, privateNotesConfirmed: false });
  assert.equal(noConfirm.status, 400);
  assert.equal(noConfirm.body.errorCode, 'PRIVATE_CONFIRM_REQUIRED');
  const dotBad = await save({ ...noteConfig, privateFolderName: '.bad' });
  assert.equal(dotBad.status, 400);
  assert.equal(dotBad.body.errorCode, 'PRIVATE_FOLDER_DOT_FORBIDDEN');

  const { body: noteOk, status: noteStatus } = await save({ ...noteConfig, privateParentPath: noteConfig.targetDir });
  assert.equal(noteStatus, 200);
  assert.equal(noteOk.ok, true);
  assert.equal(noteOk.privateEffectivePath, `${noteConfig.targetDir}/.私密笔记`);
  assert.equal(noteOk.task?.realtimeEnabled, true);

  for (const [taskType, extra] of [
    ['contact', { contactSnapshotRetention: 10, realtimeEnabled: true }],
    ['sms', { smsIncludeLocked: true, smsExportMarkdown: true, smsExportCsv: true, smsLookupContacts: true, realtimeEnabled: true }],
    ['calllog', { calllogExportCsv: true, calllogLookupContacts: true, realtimeEnabled: true }],
  ] as const) {
    const { status, body } = await save({ name: `${taskType}备份`, taskType, targetDir: `${base}/${taskType}`, ...extra });
    assert.equal(status, 200);
    assert.equal(body.ok, true);
    assert.equal(body.task?.realtimeEnabled, taskType !== 'calllog');
    const verify = await router.handleFetch('/demo/micloudbackup/api/tasks/verify', {
      method: 'POST', bodyText: JSON.stringify({ taskId: body.task!.id, mode: 'quick' }),
    });
    assert.equal(verify.status, 200);
  }

  const publicNote = {
    id: noteOk.task!.id, name: noteConfig.name, taskType: 'note', targetDir: noteConfig.targetDir,
    includePrivateNotes: false, privateParentPath: `${base}/should_clear`, privateFolderName: 'should_clear',
  };
  const { body: noteNoPriv } = await save(publicNote);
  assert.equal(noteNoPriv.ok, true);
  for (const key of ['privateParentPath', 'privateFolderName', 'privateEffectivePath'] as const) {
    assert.equal(noteNoPriv.task?.[key], '');
  }

  // Editing the seeded task preserves the runtime and existing backup metadata.
  const { body: galleryEdit } = await save({
    id: 'task_demo_1', name: '主力相册每日备份-更新', taskType: 'gallery',
    targetDir: `${base}/小米云相册`, selectedAlbumIds: ['1', '2'],
  });
  assert.equal(galleryEdit.ok, true);
  assert.equal(galleryEdit.task?.syncedCount, 1520);
  assert.ok(galleryEdit.task?.lastRunAt != null);

  // These are public API outcomes, not references to the mock's helper functions.
  const rejected = [
    { task: { name: '通讯录非法保留数', taskType: 'contact', targetDir: `${base}/contact_bad`, contactSnapshotRetention: true }, status: 400, code: 'TASK_INVALID_RETENTION' },
    { task: { name: '跨类型冲突', taskType: 'contact', targetDir: `${base}/小米云相册` }, status: 409, code: 'TASK_DIR_CONFLICT' },
    { task: { ...noteConfig, name: '私密与待办冲突', targetDir: `${base}/note_intra`, privateParentPath: `${base}/note_intra`, privateFolderName: 'todos', privateHideDot: false }, status: 400, code: 'PRIVATE_DIR_CONFLICT' },
    { task: { ...noteConfig, name: '字符串布尔', targetDir: `${base}/note_strbool`, includePrivateNotes: 'false' }, status: 400, code: 'TASK_INVALID_PARAM' },
    { task: { name: '同类型冲突相册', taskType: 'gallery', targetDir: `${base}/小米云相册`, selectedAlbumIds: ['1'] }, status: 409, code: 'TASK_DIR_CONFLICT' },
    { task: { name: '非空目录新建', taskType: 'gallery', targetDir: `${base}/我的照片`, selectedAlbumIds: ['1'] }, status: 409, code: 'TASK_DIR_NOT_EMPTY' },
  ];
  for (const { task, status, code } of rejected) {
    const result = await save(task);
    assert.equal(result.status, status);
    assert.equal(result.body.errorCode, code);
  }

  // A running note task without private notes accepts a harmless name edit,
  // but malformed private flags must still return 400 rather than TASK_RUNNING.
  runningDemoTask(router, publicNote.id);
  const rename = await save({ ...publicNote, name: '笔记运行中改名' });
  assert.equal(rename.status, 200);
  assert.equal(rename.body.task?.runtimeState, 'running');
  const invalid = await save({ ...publicNote, includePrivateNotes: 'false' });
  assert.equal(invalid.status, 400);
  assert.equal(invalid.body.errorCode, 'TASK_INVALID_PARAM');
});

test('MiCloudBackup demo validates running-task scope sets and private-folder input', async () => {
  const router = new DemoBackendRouter();
  const base = MICLOUD_DEMO_ROOT;
  const save = (payload: Record<string, unknown>) => saveMiCloudDemoTask(router, payload);
  const scenarios = [
    {
      config: { taskType: 'drive', name: '运行云盘', targetDir: `${base}/scope-drive`,
        driveScope: 'selected', selectedDriveFolderIds: ['folder1', 'folder2'], includeDriveRootFiles: false },
      reordered: { selectedDriveFolderIds: ['folder2', 'folder1', 'folder2'] },
      changed: [{ selectedDriveFolderIds: ['folder1'] }],
    },
    {
      config: { taskType: 'recorder', name: '运行录音', targetDir: `${base}/scope-rec`,
        selectedCategories: ['recorder', 'fm'] },
      reordered: { selectedCategories: ['fm', 'recorder'] },
      changed: [{ selectedCategories: ['recorder'] }, { dirPreset: 'category_flat' }],
    },
    {
      config: { taskType: 'gallery', name: '运行相册', targetDir: `${base}/scope-gallery`,
        selectedAlbumIds: ['1', '2'], selectedSharedAlbumIds: ['shared1', 'shared2'] },
      reordered: { selectedAlbumIds: ['2', '1'], selectedSharedAlbumIds: ['shared2', 'shared1'] },
      changed: [{ selectedSharedAlbumIds: ['shared1'] }, { dirPreset: 'album_ym' }, { mediaFilter: 'image' }],
    },
  ];
  for (const { config, reordered, changed } of scenarios) {
    const created = await save(config);
    assert.equal(created.status, 200);
    const id = created.body.task!.id;
    runningDemoTask(router, id);
    const unchanged = await save({ ...config, id, ...reordered });
    assert.equal(unchanged.status, 200);
    assert.equal(unchanged.body.task?.runtimeState, 'running');
    for (const patch of changed) {
      const result = await save({ ...config, id, ...patch });
      assert.equal(result.status, 409);
      assert.equal(result.body.errorCode, 'TASK_RUNNING');
    }
    // The omitted preset meant the default on creation. Explicitly sending
    // that default when editing must remain allowed (and vice versa).
    if (config.taskType === 'recorder' || config.taskType === 'gallery') {
      const defPreset = config.taskType === 'recorder' ? 'category_ym' : 'album_flat';
      const explicit = await save({ ...config, id, dirPreset: defPreset });
      assert.equal(explicit.status, 200);
      assert.equal(explicit.body.task?.runtimeState, 'running');
      assert.equal((await save({ ...config, id })).status, 200);
      if (config.taskType === 'gallery') {
        const noAlbums = await save({ ...config, id, selectedAlbumIds: undefined, selectedSharedAlbumIds: undefined });
        assert.equal(noAlbums.status, 400);
        assert.equal(noAlbums.body.errorCode, 'TASK_NO_ALBUMS');
      } else {
        // Missing categories default to all, rather than to the old subset.
        const allCategories = await save({ ...config, id, selectedCategories: undefined });
        assert.equal(allCategories.status, 409);
        assert.equal(allCategories.body.errorCode, 'TASK_RUNNING');
      }
    }
  }

  for (const taskType of ['gallery', 'note']) {
    const config = {
      name: `运行私密-${taskType}`, taskType, targetDir: `${base}/scope-private-${taskType}`,
      ...(taskType === 'gallery' ? {
        selectedAlbumIds: ['1'], includePrivateAlbum: true, privateAlbumConfirmed: true,
      } : {
        includePrivateNotes: true, privateNotesConfirmed: true,
      }),
      privateFolderName: '私密备份',
    };
    const created = await save(config);
    assert.equal(created.status, 200);
    const id = created.body.task!.id;
    runningDemoTask(router, id);
    const sameEffectiveParent = await save({ ...config, id, privateParentPath: `${config.targetDir}/` });
    assert.equal(sameEffectiveParent.status, 200);
    assert.equal(sameEffectiveParent.body.task?.runtimeState, 'running');
    const invalid = await save({ ...config, id, privateFolderName: undefined });
    assert.equal(invalid.status, 400);
    assert.equal(invalid.body.errorCode, 'PRIVATE_FOLDER_INVALID');
    const changed = await save({ ...config, id, privateFolderName: '新私密备份' });
    assert.equal(changed.status, 409);
    assert.equal(changed.body.errorCode, 'TASK_RUNNING');
  }
});

test('MiCloudBackup demo requires targetDir for every new and existing task', async () => {
  const router = new DemoBackendRouter();
  const save = (payload: Record<string, unknown>) => saveMiCloudDemoTask(router, payload);
  for (const taskType of ['gallery', 'recorder', 'drive', 'note', 'contact', 'sms', 'calllog']) {
    const config = {
      taskType,
      name: `目录必填-${taskType}`,
      selectedAlbumIds: ['1'],
    };
    const targetDir = `${MICLOUD_DEMO_ROOT}/required-${taskType}`;
    for (const missing of [undefined, '', ' \t ']) {
      const rejected = await save({ ...config, targetDir: missing });
      assert.equal(rejected.status, 400);
      assert.equal(rejected.body.errorCode, 'TASK_INVALID_TARGET');
    }

    const created = await save({ ...config, targetDir: `  ${targetDir}  ` });
    assert.equal(created.status, 200);
    assert.equal(created.body.task?.targetDir, targetDir);
    const id = created.body.task!.id;
    const task = runningDemoTask(router, id);
    for (const state of ['idle', 'running']) {
      task.runtimeState = state;
      for (const missing of [undefined, '', ' \t ']) {
        const rejected = await save({ ...config, id, targetDir: missing });
        assert.equal(rejected.status, 400);
        assert.equal(rejected.body.errorCode, 'TASK_INVALID_TARGET');
        // Check the public state, not just the stale task object used to inject activity.
        const response = await router.handleFetch('/demo/micloudbackup/api/state');
        const snapshot = await response.json() as { tasks: Array<{ id: string; targetDir: string; runtimeState: string }> };
        const current = snapshot.tasks.find((t) => t.id === id);
        assert.equal(current?.targetDir, targetDir);
        assert.equal(current?.runtimeState, state);
      }
    }
  }
});

