import assert from 'node:assert/strict';
import test from 'node:test';
import { DemoBackendRouter } from '../src/mocks/router.ts';
import { classifyDemoAnchorInterception } from '../src/runtime/installDemoRuntime.ts';

test('All 10 plugin mocks answer interactive read/write APIs and honor abort/guards', async () => {
  const router = new DemoBackendRouter();

  // 1. DeviceManager: live telemetry, details, policy toggle & ups/watch abort safety
  const dmLive = (await (await router.handleFetch('/demo/devicemanager/api/live')).json()) as { ok: boolean; ups: { policyEnabled: boolean } };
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

  // 3. Docker: protected container guard & volume creation
  const dkOverview = (await (await router.handleFetch('/demo/dockerctl/api/overview')).json()) as { ok: boolean; containers: Array<{ name: string }> };
  assert.equal(dkOverview.ok, true);
  assert.ok(dkOverview.containers.some((c) => c.name === 'miot_central'));
  const dkStopMiot = await router.handleFetch('/demo/dockerctl/api/containers/action', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'c-miot-central', action: 'stop' }),
  });
  assert.equal(dkStopMiot.status, 403);
  const dkRemoveMiot = await router.handleFetch('/demo/dockerctl/api/containers/action', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'c-miot-central', action: 'remove', confirmProtectedRestart: true }),
  });
  assert.equal(dkRemoveMiot.status, 403);
  assert.equal(((await dkRemoveMiot.json()) as { errorCode?: string }).errorCode, 'PROTECTED_CONTAINER');
  const dkRestartMiotUnconfirmed = await router.handleFetch('/demo/dockerctl/api/containers/action', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'c-miot-central', action: 'restart' }),
  });
  assert.equal(dkRestartMiotUnconfirmed.status, 409);
  assert.equal(
    ((await dkRestartMiotUnconfirmed.json()) as { errorCode?: string }).errorCode,
    'PROTECTED_CONTAINER_CONFIRM_REQUIRED',
  );
  const dkRestartMiotBadFlag = await router.handleFetch('/demo/dockerctl/api/containers/action', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'c-miot-central', action: 'restart', confirmProtectedRestart: 'yes' }),
  });
  assert.equal(dkRestartMiotBadFlag.status, 400);
  assert.equal(((await dkRestartMiotBadFlag.json()) as { errorCode?: string }).errorCode, 'INVALID_FIELD_TYPE');
  const dkRestartMiotOk = await router.handleFetch('/demo/dockerctl/api/containers/action', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'c-miot-central', action: 'restart', confirmProtectedRestart: true }),
  });
  assert.equal(dkRestartMiotOk.status, 200);
  assert.equal(((await dkRestartMiotOk.json()) as { ok?: boolean }).ok, true);
  const dkRemoveRunning = await router.handleFetch('/demo/dockerctl/api/containers/action', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'c-jellyfin', action: 'remove' }),
  });
  assert.equal(dkRemoveRunning.status, 409);
  assert.equal(((await dkRemoveRunning.json()) as { errorCode?: string }).errorCode, 'CONTAINER_IN_USE');
  const dkRemoveStopped = await router.handleFetch('/demo/dockerctl/api/containers/action', {
    method: 'POST',
    bodyText: JSON.stringify({ id: 'c-watchtower', action: 'remove' }),
  });
  assert.equal(dkRemoveStopped.status, 200);
  const dkRemoveStoppedBody = (await dkRemoveStopped.json()) as {
    ok: boolean;
    action: string;
    containers: Array<{ id: string }>;
  };
  assert.equal(dkRemoveStoppedBody.ok, true);
  assert.equal(dkRemoveStoppedBody.action, 'remove');
  assert.equal(dkRemoveStoppedBody.containers.some((c) => c.id === 'c-watchtower'), false);
  const dkVol = await router.handleFetch('/demo/dockerctl/api/volumes/create', {
    method: 'POST',
    bodyText: JSON.stringify({ name: 'test_vol' }),
  });
  assert.equal(dkVol.status, 200);

  // 3a. Docker: fine-grained GET routes, log tail bounds, and remove image payload
  const dkImagesAsc = (await (
    await router.handleFetch('/demo/dockerctl/api/images?sort=pulled_asc')
  ).json()) as { ok: boolean; images: Array<{ id: string; pulledAtMs: number }> };
  assert.equal(dkImagesAsc.ok, true);
  assert.ok(dkImagesAsc.images.length >= 2);
  assert.ok(dkImagesAsc.images[0].pulledAtMs <= dkImagesAsc.images[1].pulledAtMs);
  const dkImagesBad = await router.handleFetch('/demo/dockerctl/api/images?sort=bad');
  assert.equal(dkImagesBad.status, 400);
  assert.equal(((await dkImagesBad.json()) as { errorCode?: string }).errorCode, 'INVALID_SORT_ORDER');

  const dkVolumesRes = (await (await router.handleFetch('/demo/dockerctl/api/volumes')).json()) as {
    ok: boolean;
    volumes: Array<{ name: string }>;
  };
  assert.equal(dkVolumesRes.ok, true);
  assert.ok(dkVolumesRes.volumes.some((v) => v.name === 'test_vol'));

  const dkNetworksRes = (await (await router.handleFetch('/demo/dockerctl/api/networks')).json()) as {
    ok: boolean;
    networks: Array<{ name: string }>;
  };
  assert.equal(dkNetworksRes.ok, true);
  assert.ok(dkNetworksRes.networks.some((n) => n.name === 'bridge'));

  const dkEngineRes = (await (
    await router.handleFetch('/demo/dockerctl/api/compose/engine')
  ).json()) as { ok: boolean; composeEngine: { available: boolean } };
  assert.equal(dkEngineRes.ok, true);
  assert.equal(dkEngineRes.composeEngine.available, true);

  const dkStackMasked = (await (
    await router.handleFetch('/demo/dockerctl/api/compose/stack?name=media-stack')
  ).json()) as {
    ok: boolean;
    stack: { name: string };
    yaml: string;
    env: Array<{ key: string; value: string; secret: boolean; masked: boolean }>;
  };
  assert.equal(dkStackMasked.ok, true);
  assert.equal(dkStackMasked.stack.name, 'media-stack');
  assert.ok(dkStackMasked.yaml.includes('${DB_PASSWORD}'));
  const maskedPwd = dkStackMasked.env.find((e) => e.key === 'DB_PASSWORD');
  assert.ok(maskedPwd?.secret && maskedPwd.masked && maskedPwd.value === '');

  const dkStackRevealed = (await (
    await router.handleFetch('/demo/dockerctl/api/compose/stack?name=media-stack&reveal=1')
  ).json()) as {
    ok: boolean;
    env: Array<{ key: string; value: string; secret: boolean; masked: boolean }>;
  };
  assert.equal(dkStackRevealed.ok, true);
  const revealedPwd = dkStackRevealed.env.find((e) => e.key === 'DB_PASSWORD');
  assert.ok(revealedPwd && !revealedPwd.masked && revealedPwd.value.length > 0);

  const dkStopStack = (await (
    await router.handleFetch('/demo/dockerctl/api/compose/action', {
      method: 'POST',
      bodyText: JSON.stringify({ stackName: 'media-stack', action: 'stop' }),
    })
  ).json()) as { ok: boolean; composeStacks: Array<{ name: string; status?: string; runningCount?: number }> };
  assert.equal(dkStopStack.ok, true);
  assert.equal(dkStopStack.composeStacks.find((s) => s.name === 'media-stack')?.status, 'stopped');

  const dkPullStack = (await (
    await router.handleFetch('/demo/dockerctl/api/compose/pull', {
      method: 'POST',
      bodyText: JSON.stringify({ stackName: 'media-stack' }),
    })
  ).json()) as { ok: boolean; composeStacks: Array<{ name: string; status?: string }> };
  assert.equal(dkPullStack.ok, true);
  assert.equal(dkPullStack.composeStacks.find((s) => s.name === 'media-stack')?.status, 'running');

  const dkDownKeepConfig = (await (
    await router.handleFetch('/demo/dockerctl/api/compose/down', {
      method: 'POST',
      bodyText: JSON.stringify({ stackName: 'media-stack', removeConfig: false }),
    })
  ).json()) as {
    ok: boolean;
    removedConfig: boolean;
    composeStacks: Array<{ name: string; status?: string; totalCount?: number }>;
  };
  assert.equal(dkDownKeepConfig.ok, true);
  assert.equal(dkDownKeepConfig.removedConfig, false);
  const emptyMediaStack = dkDownKeepConfig.composeStacks.find((s) => s.name === 'media-stack');
  assert.equal(emptyMediaStack?.status, 'empty');
  assert.equal(emptyMediaStack?.totalCount, 0);

  // start action only operates on existing containers and must not recreate removed containers
  const dkStartEmptyStack = (await (
    await router.handleFetch('/demo/dockerctl/api/compose/action', {
      method: 'POST',
      bodyText: JSON.stringify({ stackName: 'media-stack', action: 'start' }),
    })
  ).json()) as {
    ok: boolean;
    composeStacks: Array<{ name: string; status?: string; totalCount?: number }>;
  };
  assert.equal(dkStartEmptyStack.ok, true);
  assert.equal(
    dkStartEmptyStack.composeStacks.find((s) => s.name === 'media-stack')?.status,
    'empty',
  );

  // redeploy via POST /api/compose/up recreates containers and preserves masked secrets
  const dkRedeployStack = (await (
    await router.handleFetch('/demo/dockerctl/api/compose/up', {
      method: 'POST',
      bodyText: JSON.stringify({
        stackName: 'media-stack',
        env: [
          { key: 'IMMICH_PORT', value: '2283' },
          { key: 'TZ', value: 'Asia/Shanghai' },
          { key: 'DB_PASSWORD', value: '', keepExisting: true },
        ],
      }),
    })
  ).json()) as {
    ok: boolean;
    composeStacks: Array<{ name: string; status?: string; totalCount?: number }>;
  };
  assert.equal(dkRedeployStack.ok, true);
  const redeployedMedia = dkRedeployStack.composeStacks.find((s) => s.name === 'media-stack');
  assert.equal(redeployedMedia?.status, 'running');
  assert.ok((redeployedMedia?.totalCount ?? 0) >= 1);

  const dkDownStack = (await (
    await router.handleFetch('/demo/dockerctl/api/compose/down', {
      method: 'POST',
      bodyText: JSON.stringify({ stackName: 'home-automation', removeConfig: true }),
    })
  ).json()) as { ok: boolean; removedConfig: boolean; composeStacks: Array<{ name: string }> };
  assert.equal(dkDownStack.ok, true);
  assert.equal(dkDownStack.removedConfig, true);
  assert.ok(!dkDownStack.composeStacks.some((s) => s.name === 'home-automation'));

  const dkLogs100 = (await (
    await router.handleFetch('/demo/dockerctl/api/containers/logs?id=c-jellyfin&tail=100')
  ).json()) as { ok: boolean; containerId: string; logs: string; truncated: boolean; fetchedAt: string };
  assert.equal(dkLogs100.ok, true);
  assert.equal(dkLogs100.containerId, 'c-jellyfin');
  assert.equal(dkLogs100.logs.split('\n').length, 100);
  assert.equal(dkLogs100.truncated, false);
  assert.match(dkLogs100.fetchedAt, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/);
  assert.ok(dkLogs100.logs.includes('jellyfin-hw'));
  assert.ok(dkLogs100.logs.includes('Healthcheck passing'));

  const dkLogsTsSince = (await (
    await router.handleFetch(
      `/demo/dockerctl/api/containers/logs?id=c-jellyfin&tail=100&timestamps=1&since=${encodeURIComponent(dkLogs100.fetchedAt)}`,
    )
  ).json()) as { ok: boolean; logs: string; truncated: boolean; fetchedAt: string };
  assert.equal(dkLogsTsSince.ok, true);
  assert.ok(dkLogsTsSince.logs.includes('Incremental follow tick'));
  assert.match(dkLogsTsSince.logs, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z /);

  const dkLogs500 = (await (
    await router.handleFetch('/demo/dockerctl/api/containers/logs?id=c-jellyfin&tail=500')
  ).json()) as { ok: boolean; logs: string };
  assert.equal(dkLogs500.ok, true);
  assert.equal(dkLogs500.logs.split('\n').length, 500);

  const dkLogsBad = await router.handleFetch('/demo/dockerctl/api/containers/logs?id=c-jellyfin&tail=abc');
  assert.equal(dkLogsBad.status, 400);
  assert.equal(((await dkLogsBad.json()) as { errorCode?: string }).errorCode, 'INVALID_TAIL');

  const dkLogsBadTs = await router.handleFetch('/demo/dockerctl/api/containers/logs?id=c-jellyfin&timestamps=maybe');
  assert.equal(dkLogsBadTs.status, 400);
  assert.equal(((await dkLogsBadTs.json()) as { errorCode?: string }).errorCode, 'INVALID_TIMESTAMPS');

  const dkLogsBadSince = await router.handleFetch('/demo/dockerctl/api/containers/logs?id=c-jellyfin&since=--follow');
  assert.equal(dkLogsBadSince.status, 400);
  assert.equal(((await dkLogsBadSince.json()) as { errorCode?: string }).errorCode, 'INVALID_SINCE');

  const dkRemoveImg = (await (
    await router.handleFetch('/demo/dockerctl/api/images/remove', {
      method: 'POST',
      bodyText: JSON.stringify({ image: 'containrrr/watchtower:latest' }),
    })
  ).json()) as { ok: boolean; removedImage: string; images: Array<{ repository: string }> };
  assert.equal(dkRemoveImg.ok, true);
  assert.equal(dkRemoveImg.removedImage, 'containrrr/watchtower:latest');
  assert.ok(Array.isArray(dkRemoveImg.images));
  assert.ok(!dkRemoveImg.images.some((img) => img.repository === 'containrrr/watchtower'));

  // 3b. Docker: lightweight GET /api/host-privilege lifecycle, dynamic remaining seconds & expiry
  const hpInitRes = (await (await router.handleFetch('/demo/dockerctl/api/host-privilege')).json()) as {
    ok: boolean;
    hostPrivilege: { state: string; pendingCode: string; pendingRemainingSec: number };
  };
  assert.equal(hpInitRes.ok, true);
  assert.equal(hpInitRes.hostPrivilege.state, 'DISABLED');
  assert.equal(hpInitRes.hostPrivilege.pendingRemainingSec, 0);

  const realNow = Date.now;
  let fakeNow = realNow();
  Date.now = () => fakeNow;
  try {
    const hpReq = (await (
      await router.handleFetch('/demo/dockerctl/api/host-privilege/request', {
        method: 'POST',
        bodyText: '{}',
      })
    ).json()) as {
      ok: boolean;
      hostPrivilege: { state: string; pendingCode: string; pendingRemainingSec: number };
    };
    assert.equal(hpReq.ok, true);
    assert.equal(hpReq.hostPrivilege.state, 'PENDING');
    assert.ok(hpReq.hostPrivilege.pendingCode.length > 0);
    assert.equal(hpReq.hostPrivilege.pendingRemainingSec, 600);

    fakeNow += 125_000;
    const hpMid = (await (await router.handleFetch('/demo/dockerctl/api/host-privilege')).json()) as {
      ok: boolean;
      hostPrivilege: { state: string; pendingRemainingSec: number };
    };
    assert.equal(hpMid.hostPrivilege.state, 'PENDING');
    assert.equal(hpMid.hostPrivilege.pendingRemainingSec, 475);

    fakeNow += 480_000;
    const hpExpired = (await (await router.handleFetch('/demo/dockerctl/api/host-privilege')).json()) as {
      ok: boolean;
      hostPrivilege: { state: string; pendingCode: string; pendingRemainingSec: number };
    };
    assert.equal(hpExpired.hostPrivilege.state, 'DISABLED');
    assert.equal(hpExpired.hostPrivilege.pendingCode, '');
    assert.equal(hpExpired.hostPrivilege.pendingRemainingSec, 0);
  } finally {
    Date.now = realNow;
  }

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
