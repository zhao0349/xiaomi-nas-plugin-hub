import assert from 'node:assert/strict';
import test from 'node:test';
import { DemoBackendRouter } from '../src/mocks/router.ts';
import { classifyDemoAnchorInterception } from '../src/runtime/installDemoRuntime.ts';

test('DeviceManager mock answers live telemetry, details, and honors ups/watch abort', async () => {
  const router = new DemoBackendRouter();

  const dmLive = (await (await router.handleFetch('/demo/devicemanager/api/live')).json()) as {
    ok: boolean;
    ups: { policyEnabled: boolean };
  };
  assert.equal(dmLive.ok, true);
  assert.equal(dmLive.ups.policyEnabled, true);
  const dmDetails = (await (await router.handleFetch('/demo/devicemanager/api/details')).json()) as {
    drives: { items: Array<{ standby: boolean }> };
    history: { points: unknown[] };
  };
  assert.ok(dmDetails.drives.items.some((d) => d.standby === true));
  assert.ok(dmDetails.history.points.length >= 24);
  const dmAbort = new AbortController();
  const watchPromise = router.handleFetch('/demo/devicemanager/api/ups/watch?mode=ADAPTER', {
    signal: dmAbort.signal,
  });
  setTimeout(() => dmAbort.abort(), 25);
  await assert.rejects(() => watchPromise, /abort/i);
});

test('Songloft mock answers cover, library, playback, QR/password/2FA auth, import, and logout flows', async () => {
  const router = new DemoBackendRouter();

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
      method: 'POST',
      bodyText: JSON.stringify({ accountId }),
    });
    return (await result.json()) as { accountId: string; loginUrl?: string; qrUrl?: string; state: string; ok: boolean };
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
  const bound = ((await accountResult.json()) as { accounts: { id: string }[] }).accounts.map((a) => a.id);
  assert.ok(!bound.includes(first.accountId) && bound.includes(second.accountId));

  // Songloft password + 2FA push/verify + cancel + import mocks
  const pwStart = (await (
    await router.handleFetch('/demo/songloft/api/auth/password/start', {
      method: 'POST',
      bodyText: JSON.stringify({ account: 'demo-user', password: 'fixture-password' }),
    })
  ).json()) as { ok: boolean; status: string; flowId: string; availableChannels?: { channel: string }[] };
  assert.equal(pwStart.ok, true);
  assert.equal(pwStart.status, 'twofa_required');
  assert.ok(pwStart.availableChannels?.some((c) => c.channel === 'device_push'));
  const pwSelect = (await (
    await router.handleFetch('/demo/songloft/api/auth/password/twofa-select', {
      method: 'POST',
      bodyText: JSON.stringify({ flowId: pwStart.flowId, channel: 'device_push' }),
    })
  ).json()) as { ok: boolean; challengeSent: boolean };
  assert.equal(pwSelect.ok, true);
  assert.equal(pwSelect.challengeSent, true);
  const pwStatus1 = (await (
    await router.handleFetch(`/demo/songloft/api/auth/password/twofa-status?flowId=${pwStart.flowId}`)
  ).json()) as { status: string };
  assert.equal(pwStatus1.status, 'waiting');
  const pwStatus2 = (await (
    await router.handleFetch(`/demo/songloft/api/auth/password/twofa-status?flowId=${pwStart.flowId}`)
  ).json()) as { status: string; account?: { id: string } };
  assert.equal(pwStatus2.status, 'completed');
  assert.ok(pwStatus2.account?.id);

  const pwCancelStart = (await (
    await router.handleFetch('/demo/songloft/api/auth/password/start', {
      method: 'POST',
      bodyText: JSON.stringify({ account: 'captcha-user', password: 'fixture-password' }),
    })
  ).json()) as { status: string; flowId: string };
  assert.equal(pwCancelStart.status, 'captcha_required');
  const pwCancel = (await (
    await router.handleFetch('/demo/songloft/api/auth/password/cancel', {
      method: 'POST',
      bodyText: JSON.stringify({ flowId: pwCancelStart.flowId }),
    })
  ).json()) as { ok: boolean; cancelled: boolean };
  assert.equal(pwCancel.cancelled, true);

  const badImport = await router.handleFetch('/demo/songloft/api/auth/import', {
    method: 'POST',
    bodyText: JSON.stringify({ userId: '10099' }),
  });
  assert.equal(badImport.status, 400);
  const okImport = (await (
    await router.handleFetch('/demo/songloft/api/auth/import', {
      method: 'POST',
      bodyText: JSON.stringify({ curlText: "curl 'https://i.mi.com' -H 'Cookie: userId=10099; passToken=demo-pt'" }),
    })
  ).json()) as { ok: boolean; account: { id: string } };
  assert.equal(okImport.ok, true);
  assert.equal(okImport.account.id, '10099');
  const boundAfterImport = (
    (await (await router.handleFetch('/demo/songloft/api/accounts')).json()) as { accounts: { id: string }[] }
  ).accounts.map((a) => a.id);
  assert.ok(boundAfterImport.includes('10099'));

  // Songloft logout removes account & its speakers, and returns 404 on repeat logout
  const devicesBeforeLogout = (
    (await (await router.handleFetch('/demo/songloft/api/devices')).json()) as { devices: { accountId: string }[] }
  ).devices;
  assert.ok(devicesBeforeLogout.some((d) => d.accountId === '10099'));
  const logoutRes = await router.handleFetch('/demo/songloft/api/auth/logout', {
    method: 'POST',
    bodyText: JSON.stringify({ accountId: '10099' }),
  });
  assert.equal(logoutRes.status, 200);
  const logoutJson = (await logoutRes.json()) as { ok: boolean; accountId: string; loggedOut: boolean };
  assert.deepEqual(logoutJson, { ok: true, accountId: '10099', loggedOut: true });
  const boundAfterLogout = (
    (await (await router.handleFetch('/demo/songloft/api/accounts')).json()) as { accounts: { id: string }[] }
  ).accounts.map((a) => a.id);
  assert.ok(!boundAfterLogout.includes('10099'));
  const devicesAfterLogout = (
    (await (await router.handleFetch('/demo/songloft/api/devices')).json()) as { devices: { accountId: string }[] }
  ).devices;
  assert.ok(!devicesAfterLogout.some((d) => d.accountId === '10099'));
  const repeatLogout = await router.handleFetch('/demo/songloft/api/auth/logout', {
    method: 'POST',
    bodyText: JSON.stringify({ accountId: '10099' }),
  });
  assert.equal(repeatLogout.status, 404);
  const repeatLogoutJson = (await repeatLogout.json()) as { ok: boolean; errorCode?: string };
  assert.equal(repeatLogoutJson.errorCode, 'ACCOUNT_NOT_FOUND');
});

test('NVR mock answers state, legacy-shm clear, media session, recordings bounds/days/list, and playback preparation', async () => {
  const router = new DemoBackendRouter();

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
  assert.ok(
    mediaSess.expiresAt > nowSec && mediaSess.expiresAt < nowSec + 7200,
    'media session expiresAt must be unix seconds',
  );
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

test('Sync, download, backup, and WebDAV plugin mocks answer status and pairing smoke checks', async () => {
  const router = new DemoBackendRouter();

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

  const pairRes = (await (
    await router.handleFetch('/demo/pcbackup/api/companion/pairings', {
      method: 'POST',
      bodyText: JSON.stringify({ nasUrl: 'https://192.168.31.10:18443', label: 'DemoPC' }),
    })
  ).json()) as { pairingBundle: string };
  assert.ok(pairRes.pairingBundle.includes('demo-one-time-pair-token'));
});
