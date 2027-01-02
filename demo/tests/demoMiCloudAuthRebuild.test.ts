import assert from 'node:assert/strict';
import test from 'node:test';
import { DemoBackendRouter } from '../src/mocks/router.ts';

test('MiCloudBackup password CAPTCHA supports manual refresh and rejects stale or expired challenges', async () => {
  const router = new DemoBackendRouter();
  // This map contains only local, generated demo challenges. No real Xiaomi
  // account or external CAPTCHA is involved in the regression.
  const mock = router.plugins.micloudbackup as unknown as {
    passwordFlows: Map<string, { code: string; updatedAt: number }>;
  };
  const credentials = { account: 'synthetic-demo', password: 'demo-only' };
  const submit = async (path: string, body: Record<string, unknown>) => {
    const response = await router.handleFetch(`/demo/micloudbackup/api/accounts/login-password/${path}`, {
      method: 'POST',
      bodyText: JSON.stringify(body),
    });
    return {
      status: response.status,
      data: await response.json() as {
        status?: string; flowId?: string; captchaDataUrl?: string; errorCode?: string;
        account?: { accountId: string };
      },
    };
  };
  const first = await submit('start', credentials);
  assert.equal(first.status, 200);
  assert.equal(first.data.status, 'captcha_required');
  assert.ok(first.data.flowId);
  assert.match(first.data.captchaDataUrl || '', /^data:image\/svg\+xml;base64,/);
  const flowId = first.data.flowId!;
  const oldCode = mock.passwordFlows.get(flowId)!.code;
  const refreshed = await submit('captcha-refresh', { flowId });
  assert.equal(refreshed.status, 200);
  assert.equal(refreshed.data.flowId, flowId);
  assert.notEqual(refreshed.data.captchaDataUrl, first.data.captchaDataUrl);
  assert.notEqual(mock.passwordFlows.get(flowId)!.code, oldCode);

  const stale = await submit('start', { ...credentials, flowId, captchaCode: oldCode });
  assert.equal(stale.status, 200);
  assert.equal(stale.data.status, 'captcha_required');
  assert.equal(stale.data.account, undefined);
  const currentCode = mock.passwordFlows.get(flowId)!.code;
  const done = await submit('start', { ...credentials, flowId, captchaCode: currentCode });
  assert.equal(done.status, 200);
  assert.equal(done.data.status, 'completed');
  assert.ok(done.data.account?.accountId);
  assert.equal((await submit('captcha-refresh', { flowId })).data.errorCode, 'LOGIN_FLOW_NOT_FOUND');

  const second = await submit('start', credentials);
  const expiredId = second.data.flowId!;
  mock.passwordFlows.get(expiredId)!.updatedAt -= 601000;
  const expired = await submit('captcha-refresh', { flowId: expiredId });
  assert.equal(expired.status, 404);
  assert.equal(expired.data.errorCode, 'LOGIN_FLOW_NOT_FOUND');
  assert.equal((await submit('start', { ...credentials, flowId: expiredId })).status, 404);
  const restarted = await submit('start', credentials);
  assert.equal(restarted.status, 200);
  assert.equal(restarted.data.status, 'captcha_required');
  assert.notEqual(restarted.data.flowId, expiredId);
});

test('MiCloudBackup demo supports configurable runHistoryLimit with immediate pruning', async () => {
  const router = new DemoBackendRouter();
  const stateRes = await (await router.handleFetch('/demo/micloudbackup/api/state')).json() as {
    ok: boolean;
    runHistoryLimit: number;
    recentRuns: Array<{ runId: string }>;
  };
  assert.equal(stateRes.ok, true);
  assert.equal(stateRes.runHistoryLimit, 30);

  const badRes = await router.handleFetch('/demo/micloudbackup/api/runs/settings', {
    method: 'POST',
    bodyText: JSON.stringify({ limit: 42 }),
  });
  assert.equal(badRes.status, 400);
  const badBody = await badRes.json() as { errorCode?: string };
  assert.equal(badBody.errorCode, 'INVALID_RUN_HISTORY_LIMIT');

  const set50Res = await router.handleFetch('/demo/micloudbackup/api/runs/settings', {
    method: 'POST',
    bodyText: JSON.stringify({ limit: 50 }),
  });
  assert.equal(set50Res.status, 200);
  const set50Body = await set50Res.json() as { ok: boolean; runHistoryLimit: number; deletedCount: number };
  assert.equal(set50Body.runHistoryLimit, 50);
  assert.equal(set50Body.deletedCount, 0);

  for (let i = 0; i < 40; i += 1) {
    const runRes = await router.handleFetch('/demo/micloudbackup/api/tasks/run', {
      method: 'POST',
      bodyText: JSON.stringify({ taskId: 'task_demo_1' }),
    });
    assert.equal(runRes.status, 200);
  }
  const beforePrune = await (await router.handleFetch('/demo/micloudbackup/api/state')).json() as {
    recentRuns: Array<{ runId: string }>;
  };
  assert.equal(beforePrune.recentRuns.length, 42);

  const set30Res = await router.handleFetch('/demo/micloudbackup/api/runs/settings', {
    method: 'POST',
    bodyText: JSON.stringify({ limit: 30 }),
  });
  assert.equal(set30Res.status, 200);
  const set30Body = await set30Res.json() as {
    ok: boolean;
    runHistoryLimit: number;
    deletedCount: number;
    recentRuns: Array<{ runId: string }>;
  };
  assert.equal(set30Body.runHistoryLimit, 30);
  assert.equal(set30Body.deletedCount, 12);
  assert.equal(set30Body.recentRuns.length, 30);

  // Increasing back to 100 does not backfill pruned runs
  const set100Body = await (await router.handleFetch('/demo/micloudbackup/api/runs/settings', {
    method: 'POST',
    bodyText: JSON.stringify({ limit: 100 }),
  })).json() as { ok: boolean; runHistoryLimit: number; deletedCount: number; recentRuns: Array<{ runId: string }> };
  assert.equal(set100Body.runHistoryLimit, 100);
  assert.equal(set100Body.deletedCount, 0);
  assert.equal(set100Body.recentRuns.length, 30);

  const tasksOnly = await (await router.handleFetch('/demo/micloudbackup/api/tasks')).json() as Record<string, unknown>;
  assert.equal(tasksOnly.ok, true);
  assert.ok(Array.isArray(tasksOnly.tasks));
  assert.ok('queue' in tasksOnly && 'defaultDataRoot' in tasksOnly);
  assert.equal('accounts' in tasksOnly, false);
  assert.equal('recentRuns' in tasksOnly, false);

  const accountsOnly = await (await router.handleFetch('/demo/micloudbackup/api/accounts')).json() as Record<string, unknown>;
  assert.equal(accountsOnly.ok, true);
  assert.ok(Array.isArray(accountsOnly.accounts));
  assert.equal('tasks' in accountsOnly, false);
  assert.equal('recentRuns' in accountsOnly, false);

  const runsOnly = await (await router.handleFetch('/demo/micloudbackup/api/runs')).json() as Record<string, unknown>;
  assert.equal(runsOnly.ok, true);
  assert.equal(runsOnly.runHistoryLimit, 100);
  assert.ok(Array.isArray(runsOnly.runs));
  assert.equal((runsOnly.runs as unknown[]).length, 30);
  const readRuns = async (query: string) => (await (await router.handleFetch(`/demo/micloudbackup/api/runs${query}`)).json()) as { runs: Array<{ taskId: string }>; runHistoryLimit: number };
  const filtered = await readRuns('?taskId=task_demo_1&limit=2');
  assert.equal(filtered.runs.length, 2);
  assert.ok(filtered.runs.every((r) => r.taskId === 'task_demo_1'));
  assert.equal(filtered.runHistoryLimit, 100);
  assert.equal((await readRuns('?taskId=no-such-task')).runs.length, 0);
  assert.equal((await readRuns('?limit=-1')).runs.length, 1);
  assert.equal((await readRuns('?limit=bad')).runs.length, 30);
});

test('MiCloudBackup demo supports 2FA device_push polling, channel switching, verify, and cancel', async () => {
  const router = new DemoBackendRouter();
  const mock = router.plugins.micloudbackup as unknown as {
    passwordFlows: Map<string, { code: string; cooldowns?: Record<string, number> }>;
  };
  const post = async (path: string, body: Record<string, unknown>) => {
    const resp = await router.handleFetch(`/demo/micloudbackup/api/accounts/login-password/${path}`, {
      method: 'POST',
      bodyText: JSON.stringify(body),
    });
    return { status: resp.status, data: await resp.json() as Record<string, unknown> };
  };

  // Flow 1: multi-channel defers send until user confirms, then device_push completes on second poll
  const creds = { account: 'demo-2fa@example.invalid', password: 'pw' };
  const cap = await post('start', creds);
  const fid1 = String(cap.data.flowId);
  const twofa1 = await post('start', { ...creds, flowId: fid1, captchaCode: mock.passwordFlows.get(fid1)!.code });
  assert.equal(twofa1.status, 200);
  assert.equal(twofa1.data.status, 'twofa_required');
  assert.equal(twofa1.data.channel, 'device_push');
  assert.equal(twofa1.data.challengeSent, false);
  assert.equal(Array.isArray(twofa1.data.availableChannels), true);
  const poll = async (id: string) => (await router.handleFetch(`/demo/micloudbackup/api/accounts/login-password/twofa-status?flowId=${id}`)).json();
  assert.equal((await poll(fid1)).status, 'idle');
  assert.equal((await poll(fid1)).account, null);
  const triggeredPush = await post('twofa-select', { flowId: fid1, channel: 'device_push' });
  assert.equal(triggeredPush.status, 200);
  assert.equal(triggeredPush.data.challengeSent, true);
  const poll1 = await (await router.handleFetch(`/demo/micloudbackup/api/accounts/login-password/twofa-status?flowId=${fid1}`)).json() as Record<string, unknown>;
  assert.equal(poll1.status, 'waiting');
  const poll2 = await (await router.handleFetch(`/demo/micloudbackup/api/accounts/login-password/twofa-status?flowId=${fid1}`)).json() as Record<string, unknown>;
  assert.equal(poll2.status, 'completed');
  assert.ok(poll2.account);

  // Flow 2: switch to phone, verify before send rejected, wrong code fails cleanly, right code succeeds
  const cap2 = await post('start', creds);
  const fid2 = String(cap2.data.flowId);
  await post('start', { ...creds, flowId: fid2, captchaCode: mock.passwordFlows.get(fid2)!.code });
  const unsent = await post('verify', { flowId: fid2, code: '123456' });
  assert.equal(unsent.status, 400);
  assert.equal(unsent.data.errorCode, 'LOGIN_INVALID_INPUT');
  // A synthetic SMS send refusal before any confirmed ticket is still an error.
  mock.passwordFlows.get(fid2)!.cooldowns = { phone: Date.now() + 30_000 };
  const firstDenied = await post('twofa-select', { flowId: fid2, channel: 'phone' });
  assert.equal(firstDenied.status, 429);
  assert.equal((await post('verify', { flowId: fid2, code: '123456' })).status, 400);
  mock.passwordFlows.get(fid2)!.cooldowns!.phone = Date.now() - 1;
  const switched = await post('twofa-select', { flowId: fid2, channel: 'phone' });
  assert.equal(switched.status, 200);
  assert.equal(switched.data.channel, 'phone');
  assert.equal(switched.data.challengeSent, true);
  assert.ok(Number(switched.data.resendCooldownSec) > 0);
  // A resend of the same live challenge is a no-op during its cooldown.
  const phoneCooldown = mock.passwordFlows.get(fid2)!.cooldowns!.phone;
  const resend = await post('twofa-select', { flowId: fid2, channel: 'phone' });
  assert.equal(resend.status, 200);
  assert.equal(resend.data.challengeSent, true);
  assert.equal(mock.passwordFlows.get(fid2)!.cooldowns!.phone, phoneCooldown);
  // Explicit refusal to send to email must leave the prior SMS available.
  mock.passwordFlows.get(fid2)!.cooldowns!.email = Date.now() + 30_000;
  const deniedSwitch = await post('twofa-select', { flowId: fid2, channel: 'email' });
  assert.equal(deniedSwitch.status, 200);
  assert.equal(deniedSwitch.data.channel, 'phone');
  assert.equal(deniedSwitch.data.challengeSent, true);
  assert.ok(deniedSwitch.data.sendError);
  const wrongAfterDenial = await post('verify', { flowId: fid2, code: '000000' });
  assert.equal(wrongAfterDenial.data.errorCode, 'LOGIN_2FA_WRONG');
  assert.equal(mock.passwordFlows.get(fid2)!.cooldowns!.phone, phoneCooldown);

  // An actual successful switch replaces the active ticket. Trying to switch
  // back in the earlier cooldown retains email, not the old SMS.
  mock.passwordFlows.get(fid2)!.cooldowns!.email = Date.now() - 1;
  assert.equal((await post('twofa-select', { flowId: fid2, channel: 'email' })).data.channel, 'email');
  const stillCooling = await post('twofa-select', { flowId: fid2, channel: 'phone' });
  assert.equal(stillCooling.status, 200);
  assert.equal(stillCooling.data.channel, 'email');
  assert.equal(stillCooling.data.challengeSent, true);
  assert.ok(stillCooling.data.sendError);
  mock.passwordFlows.get(fid2)!.cooldowns!.phone = Date.now() - 1;
  const freshPhone = await post('twofa-select', { flowId: fid2, channel: 'phone' });
  assert.equal(freshPhone.status, 200);
  assert.equal(freshPhone.data.challengeSent, true);
  assert.ok(Number(freshPhone.data.resendCooldownSec) > 0);
  assert.equal((await poll(fid2)).status, 'idle');
  const wrong = await post('verify', { flowId: fid2, code: '000000' });
  assert.equal(wrong.status, 400);
  assert.equal(wrong.data.errorCode, 'LOGIN_2FA_WRONG');
  const done = await post('verify', { flowId: fid2, code: '123456' });
  assert.equal(done.status, 200);
  assert.equal(done.data.status, 'completed');

  // A synthetic chained fixture asks for another factor only after the first
  // succeeds. Both code and push paths require an explicit second send.
  for (const first of ['phone', 'device_push']) {
    const chain = { ...creds, account: 'demo-2fa-chain@example.invalid' };
    const fid = String((await post('start', chain)).data.flowId);
    await post('start', { ...chain, flowId: fid, captchaCode: mock.passwordFlows.get(fid)!.code });
    await post('twofa-select', { flowId: fid, channel: first });
    let next;
    if (first === 'device_push') {
      assert.equal((await poll(fid)).status, 'waiting');
      const result = await poll(fid);
      assert.equal(result.status, 'twofa_required');
      assert.equal(result.account, null);
      assert.equal(result.error, null);
      // Repeated status reads retain the same complete response shape while
      // the second factor is still waiting for an explicit send.
      const repeated = await poll(fid);
      assert.equal(repeated.status, 'twofa_required');
      assert.equal(repeated.account, null);
      assert.equal(repeated.error, null);
      next = result.challenge;
    } else {
      next = (await post('verify', { flowId: fid, code: '123456' })).data;
    }
    assert.equal(next.flowId, fid);
    assert.equal(next.status, 'twofa_required');
    assert.equal(next.challengeSent, false);
    assert.deepEqual(next.availableChannels.map((c: { channel: string }) => c.channel), ['email']);
    assert.equal((await post('verify', { flowId: fid, code: '123456' })).status, 400);
    assert.equal((await post('twofa-select', { flowId: fid, channel: 'phone' })).status, 400);
    assert.equal((await post('twofa-select', { flowId: fid, channel: 'email' })).data.challengeSent, true);
    assert.equal((await post('verify', { flowId: fid, code: '123456' })).data.status, 'completed');
  }

  // Flow 3: cancel removes flow
  const cap3 = await post('start', creds);
  const fid3 = String(cap3.data.flowId);
  await post('start', { ...creds, flowId: fid3, captchaCode: mock.passwordFlows.get(fid3)!.code });
  const cancelled = await post('cancel', { flowId: fid3 });
  assert.equal(cancelled.status, 200);
  const afterCancel = await router.handleFetch(`/demo/micloudbackup/api/accounts/login-password/twofa-status?flowId=${fid3}`);
  assert.equal(afterCancel.status, 404);
});

test('MiCloudBackup rebuild immediately creates a queued task, reports progress, and preserves conflict choices', async () => {
  const router = new DemoBackendRouter();
  const base = '/demo/micloudbackup/api/';
  const task = {
    accountId: 'mi_demo_main', name: '原位重建', taskType: 'gallery', selectedAlbumIds: ['1'],
    targetDir: '/nas/pool0/u10001/data/原位重建演示目录', enabled: true, schedule: '1h',
  };
  const post = (path: string, body: unknown) => router.handleFetch(base + path, {
    method: 'POST', bodyText: JSON.stringify(body),
  });
  const state = async () => (await router.handleFetch(base + 'tasks')).json();
  const failed = async (id: string) => (await router.handleFetch(base + 'tasks/failed?taskId=' + id)).json();
  const initialCount = (await state()).tasks.length;
  const ordinary = await post('tasks/save', { ...task, allowRebuild: true });
  assert.equal(ordinary.status, 409);
  assert.equal((await ordinary.json()).errorCode, 'TASK_DIR_NOT_EMPTY');

  const started = await post('tasks/rebuild/start', task);
  assert.equal(started.status, 200);
  const { taskId, mode, queued, task: created } = await started.json();
  assert.equal(mode, 'rebuild_sync');
  assert.equal(queued, true);
  assert.equal(created.rebuildPending, true);
  assert.equal(created.runtimeState, 'queued');
  assert.equal(created.enabled, true);
  assert.equal(created.schedule, '1h');
  assert.equal((await post('tasks/save', { ...task, name: '目录冲突', targetDir: task.targetDir + '/新目录' })).status, 409);
  assert.equal((await post('tasks/rebuild/start', task)).status, 409);

  const first = await state();
  assert.equal(first.tasks.length, initialCount + 1);
  assert.equal(first.queue.activeTaskId, taskId);
  const running = first.tasks.find((item: { id: string }) => item.id === taskId);
  assert.equal(running.runtimeState, 'running');
  assert.ok(running.progress.processed > 0);
  const localOnlyProgress = (await state()).tasks.find((item: { id: string }) => item.id === taskId).progress;
  assert.equal(localOnlyProgress.phase, 'local_only');
  assert.equal(localOnlyProgress.percent, null);
  const finished = (await state()).tasks.find((item: { id: string }) => item.id === taskId);
  assert.equal(finished.rebuildPending, false);
  assert.equal(finished.syncedCount, 2);
  assert.equal(finished.failedCount, 3);
  assert.equal(finished.lastRunStatus, 'partial');

  const rows = (await failed(taskId)).items as Array<{ itemId: string; errorCode: string; isRebuildConflict?: boolean }>;
  assert.ok(rows.every(row => row.isRebuildConflict));
  assert.deepEqual(rows.map(item => item.errorCode), ['REBUILD_CONFLICT', 'REBUILD_UNKNOWN_DIGEST', 'REBUILD_TYPE_CONFLICT']);
  const runs = (await (await router.handleFetch(base + 'runs?taskId=' + taskId)).json()).runs;
  const run = runs.find((item: { triggerType: string }) => item.triggerType === 'rebuild');
  assert.ok(run.localOnlyReportPath.startsWith(task.targetDir + '/_history/rebuild-local-only-'));
  const reportUrl = base + 'tasks/rebuild-report?taskId=' + taskId + '&runId=' + run.runId;
  const report = await router.handleFetch(reportUrl);
  assert.match(report.headers.get('Content-Disposition') ?? '', /^attachment;/);
  assert.equal(await report.text(), task.targetDir + '/演示目录/本地独有.txt\n');
  assert.equal((await router.handleFetch(base + 'tasks/rebuild-report?taskId=task_demo_1&runId=' + run.runId)).status, 404);
  const hasReportNotice = async () => (await (await router.handleFetch('/api/notifications')).json())
    .notifications.some((item: { detail?: string }) => item.detail?.includes(run.localOnlyReportPath));
  assert.ok(await hasReportNotice());

  // A later successful run does not erase older conflicts or count them as new failures.
  assert.equal((await post('tasks/run', { taskId })).status, 200);
  const latest = (await (await router.handleFetch(base + 'runs?taskId=' + taskId)).json()).runs[0];
  assert.equal(latest.status, 'succeeded');
  assert.equal(latest.failedCount, 0);
  const pending = (await state()).tasks.find((item: { id: string }) => item.id === taskId);
  assert.equal(pending.failedCount, rows.length);
  assert.equal(pending.lastRunStatus, latest.status);

  // Choosing cloud for an item with no reliable digest must not remove it;
  // default + per-item override supports mixed decisions.
  assert.equal((await post('tasks/resolve-conflicts', { taskId, defaultAction: 'keep_cloud' })).status, 400);
  assert.equal((await post('tasks/retry-failed', { taskId })).status, 200);
  assert.equal((await (await post('tasks/clear-failed', { taskId })).json()).cleared, 0);
  assert.equal((await failed(taskId)).items.length, 3);
  const resolve = await post('tasks/resolve-conflicts', { taskId, defaultAction: 'keep_local',
    actions: [{ itemId: rows[0].itemId, action: 'keep_both' }] });
  assert.equal(resolve.status, 200);
  assert.equal((await resolve.json()).mode, 'resolve_conflicts');
  const duplicate = await (await post('tasks/resolve-conflicts', { taskId, defaultAction: 'keep_local' })).json();
  assert.equal(duplicate.queued, false);
  assert.equal(duplicate.alreadyQueued, true);
  for (let i = 0; i < 3; i++) await state();
  assert.equal((await failed(taskId)).items.length, 0);
  assert.equal((await post('tasks/run', { taskId })).status, 200);
  assert.equal((await failed(taskId)).items.length, 0);
  await post('tasks/delete', { taskId });
  assert.equal(await hasReportNotice(), false);
  assert.equal((await router.handleFetch(reportUrl)).status, 404);
  const recent = (await (await router.handleFetch(base + 'state')).json()).recentRuns;
  assert.ok(recent.length > 0);
  assert.ok(recent.every((item: { taskId: string }) => item.taskId !== taskId));
});

test('MiCloudBackup deleting an account clears rebuild and verification records even when retaining tasks', async () => {
  for (const deleteTasks of [true, false]) {
    const router = new DemoBackendRouter();
    const base = '/demo/micloudbackup/api/';
    const post = (path: string, body: unknown) => router.handleFetch(base + path, { method: 'POST', bodyText: JSON.stringify(body) });
    const { taskId } = await (await post('tasks/rebuild/start', {
      accountId: 'mi_demo_main', name: '重建', taskType: 'drive', driveScope: 'all',
      targetDir: '/nas/pool0/u10001/data/原位重建演示目录',
    })).json();
    for (let i = 0; i < 3; i++) await router.handleFetch(base + 'tasks');
    const state = async () => (await (await router.handleFetch(base + 'state')).json());
    const run = (await state()).recentRuns.find((item: { taskId: string }) => item.taskId === taskId);
    const reportUrl = base + 'tasks/rebuild-report?taskId=' + taskId + '&runId=' + run.runId;
    assert.equal((await router.handleFetch(reportUrl)).status, 200);
    assert.equal((await post('tasks/verify', { taskId })).status, 200);
    const verifyUrl = base + 'tasks/verify-report?taskId=' + taskId;
    assert.ok((await (await router.handleFetch(verifyUrl)).json()).report);
    assert.equal((await post('accounts/delete', { accountId: 'mi_demo_main', deleteTasks })).status, 200);
    const after = await state();
    assert.equal(after.recentRuns.length, 0);
    assert.equal((await router.handleFetch(reportUrl)).status, 404);
    assert.equal((await (await router.handleFetch(verifyUrl)).json()).report, null);
    const task = after.tasks.find((item: { id: string }) => item.id === taskId);
    if (deleteTasks) {
      assert.equal(task, undefined);
    } else {
      assert.equal(task.enabled, false);
      assert.equal(task.syncedCount, 0);
      assert.equal(task.failedCount, 0);
      assert.equal(task.lastVerifySummary, null);
      assert.deepEqual((await (await router.handleFetch(base + 'tasks/failed?taskId=' + taskId)).json()).items, []);
    }
  }
});

test('MiCloudBackup cancelled rebuild remains a reserved task and ordinary Run can resume it', async () => {
  const router = new DemoBackendRouter();
  const base = '/demo/micloudbackup/api/';
  const post = (path: string, body: unknown) => router.handleFetch(base + path, { method: 'POST', bodyText: JSON.stringify(body) });
  const task = { accountId: 'mi_demo_main', name: '重建', taskType: 'drive',
    targetDir: '/nas/pool0/u10001/data/原位重建演示目录', driveScope: 'all' };
  const { taskId } = await (await post('tasks/rebuild/start', task)).json();
  await router.handleFetch(base + 'tasks');
  assert.equal((await post('tasks/stop', { taskId })).status, 200);
  const stopped = (await (await router.handleFetch(base + 'tasks')).json()).tasks.find((item: { id: string }) => item.id === taskId);
  assert.equal(stopped.runtimeState, 'idle');
  assert.equal(stopped.rebuildPending, true);
  assert.equal((await post('tasks/rebuild/start', task)).status, 409);
  for (const change of [
    { targetDir: '/nas/pool0/u10001/data/其他空目录' },
    { driveSyncMode: 'append_only' },
  ]) {
    const rejected = await post('tasks/save', { ...task, ...change, id: taskId });
    assert.equal(rejected.status, 409);
    assert.equal((await rejected.json()).errorCode, 'REBUILD_PENDING');
  }
  const renamed = await post('tasks/save', { ...task, id: taskId, name: '重命名任务' });
  assert.equal(renamed.status, 200);
  assert.equal((await renamed.json()).task.rebuildPending, true);
  assert.equal((await (await post('tasks/run', { taskId })).json()).mode, 'rebuild_sync');
  for (let i = 0; i < 3; i++) await router.handleFetch(base + 'tasks');
  const complete = (await (await router.handleFetch(base + 'tasks')).json()).tasks.find((item: { id: string }) => item.id === taskId);
  assert.equal(complete.rebuildPending, false);
});

test('MiCloudBackup structured and private-root rebuilds preserve ordinary directory checks and report both roots', async () => {
  const router = new DemoBackendRouter();
  const base = '/demo/micloudbackup/api/';
  const post = (path: string, body: unknown) => router.handleFetch(base + path, { method: 'POST', bodyText: JSON.stringify(body) });
  const parent = '/nas/pool0/u10001/data';
  const config = { accountId: 'mi_demo_main', name: '已有笔记', targetDir: parent + '/新的笔记',
    taskType: 'note', includePrivateNotes: true, privateNotesConfirmed: true,
    privateFolderName: '原位重建演示目录', privateParentPath: parent, privateHideDot: false };
  const normal = await post('tasks/save', config);
  assert.equal((await normal.json()).errorCode, 'TASK_DIR_NOT_EMPTY');
  assert.equal((await post('tasks/rebuild/start', { ...config, privateNotesConfirmed: false })).status, 400);
  assert.equal((await post('tasks/rebuild/start', { ...config, includePrivateNotes: false })).status, 409);
  const { taskId, privateEffectivePath } = await (await post('tasks/rebuild/start', config)).json();
  assert.ok(taskId);
  for (let i = 0; i < 3; i++) await router.handleFetch(base + 'tasks');
  const runs = (await (await router.handleFetch(base + 'runs?taskId=' + taskId)).json()).runs;
  const report = await router.handleFetch(base + 'tasks/rebuild-report?taskId=' + taskId + '&runId=' + runs[0].runId);
  assert.deepEqual((await report.text()).trimEnd().split('\n'), [config.targetDir + '/演示目录/本地独有.txt', privateEffectivePath + '/演示目录/本地独有.txt']);
  await post('tasks/delete', { taskId });
  for (const taskType of ['contact', 'sms', 'calllog', 'recorder']) {
    const next = await post('tasks/rebuild/start', { name: '已有记录', taskType, accountId: 'mi_demo_main',
      targetDir: parent + '/原位重建演示目录' });
    assert.equal(next.status, 200, taskType);
    const { taskId: id } = await next.json();
    await post('tasks/delete', { taskId: id });
  }
});

test('MiCloudBackup rebuild with no local-only items generates no report', async () => {
  const router = new DemoBackendRouter();
  const { MiCloudBackupMock } = await import('../src/mocks/micloudBackupMock');
  router.plugins.micloudbackup = new MiCloudBackupMock(undefined, [{ relPath: '一致.txt', status: 'identical' }]);
  const base = '/demo/micloudbackup/api/';
  const result = await router.handleFetch(base + 'tasks/rebuild/start', { method: 'POST', bodyText: JSON.stringify({
    accountId: 'mi_demo_main', name: '仅一致文件', taskType: 'drive', targetDir: '/nas/pool0/u10001/data/原位重建演示目录',
  }) });
  const { taskId } = await result.json();
  for (let i = 0; i < 3; i++) await router.handleFetch(base + 'tasks');
  const runs = (await (await router.handleFetch(base + 'runs?taskId=' + taskId)).json()).runs;
  assert.equal(runs[0].localOnlyReportPath, null);
  assert.equal((await router.handleFetch(base + 'tasks/rebuild-report?taskId=' + taskId + '&runId=' + runs[0].runId)).status, 404);
});


test('MiCloudBackup failure pages expose all conflict IDs and allow a default plus an exception on the last page', async () => {
  const router = new DemoBackendRouter();
  const { MiCloudBackupMock } = await import('../src/mocks/micloudBackupMock');
  router.plugins.micloudbackup = new MiCloudBackupMock(undefined, Array.from({ length: 201 }, (_, i) => ({
    relPath: `示例/文件-${i}.txt`, status: 'different', allowedDecisions: ['keep_cloud', 'keep_local', 'keep_both'],
  })));
  const base = '/demo/micloudbackup/api/';
  const result = await router.handleFetch(base + 'tasks/rebuild/start', { method: 'POST', bodyText: JSON.stringify({
    accountId: 'mi_demo_main', name: '多页冲突', taskType: 'drive', targetDir: '/nas/pool0/u10001/data/原位重建演示目录',
  }) });
  const { taskId } = await result.json();
  for (let i = 0; i < 3; i++) await router.handleFetch(base + 'tasks');
  const url = base + 'tasks/failed?taskId=' + taskId;
  const first = await (await router.handleFetch(url)).json();
  const last = await (await router.handleFetch(url + '&offset=' + first.nextOffset)).json();
  assert.deepEqual([first.offset, first.nextOffset, first.items.length, first.conflictCount], [0, 200, 200, 201]);
  assert.deepEqual([last.offset, last.nextOffset, last.items.length, last.conflictCount], [200, null, 1, 201]);
  assert.equal(new Set([...first.items, ...last.items].map((item: { itemId: string }) => item.itemId)).size, 201);
  assert.equal((await router.handleFetch(url + '&offset=-1')).status, 400);
  const resolved = await router.handleFetch(base + 'tasks/resolve-conflicts', {
    method: 'POST', bodyText: JSON.stringify({ taskId, defaultAction: 'keep_local', actions: [{ itemId: last.items[0].itemId, action: 'keep_both' }] }),
  });
  assert.equal(resolved.status, 200);
  for (let i = 0; i < 3; i++) await router.handleFetch(base + 'tasks');
  const run = (await (await router.handleFetch(base + 'runs?taskId=' + taskId)).json()).runs[0];
  assert.equal(run.downloadedCount, 1);
  assert.equal(run.skippedCount, 200);
  assert.equal((await (await router.handleFetch(url)).json()).conflictCount, 0);
});

test('MiCloudBackup clear-failed clears ordinary failed items while preserving historical run summary', async () => {
  const router = new DemoBackendRouter();
  const base = '/demo/micloudbackup/api/';
  const beforeState = await (await router.handleFetch(base + 'state')).json();
  const beforeTask1 = beforeState.tasks.find((t: { id: string }) => t.id === 'task_demo_1');
  assert.ok(beforeTask1);
  const originalLastRunStatus = beforeTask1.lastRunStatus;
  const originalLastRunMessage = beforeTask1.lastRunMessage;

  const beforeFailed = await (await router.handleFetch(base + 'tasks/failed?taskId=task_demo_1')).json();
  assert.equal(beforeFailed.items.length, 1);
  assert.equal(beforeFailed.items[0].errorCode, 'BLOCK_DOWNLOAD_FAILED');

  const clearResp = await (
    await router.handleFetch(base + 'tasks/clear-failed', {
      method: 'POST',
      bodyText: JSON.stringify({ taskId: 'task_demo_1' }),
    })
  ).json();
  assert.equal(clearResp.ok, true);
  assert.equal(clearResp.cleared, 1);

  const afterFailed = await (await router.handleFetch(base + 'tasks/failed?taskId=task_demo_1')).json();
  assert.equal(afterFailed.items.length, 0);

  const stateResp = await (await router.handleFetch(base + 'state')).json();
  const task1 = stateResp.tasks.find((t: { id: string }) => t.id === 'task_demo_1');
  assert.ok(task1);
  assert.equal(task1.failedCount, 0);
  assert.equal(task1.lastRunStatus, originalLastRunStatus);
  assert.equal(task1.lastRunMessage, originalLastRunMessage);
});

