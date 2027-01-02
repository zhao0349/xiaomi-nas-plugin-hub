import assert from 'node:assert/strict';
import test from 'node:test';
import { DemoBackendRouter } from '../src/mocks/router.ts';
import { classifyDemoAnchorInterception } from '../src/runtime/installDemoRuntime.ts';

test('Songloft and NVR mocks answer interactive read/write APIs', async () => {
  const router = new DemoBackendRouter();

  // 2. Songloft: SVG cover, ok:true envelope on APIs, playlists, playback control
  const coverRes = await router.handleFetch('/demo/songloft/api/cover?songId=101');
  assert.equal(coverRes.status, 200);
  assert.match(coverRes.headers.get('content-type') || '', /image\/svg\+xml/);
  assert.ok((await coverRes.text()).includes('<svg'));
  for (const slUrl of [
    '/demo/songloft/api/local/state',
    '/demo/songloft/api/library/scan/progress',
    '/demo/songloft/api/player',
    '/demo/songloft/api/library/playlists',
    '/demo/songloft/api/library/songs?playlistId=1',
    '/demo/songloft/api/accounts',
    '/demo/songloft/api/devices',
    '/demo/songloft/api/local/devices',
  ]) {
    const slPayload = (await (await router.handleFetch(slUrl)).json()) as {
      ok?: boolean;
      total?: number;
      failed_files?: number;
      scan?: { failed_files?: number };
    };
    assert.equal(slPayload.ok, true, `${slUrl} missing ok:true`);
    if (slUrl === '/demo/songloft/api/local/state') {
      assert.equal(slPayload.scan?.failed_files, 0);
    }
    if (slUrl === '/demo/songloft/api/library/scan/progress') {
      assert.equal(slPayload.failed_files, 0);
    }
    if (slUrl.includes('/library/songs')) {
      assert.ok((slPayload.total ?? 0) >= 6);
    }
  }
  const slNext = await router.handleFetch('/demo/songloft/api/player/next', { method: 'POST', bodyText: '{}' });
  assert.equal(slNext.status, 200);
  assert.equal(((await slNext.json()) as { ok?: boolean }).ok, true);
  const login = async (action: string, accountId?: string) => {
    const result = await router.handleFetch('/demo/songloft/api/auth/' + action, {
      method: 'POST', bodyText: JSON.stringify({ accountId }),
    });
    return await result.json() as { accountId: string; loginUrl?: string; qrUrl?: string; state: string; ok: boolean };
  };
  const first = await login('qrcode');
  const second = await login('qrcode');
  assert.notEqual(first.accountId, second.accountId);
  assert.match(first.qrUrl || '', /^data:image\/png;base64,/);
  assert.ok(classifyDemoAnchorInterception(first.loginUrl || '').intercepted);
  assert.equal((await login('poll', first.accountId)).state, 'waiting');
  assert.equal((await login('cancel', first.accountId)).ok, true);
  assert.equal((await login('poll', first.accountId)).state, 'error');
  for (const expected of ['waiting', 'waiting', 'success']) {
    assert.equal((await login('poll', second.accountId)).state, expected);
  }
  const accountResult = await router.handleFetch('/demo/songloft/api/accounts');
  const bound = (await accountResult.json() as { accounts: { id: string }[] }).accounts.map(a => a.id);
  assert.ok(!bound.includes(first.accountId) && bound.includes(second.accountId));

  // Songloft password + 2FA push/verify + cancel + import mocks
  const pwStart = await (await router.handleFetch('/demo/songloft/api/auth/password/start', {
    method: 'POST', bodyText: JSON.stringify({ account: 'demo-user', password: 'fixture-password' }),
  })).json() as { ok: boolean; status: string; flowId: string; availableChannels?: { channel: string }[] };
  assert.equal(pwStart.ok, true);
  assert.equal(pwStart.status, 'twofa_required');
  assert.ok(pwStart.availableChannels?.some((c) => c.channel === 'device_push'));
  const pwSelect = await (await router.handleFetch('/demo/songloft/api/auth/password/twofa-select', {
    method: 'POST', bodyText: JSON.stringify({ flowId: pwStart.flowId, channel: 'device_push' }),
  })).json() as { ok: boolean; challengeSent: boolean };
  assert.equal(pwSelect.ok, true);
  assert.equal(pwSelect.challengeSent, true);
  const pwStatus1 = await (await router.handleFetch(`/demo/songloft/api/auth/password/twofa-status?flowId=${pwStart.flowId}`)).json() as { status: string };
  assert.equal(pwStatus1.status, 'waiting');
  const pwStatus2 = await (await router.handleFetch(`/demo/songloft/api/auth/password/twofa-status?flowId=${pwStart.flowId}`)).json() as { status: string; account?: { id: string } };
  assert.equal(pwStatus2.status, 'completed');
  assert.ok(pwStatus2.account?.id);

  const pwCancelStart = await (await router.handleFetch('/demo/songloft/api/auth/password/start', {
    method: 'POST', bodyText: JSON.stringify({ account: 'captcha-user', password: 'fixture-password' }),
  })).json() as { status: string; flowId: string };
  assert.equal(pwCancelStart.status, 'captcha_required');
  const pwCancel = await (await router.handleFetch('/demo/songloft/api/auth/password/cancel', {
    method: 'POST', bodyText: JSON.stringify({ flowId: pwCancelStart.flowId }),
  })).json() as { ok: boolean; cancelled: boolean };
  assert.equal(pwCancel.cancelled, true);

  const badImport = await router.handleFetch('/demo/songloft/api/auth/import', {
    method: 'POST', bodyText: JSON.stringify({ userId: '10099' }),
  });
  assert.equal(badImport.status, 400);
  const okImport = await (await router.handleFetch('/demo/songloft/api/auth/import', {
    method: 'POST', bodyText: JSON.stringify({ curlText: "curl 'https://i.mi.com' -H 'Cookie: userId=10099; passToken=demo-pt'" }),
  })).json() as { ok: boolean; account: { id: string } };
  assert.equal(okImport.ok, true);
  assert.equal(okImport.account.id, '10099');
  const boundAfterImport = ((await (await router.handleFetch('/demo/songloft/api/accounts')).json()) as { accounts: { id: string }[] }).accounts.map((a) => a.id);
  assert.ok(boundAfterImport.includes('10099'));

  // Songloft logout removes account & its speakers, and returns 404 on repeat logout
  const devicesBeforeLogout = ((await (await router.handleFetch('/demo/songloft/api/devices')).json()) as { devices: { accountId: string }[] }).devices;
  assert.ok(devicesBeforeLogout.some((d) => d.accountId === '10099'));
  const logoutRes = await router.handleFetch('/demo/songloft/api/auth/logout', {
    method: 'POST',
    bodyText: JSON.stringify({ accountId: '10099' }),
  });
  assert.equal(logoutRes.status, 200);
  const logoutJson = await logoutRes.json() as { ok: boolean; accountId: string; loggedOut: boolean };
  assert.deepEqual(logoutJson, { ok: true, accountId: '10099', loggedOut: true });
  const boundAfterLogout = ((await (await router.handleFetch('/demo/songloft/api/accounts')).json()) as { accounts: { id: string }[] }).accounts.map((a) => a.id);
  assert.ok(!boundAfterLogout.includes('10099'));
  const devicesAfterLogout = ((await (await router.handleFetch('/demo/songloft/api/devices')).json()) as { devices: { accountId: string }[] }).devices;
  assert.ok(!devicesAfterLogout.some((d) => d.accountId === '10099'));
  const repeatLogout = await router.handleFetch('/demo/songloft/api/auth/logout', {
    method: 'POST',
    bodyText: JSON.stringify({ accountId: '10099' }),
  });
  assert.equal(repeatLogout.status, 404);
  const repeatLogoutJson = await repeatLogout.json() as { ok: boolean; errorCode?: string };
  assert.equal(repeatLogoutJson.errorCode, 'ACCOUNT_NOT_FOUND');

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

test('WebDAV, PCBackup, and Songloft mocks align with real frontend API contracts', async () => {
  const router = new DemoBackendRouter();

  // WebDAV share sandboxRoot, immediate directory listing, and TLS configure validation/persistence
  const shareInit = (await (await router.handleFetch('/demo/webdav/api/share')).json()) as {
    ok: boolean;
    share: {
      sandboxRoot: string;
      directory: string;
      certificateMode: string;
      trustCertificatePem: string;
    };
  };
  assert.equal(shareInit.ok, true);
  assert.equal(shareInit.share.sandboxRoot, '/nas/pool0/u10001/data');
  assert.equal(shareInit.share.directory, '/nas/pool0/u10001/data/Media');
  assert.ok(shareInit.share.directory.startsWith(`${shareInit.share.sandboxRoot}/`));

  const rootDirs = (await (
    await router.handleFetch('/demo/webdav/api/directories?target=nas&parent=%2Fnas%2Fpool0%2Fu10001%2Fdata')
  ).json()) as { ok: boolean; directories: string[] };
  assert.equal(rootDirs.ok, true);
  assert.ok(rootDirs.directories.includes('/nas/pool0/u10001/data/Media'));
  assert.equal(rootDirs.directories.includes('/nas/pool0/u10001/data/Photos/2026'), false);

  const mediaDirs = (await (
    await router.handleFetch('/demo/webdav/api/directories?target=nas&parent=%2Fnas%2Fpool0%2Fu10001%2Fdata%2FMedia')
  ).json()) as { ok: boolean; directories: string[] };
  assert.deepEqual(mediaDirs.directories, [
    '/nas/pool0/u10001/data/Media',
    '/nas/pool0/u10001/data/Media/Movies',
    '/nas/pool0/u10001/data/Media/Music',
  ]);

  const remoteMkdir = await router.handleFetch('/demo/webdav/api/directories/mkdir', {
    method: 'POST',
    bodyText: JSON.stringify({ target: 'remote', connectionId: 'conn-home', parentPath: '/', name: 'RemoteNew' }),
  });
  assert.equal(remoteMkdir.status, 200);
  const remoteMkdirBody = (await remoteMkdir.json()) as { path: string };
  assert.equal(remoteMkdirBody.path, '/RemoteNew');

  assert.equal(
    (
      await router.handleFetch('/demo/webdav/api/share/configure', {
        method: 'POST',
        bodyText: JSON.stringify({ enabled: true, port: 80 }),
      })
    ).status,
    400,
  );
  assert.equal(
    (
      await router.handleFetch('/demo/webdav/api/share/configure', {
        method: 'POST',
        bodyText: JSON.stringify({ enabled: true, certificateMode: 'custom' }),
      })
    ).status,
    400,
  );

  const customCert = '-----BEGIN CERTIFICATE-----\nDEMO-CUSTOM-CERT\n-----END CERTIFICATE-----';
  const customKey = `-----BEGIN ${['PRIVATE', 'KEY-----'].join(' ')}\nDEMO-CUSTOM-KEY\n-----END ${['PRIVATE', 'KEY-----'].join(' ')}`;
  const cfgCustom = await router.handleFetch('/demo/webdav/api/share/configure', {
    method: 'POST',
    bodyText: JSON.stringify({
      enabled: true,
      directory: '/nas/pool0/u10001/data/Media/Movies',
      port: 5443,
      certificateMode: 'custom',
      certificatePem: customCert,
      privateKeyPem: customKey,
    }),
  });
  assert.equal(cfgCustom.status, 200);
  const cfgCustomBody = (await cfgCustom.json()) as {
    share: {
      address: string;
      directory: string;
      port: number;
      certificateMode: string;
      certificatePem: string;
      trustCertificatePem: string;
    };
  };
  assert.equal(cfgCustomBody.share.address, 'https://192.168.31.10:5443/dav');
  assert.equal(cfgCustomBody.share.directory, '/nas/pool0/u10001/data/Media/Movies');
  assert.equal(cfgCustomBody.share.port, 5443);
  assert.equal(cfgCustomBody.share.certificateMode, 'custom');
  assert.equal(cfgCustomBody.share.certificatePem, customCert);
  assert.equal(cfgCustomBody.share.trustCertificatePem, '');

  const cfgKeepCustom = await router.handleFetch('/demo/webdav/api/share/configure', {
    method: 'POST',
    bodyText: JSON.stringify({ enabled: true, port: 5444, certificateMode: 'custom', readOnly: false }),
  });
  assert.equal(cfgKeepCustom.status, 200);
  const cfgKeepCustomBody = (await cfgKeepCustom.json()) as { share: { address: string; certificatePem: string; readOnly: boolean } };
  assert.equal(cfgKeepCustomBody.share.address, 'https://192.168.31.10:5444/dav');
  assert.equal(cfgKeepCustomBody.share.certificatePem, customCert);
  assert.equal(cfgKeepCustomBody.share.readOnly, false);

  const cfgSelfSigned = await router.handleFetch('/demo/webdav/api/share/configure', {
    method: 'POST',
    bodyText: JSON.stringify({ enabled: true, certificateMode: 'selfSigned' }),
  });
  assert.equal(cfgSelfSigned.status, 200);
  const cfgSelfBody = (await cfgSelfSigned.json()) as { share: { certificateMode: string; trustCertificatePem: string } };
  assert.equal(cfgSelfBody.share.certificateMode, 'selfSigned');
  assert.ok(cfgSelfBody.share.trustCertificatePem.includes('BEGIN CERTIFICATE'));

  const cfgDisable = await router.handleFetch('/demo/webdav/api/share/configure', {
    method: 'POST',
    bodyText: JSON.stringify({ enabled: false }),
  });
  assert.equal(cfgDisable.status, 200);
  const cfgDisableBody = (await cfgDisable.json()) as { share: { running: boolean; address: string } };
  assert.equal(cfgDisableBody.share.running, false);
  assert.equal(cfgDisableBody.share.address, '');

  // WebDAV tasks schedule label & connections URL rules
  const wdTaskRes = (await (
    await router.handleFetch('/demo/webdav/api/tasks', {
      method: 'POST',
      bodyText: JSON.stringify({
        name: '手动核验任务',
        direction: 'upload',
        connectionId: 'conn-home',
        nasPath: '/nas/pool0/u10001/data/Photos',
        remotePath: '/Backup/Photos',
        schedule: 'manual',
      }),
    })
  ).json()) as { ok: boolean; task: { scheduleLabel: string } };
  assert.equal(wdTaskRes.task.scheduleLabel, '仅手动触发');

  assert.equal(
    (
      await router.handleFetch('/demo/webdav/api/connections', {
        method: 'POST',
        bodyText: JSON.stringify({ provider: 'webdav', name: 'NoUrl', url: '   ' }),
      })
    ).status,
    400,
  );
  const oneDriveConn = (await (
    await router.handleFetch('/demo/webdav/api/connections', {
      method: 'POST',
      bodyText: JSON.stringify({ provider: 'onedrive', name: '家庭 OneDrive', credential: '{}' }),
    })
  ).json()) as { ok: boolean; connection: { id: string; url: string } };
  assert.equal(oneDriveConn.connection.url, 'https://onedrive.live.com');

  // Deleting a connection referenced by an active task must return 409 CONNECTION_IN_USE with 0 changes
  const deleteInUseRes = await router.handleFetch('/demo/webdav/api/connections/delete', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'conn-home' }),
  });
  assert.equal(deleteInUseRes.status, 409);
  const deleteInUseBody = (await deleteInUseRes.json()) as {
    ok: boolean;
    errorCode?: string;
    error?: string;
  };
  assert.equal(deleteInUseBody.ok, false);
  assert.equal(deleteInUseBody.errorCode, 'CONNECTION_IN_USE');
  assert.match(deleteInUseBody.error ?? '', /先删除关联任务/);

  // Deleting an unreferenced connection succeeds and removes it
  const deleteFreeRes = await router.handleFetch('/demo/webdav/api/connections/delete', {
    method: 'POST',
    bodyText: JSON.stringify({ id: oneDriveConn.connection.id }),
  });
  assert.equal(deleteFreeRes.status, 200);
  const wdConnsAfterDelete = (await (
    await router.handleFetch('/demo/webdav/api/connections')
  ).json()) as { ok: boolean; connections: Array<{ id: string }> };
  assert.equal(
    wdConnsAfterDelete.connections.some((c) => c.id === 'conn-home'),
    true,
  );
  assert.equal(
    wdConnsAfterDelete.connections.some((c) => c.id === oneDriveConn.connection.id),
    false,
  );

  const wdTasksGet = await router.handleFetch('/demo/webdav/api/tasks');
  assert.equal(wdTasksGet.status, 200);
  const wdTasksBody = (await wdTasksGet.json()) as { ok: boolean; tasks: unknown[] };
  assert.equal(wdTasksBody.ok, true);
  assert.ok(Array.isArray(wdTasksBody.tasks));
  const wdConnsGet = await router.handleFetch('/demo/webdav/api/connections');
  assert.equal(wdConnsGet.status, 200);
  const wdConnsBody = (await wdConnsGet.json()) as { ok: boolean; connections: unknown[] };
  assert.equal(wdConnsBody.ok, true);
  assert.ok(Array.isArray(wdConnsBody.connections));

  for (const csUrl of ['/demo/115sync/api/tasks', '/demo/aliyundrivesync/api/tasks']) {
    const csTasksGet = await router.handleFetch(csUrl);
    assert.equal(csTasksGet.status, 200);
    const csTasksBody = (await csTasksGet.json()) as { ok: boolean; tasks: unknown[] };
    assert.equal(csTasksBody.ok, true);
    assert.ok(Array.isArray(csTasksBody.tasks));
  }

  // PCBackup nasTargetPath and scheduleLabel
  const pcbJobRes = (await (
    await router.handleFetch('/demo/pcbackup/api/jobs', {
      method: 'POST',
      bodyText: JSON.stringify({
        deviceId: 'pc-studio-01',
        sourceId: 'src-projects',
        nasTargetPath: '/nas/pool0/u10001/data/PCBackups/Workstation',
        schedule: '24h',
      }),
    })
  ).json()) as {
    ok: boolean;
    job: {
      nasTargetPath: string;
      scheduleLabel: string;
      retentionPolicy?: { mode: string };
      retentionLabel?: string;
    };
  };
  assert.equal(pcbJobRes.ok, true);
  assert.equal(pcbJobRes.job.nasTargetPath, '/nas/pool0/u10001/data/PCBackups/Workstation');
  assert.equal(pcbJobRes.job.scheduleLabel, '每 24 小时增量同步');
  assert.equal(pcbJobRes.job.retentionPolicy?.mode, 'off');
  assert.equal(pcbJobRes.job.retentionLabel, '未开启历史版本');

  const pcbJobsFull = await router.handleFetch('/demo/pcbackup/api/jobs');
  assert.equal(pcbJobsFull.status, 200);
  const pcbJobsFullBody = (await pcbJobsFull.json()) as Record<string, unknown>;
  assert.equal(pcbJobsFullBody.ok, true);
  for (const field of ['poolReady', 'jobs', 'devices', 'directories', 'lanTlsCertSha256', 'lanTlsPort', 'companionRelease']) {
    assert.equal(field in pcbJobsFullBody, true, `missing ${field} on full GET /api/jobs`);
  }
  const pcbJobsLight = await router.handleFetch('/demo/pcbackup/api/jobs?mode=light');
  assert.equal(pcbJobsLight.status, 200);
  const pcbJobsLightBody = (await pcbJobsLight.json()) as Record<string, unknown>;
  assert.equal(pcbJobsLightBody.ok, true);
  assert.ok(Array.isArray(pcbJobsLightBody.jobs));
  assert.ok(Array.isArray(pcbJobsLightBody.devices));
  assert.equal('directories' in pcbJobsLightBody, false);
  const pcbJobsInvalid = await router.handleFetch('/demo/pcbackup/api/jobs?mode=invalid');
  assert.equal(pcbJobsInvalid.status, 400);
  assert.equal(((await pcbJobsInvalid.json()) as { errorCode?: string }).errorCode, 'INVALID_MODE');

  // Songloft beforeId / afterId reorder & error checks
  const moveBefore = await router.handleFetch('/demo/songloft/api/library/songs/move', {
    method: 'POST',
    bodyText: JSON.stringify({ playlistId: 2, songId: 107, beforeId: 102 }),
  });
  assert.equal(moveBefore.status, 200);
  const afterBeforeSongs = (await (
    await router.handleFetch('/demo/songloft/api/library/songs?playlistId=2')
  ).json()) as { songs: Array<{ id: number }> };
  assert.deepEqual(
    afterBeforeSongs.songs.map((s) => s.id),
    [101, 107, 102, 105],
  );

  const moveAfter = await router.handleFetch('/demo/songloft/api/library/songs/move', {
    method: 'POST',
    bodyText: JSON.stringify({ playlistId: 2, songId: 101, afterId: 105 }),
  });
  assert.equal(moveAfter.status, 200);
  const afterMoveAfterSongs = (await (
    await router.handleFetch('/demo/songloft/api/library/songs?playlistId=2')
  ).json()) as { songs: Array<{ id: number }> };
  assert.deepEqual(
    afterMoveAfterSongs.songs.map((s) => s.id),
    [107, 102, 105, 101],
  );

  assert.equal(
    (
      await router.handleFetch('/demo/songloft/api/library/songs/move', {
        method: 'POST',
        bodyText: JSON.stringify({ playlistId: 2, songId: 101, beforeId: 102, afterId: 105 }),
      })
    ).status,
    400,
  );
  assert.equal(
    (
      await router.handleFetch('/demo/songloft/api/library/songs/move', {
        method: 'POST',
        bodyText: JSON.stringify({ playlistId: 2, songId: 99999, beforeId: 102 }),
      })
    ).status,
    409,
  );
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
