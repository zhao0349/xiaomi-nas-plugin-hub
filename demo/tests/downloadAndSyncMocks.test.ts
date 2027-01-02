import assert from 'node:assert/strict';
import test from 'node:test';
import { DemoBackendRouter } from '../src/mocks/router.ts';

test('PCBackup, WebDAV, Download, and CloudSync mocks answer interactive status and pairing APIs', async () => {
  const router = new DemoBackendRouter();

  // 5-10: pcbackup, webdav, qbittorrent, motrix, 115sync, aliyundrivesync
  for (const pid of ['pcbackup', 'webdav', 'qbittorrent', 'motrix', '115sync', 'aliyundrivesync']) {
    const st = await router.handleFetch(`/demo/${pid}/api/status`);
    assert.equal(st.status, 200, `${pid} status failed`);
    const body = (await st.json()) as {
      ok: boolean;
      companionRelease?: { version: string; downloadUrl: string };
    };
    assert.equal(body.ok, true, `${pid} payload ok!==true`);
    if (pid === 'pcbackup') {
      assert.equal(body.companionRelease?.version, '0.2.0');
      assert.equal(
        body.companionRelease?.downloadUrl,
        'https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/download/v1.1.0/xiaomi-pcbackup-companion-0.2.0-win-x64.zip',
      );
    }
  }

  // Pairing bundle & webdav remote
  const pairRes = (await (
    await router.handleFetch('/demo/pcbackup/api/companion/pairings', {
      method: 'POST',
      bodyText: JSON.stringify({ nasUrl: 'https://192.168.31.10:18443', label: 'DemoPC' }),
    })
  ).json()) as { pairingBundle: string };
  assert.ok(pairRes.pairingBundle.includes('demo-one-time-pair-token'));
});

test('download mock validates deleteWithFiles boolean and returns deletedTaskId', async () => {
  const router = new DemoBackendRouter();
  for (const pid of ['motrix', 'qbittorrent'] as const) {
    const createRes = await router.handleFetch(`/demo/${pid}/api/tasks`, {
      method: 'POST',
      bodyText: JSON.stringify({
        sourceUri: 'https://example.org/partial-check.iso',
        savePath: '/nas/pool0/demo/Downloads',
      }),
    });
    assert.equal(createRes.status, 200, `${pid} create task failed`);
    const created = (await createRes.json()) as { ok: boolean; task: { id: string } };
    assert.equal(created.ok, true);

    const badDeleteRes = await router.handleFetch(`/demo/${pid}/api/tasks/action`, {
      method: 'POST',
      bodyText: JSON.stringify({
        taskId: created.task.id,
        action: 'delete',
        deleteWithFiles: 'yes',
      }),
    });
    assert.equal(badDeleteRes.status, 400);

    const stale = await router.handleFetch(`/demo/${pid}/api/tasks/action`, {
      method: 'POST', bodyText: JSON.stringify({
        taskId: pid === 'motrix' ? 'mx-task-2' : 'qb-task-2', action: 'delete',
        deleteWithFiles: true, expectedCompleted: false,
      }),
    });
    assert.equal(stale.status, 409);
    assert.equal((await stale.json() as { errorCode: string }).errorCode, 'DELETE_SCOPE_CHANGED');
    const delRes = await router.handleFetch(`/demo/${pid}/api/tasks/action`, {
      method: 'POST',
      bodyText: JSON.stringify({
        taskId: created.task.id,
        action: 'delete',
        deleteWithFiles: true,
      }),
    });
    assert.equal(delRes.status, 200);
    const delBody = (await delRes.json()) as { ok: boolean; deletedTaskId?: string };
    assert.equal(delBody.ok, true);
    assert.equal(delBody.deletedTaskId, created.task.id);

    const stRes = await router.handleFetch(`/demo/${pid}/api/status`);
    assert.equal(stRes.status, 200);
    const stBody = (await stRes.json()) as {
      tasks: Array<{ id: string }>;
      orphanTasks?: unknown[];
    };
    assert.equal(stBody.tasks.some((t) => t.id === created.task.id), false);
    assert.deepEqual(stBody.orphanTasks, []);

    const badOrphanRes = await router.handleFetch(`/demo/${pid}/api/tasks/orphans/clear`, {
      method: 'POST',
      bodyText: JSON.stringify({ deleteTempFiles: 'yes' }),
    });
    assert.equal(badOrphanRes.status, 400);

    const clrOrphanRes = await router.handleFetch(`/demo/${pid}/api/tasks/orphans/clear`, {
      method: 'POST',
      bodyText: JSON.stringify({ deleteTempFiles: true }),
    });
    assert.equal(clrOrphanRes.status, 200);
    const clrOrphanBody = (await clrOrphanRes.json()) as {
      ok: boolean;
      clearedCount: number;
      orphanTasks: unknown[];
    };
    assert.equal(clrOrphanBody.ok, true);
    assert.equal(clrOrphanBody.clearedCount, 0);
    assert.deepEqual(clrOrphanBody.orphanTasks, []);
  }
  const changed = await router.handleFetch('/demo/qbittorrent/api/tasks/action', {
    method: 'POST', bodyText: JSON.stringify({ taskId: 'qb-task-3', action: 'delete', deleteWithFiles: true }),
  });
  assert.deepEqual(await changed.json(), { ok: true, deletedTaskId: 'qb-task-3', unverifiedFilesKept: 1 });
});

test('Demo directory creation mocks enforce cross-platform folder validation and case conflict guards', async () => {
  const router = new DemoBackendRouter();

  for (const pid of ['qbittorrent', 'motrix', '115sync', 'aliyundrivesync', 'pcbackup', 'webdav'] as const) {
    const parentPath =
      pid === 'qbittorrent' || pid === 'motrix'
        ? '/nas/pool0/u10001/data/Downloads'
        : pid === 'pcbackup'
          ? '/nas/pool0/u10001/data/PCBackups'
          : '/nas/pool0/u10001/data';
    const badRes = await router.handleFetch(`/demo/${pid}/api/directories/mkdir`, {
      method: 'POST',
      bodyText: JSON.stringify({ parentPath, name: 'NUL' }),
    });
    assert.equal(badRes.status, 400, `${pid} should reject NUL`);
    const badBody = (await badRes.json()) as { ok: boolean; errorCode?: string };
    assert.equal(badBody.ok, false);
    assert.equal(badBody.errorCode, 'INVALID_SUBFOLDER_NAME');

    const okRes = await router.handleFetch(`/demo/${pid}/api/directories/mkdir`, {
      method: 'POST',
      bodyText: JSON.stringify({ parentPath, name: 'Archive_2026' }),
    });
    assert.equal(okRes.status, 200, `${pid} should accept valid nested mkdir`);
    const okBody = (await okRes.json()) as { ok: boolean; path?: string };
    assert.equal(okBody.ok, true);
    assert.equal(okBody.path, `${parentPath}/Archive_2026`);

    const caseRes = await router.handleFetch(`/demo/${pid}/api/directories/mkdir`, {
      method: 'POST',
      bodyText: JSON.stringify({ parentPath, name: 'archive_2026' }),
    });
    assert.equal(caseRes.status, 409, `${pid} should reject case conflict`);
    const caseBody = (await caseRes.json()) as { ok: boolean; errorCode?: string };
    assert.equal(caseBody.errorCode, 'SUBFOLDER_CASE_CONFLICT');
  }

  const nvrBad = await router.handleFetch('/demo/nvr/api/storage/dirs', {
    method: 'POST',
    bodyText: JSON.stringify({ parent: '/nas/pool0/u10001/data', name: 'NUL.txt' }),
  });
  assert.equal(nvrBad.status, 400);

  const nvrOk = await router.handleFetch('/demo/nvr/api/storage/dirs', {
    method: 'POST',
    bodyText: JSON.stringify({ parent: '/nas/pool0/u10001/data', name: 'CamVault' }),
  });
  assert.equal(nvrOk.status, 200);

  const nvrCase = await router.handleFetch('/demo/nvr/api/storage/dirs', {
    method: 'POST',
    bodyText: JSON.stringify({ parent: '/nas/pool0/u10001/data', name: 'camvault' }),
  });
  assert.equal(nvrCase.status, 409);

  const songloftEmptyGet = await router.handleFetch('/demo/songloft/api/storage/dirs');
  assert.equal(songloftEmptyGet.status, 200);
  const songloftEmptyBody = (await songloftEmptyGet.json()) as {
    root?: string;
    directories?: string[];
  };
  assert.equal(songloftEmptyBody.root, '/nas/pool0/u10001/data');
  assert.ok(songloftEmptyBody.directories?.includes('/nas/pool0/u10001/data/Music'));

  const songloftRootGet = await router.handleFetch(
    '/demo/songloft/api/storage/dirs?parent=%2Fnas%2Fpool0%2Fu10001%2Fdata',
  );
  assert.equal(songloftRootGet.status, 200);
  const songloftRootBody = (await songloftRootGet.json()) as { directories?: string[] };
  assert.ok(songloftRootBody.directories?.includes('/nas/pool0/u10001/data/Music'));
  assert.equal(
    songloftRootBody.directories?.includes('/nas/pool0/u10001/data/Music/HiRes'),
    false,
  );

  const songloftMusicGet = await router.handleFetch(
    '/demo/songloft/api/storage/dirs?parent=%2Fnas%2Fpool0%2Fu10001%2Fdata%2FMusic',
  );
  assert.equal(songloftMusicGet.status, 200);
  const songloftMusicBody = (await songloftMusicGet.json()) as { directories?: string[] };
  assert.ok(songloftMusicBody.directories?.includes('/nas/pool0/u10001/data/Music/HiRes'));

  const songloftBad = await router.handleFetch('/demo/songloft/api/storage/dirs', {
    method: 'POST',
    bodyText: JSON.stringify({ parent: '/nas/pool0/u10001/data/Music', name: 'NUL' }),
  });
  assert.equal(songloftBad.status, 400);
  assert.equal(
    ((await songloftBad.json()) as { errorCode?: string }).errorCode,
    'INVALID_SUBFOLDER_NAME',
  );

  const songloftOk = await router.handleFetch('/demo/songloft/api/storage/dirs', {
    method: 'POST',
    bodyText: JSON.stringify({ parent: '/nas/pool0/u10001/data/Music', name: 'LiveSessions' }),
  });
  assert.equal(songloftOk.status, 200);
  const songloftOkBody = (await songloftOk.json()) as {
    path?: string;
    directories?: string[];
  };
  assert.equal(songloftOkBody.path, '/nas/pool0/u10001/data/Music/LiveSessions');
  assert.ok(songloftOkBody.directories?.includes('/nas/pool0/u10001/data/Music/LiveSessions'));

  const songloftCase = await router.handleFetch('/demo/songloft/api/storage/dirs', {
    method: 'POST',
    bodyText: JSON.stringify({ parent: '/nas/pool0/u10001/data/Music', name: 'livesessions' }),
  });
  assert.equal(songloftCase.status, 409);
  assert.equal(
    ((await songloftCase.json()) as { errorCode?: string }).errorCode,
    'SUBFOLDER_CASE_CONFLICT',
  );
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
