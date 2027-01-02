import assert from 'node:assert/strict';
import test from 'node:test';
import { DemoBackendRouter } from '../src/mocks/router.ts';

test('DeviceManager and Docker mocks answer interactive read/write APIs and honor abort/guards', async () => {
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
});
