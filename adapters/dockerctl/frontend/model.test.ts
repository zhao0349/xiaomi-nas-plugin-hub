import test from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import {
  DOCKER_RESTART_POLICY_OPTIONS,
  HOST_PRIVILEGE_ENDPOINTS,
  HOST_PRIVILEGE_RISK_ACK_TEXT,
  filterSelectedContainerIds,
  isProtectedDockerContainer,
  normalizeDockerComposeEnginePayload,
  normalizeDockerComposeStackDetail,
  normalizeDockerContainersList,
  normalizeDockerImagesList,
  normalizeDockerOverviewPayload,
  parseContainerUpgradeConfirmPayload,
  resolveDockerContainerRemoveEligibility,
  resolveDockerContainerUpgradeEligibility,
  resolveDockerContainersEmptyState,
  resolveDockerTabRefreshScope,
  sortDockerImages,
} from './model.ts';
import {
  buildDockerNetworkRemovePayload,
  normalizeDockerNetworksPayload,
  normalizeDockerVolumesPayload,
  validateDockerNetworkCreateInput,
  validateDockerVolumeCreateName,
} from './topologyModel.ts';
import {
  HOST_PRIVILEGE_PENDING_CALIBRATION_INTERVAL_MS,
  HOST_PRIVILEGE_PENDING_FOCUS_COOLDOWN_MS,
  HOST_PRIVILEGE_REQUEST_COUNTDOWN_SEC,
  HOST_PRIVILEGE_REVOKE_COUNTDOWN_SEC,
  buildHostPrivilegeChallengeTriplet,
  canSubmitHostPrivilegeRequest,
  canSubmitHostPrivilegeRevoke,
  computeChallengeRemainingSec,
  computeHostPrivilegePendingDeadlineMs,
  computeHostPrivilegePendingRemainingSec,
  normalizeDockerHostPrivilegeChallenge,
} from '../../../frontend/src/lib/hostPrivilegeChallenge.ts';
import {
  isHostPrivilegeChallengeInvalidatedError,
  needsNewComposeDigestConfirmation,
  normalizeDockerHostPrivilegePayload,
  parseHostPrivilegeConfirmPayload,
} from './hostPrivilegeModel.ts';
import { computeScrollTargetTop } from '../../../frontend/src/lib/pickerState.ts';
import { HostPrivilegeModals } from './HostPrivilegeModals.tsx';
import { DockerWorkbench } from './DockerWorkbench.tsx';

function assertNoDemoComparisonCopy(html: string, label: string) {
  for (const term of ['真实设备模式', '演示', '伪造', '演练']) {
    assert.ok(!html.includes(term), `${label} live HTML leaked demo-comparison term: ${term}`);
  }
}

test('Docker workbench protected aliases, Compose trust normalization, non-finite clamp, and SSR', () => {
  assert.equal(isProtectedDockerContainer('miot_central'), true);
  assert.equal(isProtectedDockerContainer('sidecar, MIOT_CENTRAL '), true);
  assert.equal(isProtectedDockerContainer('helper, jellyfin'), false);
  assert.equal(DOCKER_RESTART_POLICY_OPTIONS.length, 4);

  const images = [
    { id: '1', repository: 'jellyfin/jellyfin', tag: 'latest', sizeText: '1.1 GB', pulledAtMs: 200, createdAtMs: 150, pulledAtLabel: '', createdAtLabel: '', inUse: true },
    { id: '2', repository: 'linuxserver/qbittorrent', tag: 'latest', sizeText: '420 MB', pulledAtMs: 500, createdAtMs: 100, pulledAtLabel: '', createdAtLabel: '', inUse: true },
  ];
  assert.equal(sortDockerImages(images, 'pulled_desc')[0].id, '2');
  assert.equal(sortDockerImages(images, 'pulled_asc')[0].id, '1');
  assert.equal(sortDockerImages(images, 'created_desc')[0].id, '1');

  assert.equal(resolveDockerTabRefreshScope('images', false), 'overview');
  assert.equal(resolveDockerTabRefreshScope('volumes', false), 'overview');
  assert.equal(resolveDockerTabRefreshScope('images', true), 'images');
  assert.equal(resolveDockerTabRefreshScope('volumes', true), 'topology');
  assert.equal(resolveDockerTabRefreshScope('containers', true), 'overview');
  assert.equal(resolveDockerTabRefreshScope('compose', true), 'overview');
  assert.equal(normalizeDockerContainersList(null), null);
  assert.equal(normalizeDockerContainersList('bad'), null);
  const normContainers = normalizeDockerContainersList([
    { id: 'c1', name: 'web1', image: 'nginx:1.25', state: 'running', cpuPercent: Number.NaN },
  ]);
  assert.ok(normContainers !== null);
  assert.equal(normContainers[0].cpuPercent, 0);
  assert.equal(normalizeDockerImagesList(undefined), null);
  const normImages = normalizeDockerImagesList([
    { id: 'sha256:9', repository: 'nginx', tag: '1.25', pulledAtMs: Number.POSITIVE_INFINITY },
  ]);
  assert.ok(normImages !== null);
  assert.equal(normImages[0].pulledAtMs, 0);

  assert.equal(normalizeDockerOverviewPayload({ containers: [{ state: 'paused' }] })?.containers[0].state, 'paused');
  assert.equal(normalizeDockerOverviewPayload(null), null);
  const clamped = normalizeDockerOverviewPayload({
    containers: [{ id: 'c1', name: 'web1', image: 'nginx:1.25', state: 'restarting', cpuPercent: Number.NaN }],
    images: [{ id: 'sha256:1', repository: 'nginx', tag: '1.25', pulledAtMs: Number.POSITIVE_INFINITY, createdAtMs: Number.NaN }],
    composeStacks: [{ name: 'media-stack', updatedAt: Number.NaN, pendingUpdate: true }],
    unconfirmedComposeDeployments: [{ name: 'fresh-stack', kind: 'create', updatedAt: Number.POSITIVE_INFINITY }],
  });
  assert.ok(clamped !== null);
  assert.equal(clamped.containers[0].state, 'restarting');
  assert.equal(clamped.containers[0].cpuPercent, 0);
  assert.equal(clamped.images[0].pulledAtMs, 0);
  assert.equal(clamped.composeStacks[0].updatedAt, 0);

  const untrusted = normalizeDockerComposeEnginePayload({
    available: false, source: 'missing', version: '', managedInstalled: true, managedTrusted: false,
    managedDigestTrustSource: 'host_privileged_recorded_sha256', managedRequiresHostPrivilege: true,
    managedUntrustedReason: '受管 Compose 二进制 SHA-256 未匹配官方可信摘要', canUninstallManaged: true, binaryPath: '', managedBinaryPath: '/data/plugin/dockerctl/bin/docker-compose',
  });
  assert.equal(untrusted?.managedTrusted, false);
  assert.equal(untrusted?.canUninstallManaged, true);
  assert.equal(untrusted?.managedDigestTrustSource, 'host_privileged_recorded_sha256');
  assert.equal(untrusted?.managedRequiresHostPrivilege, true);

  const hpDisabled = normalizeDockerHostPrivilegePayload({ state: 'DISABLED', enabled: false });
  const hpPending = normalizeDockerHostPrivilegePayload({
    state: 'PENDING',
    enabled: false,
    pendingCode: 'ABCD1234',
    pendingRemainingSec: 590,
    sshApproveCommand: 'python3 /data/plugin/dockerctl/current/server.py host-privilege approve --code ABCD1234',
  });
  const hpEnabled = normalizeDockerHostPrivilegePayload({
    state: 'ENABLED',
    enabled: true,
    enabledVia: 'ssh_approve',
    expiresAtMs: null,
    sshRequestCommand: 'python3 /data/plugin/dockerctl/current/server.py host-privilege request',
    sshRevokeCommand: 'python3 /data/plugin/dockerctl/current/server.py host-privilege revoke',
  });
  const hpLegacyVia = normalizeDockerHostPrivilegePayload({
    state: 'ENABLED',
    enabled: true,
    enabledVia: 'ssh_enable',
  });
  assert.equal(hpDisabled?.state, 'DISABLED');
  assert.equal(hpPending?.pendingCode, 'ABCD1234');
  assert.equal(hpEnabled?.enabled, true);
  assert.equal(hpEnabled?.enabledVia, 'ssh_approve');
  assert.equal(hpEnabled?.sshRequestCommand, 'python3 /data/plugin/dockerctl/current/server.py host-privilege request');
  assert.equal(hpLegacyVia?.enabledVia, null);

  assert.equal(HOST_PRIVILEGE_REQUEST_COUNTDOWN_SEC, 3);
  assert.equal(HOST_PRIVILEGE_REVOKE_COUNTDOWN_SEC, 1);
  assert.ok(HOST_PRIVILEGE_PENDING_CALIBRATION_INTERVAL_MS >= 15_000);
  assert.ok(HOST_PRIVILEGE_PENDING_FOCUS_COOLDOWN_MS >= 1_000);

  // Relative pending countdown ignores skewed server absolute timestamps.
  const baseReceivedMs = 1_700_000_000_000;
  const skewedBehindDeadline = computeHostPrivilegePendingDeadlineMs(
    { state: 'PENDING', pendingRemainingSec: 590.9 },
    baseReceivedMs,
  );
  assert.equal(skewedBehindDeadline, baseReceivedMs + 590_000);
  assert.equal(computeHostPrivilegePendingRemainingSec(baseReceivedMs, skewedBehindDeadline), 590);
  assert.equal(computeHostPrivilegePendingRemainingSec(baseReceivedMs + 1_000, skewedBehindDeadline), 589);
  assert.equal(computeHostPrivilegePendingRemainingSec(baseReceivedMs + 589_001, skewedBehindDeadline), 1);
  assert.equal(computeHostPrivilegePendingRemainingSec(baseReceivedMs + 590_000, skewedBehindDeadline), 0);
  assert.equal(computeHostPrivilegePendingRemainingSec(baseReceivedMs + 600_000, skewedBehindDeadline), 0);
  assert.equal(computeHostPrivilegePendingRemainingSec(baseReceivedMs, null), 0);
  assert.equal(computeHostPrivilegePendingDeadlineMs({ state: 'DISABLED', pendingRemainingSec: 590 }, baseReceivedMs), null);
  assert.equal(computeHostPrivilegePendingDeadlineMs({ state: 'ENABLED', pendingRemainingSec: 590 }, baseReceivedMs), null);
  assert.equal(computeHostPrivilegePendingDeadlineMs({ state: 'PENDING', pendingRemainingSec: 0 }, baseReceivedMs), null);
  assert.equal(computeHostPrivilegePendingDeadlineMs(null, baseReceivedMs), null);

  const reqChallenge = normalizeDockerHostPrivilegeChallenge(
    {
      kind: 'request',
      challengeId: '11111111-2222-4333-8444-555555555555',
      nonce: 'a'.repeat(64),
      issuedAtMs: 1_700_000_000_000,
      expiresAtMs: 1_700_000_300_000,
      ttlSec: 300,
      minDelaySec: 3,
    },
    'request',
  );
  assert.ok(reqChallenge !== null);
  assert.deepEqual(buildHostPrivilegeChallengeTriplet(reqChallenge), {
    challengeId: '11111111-2222-4333-8444-555555555555',
    nonce: 'a'.repeat(64),
    issuedAtMs: 1_700_000_000_000,
  });
  assert.equal(
    normalizeDockerHostPrivilegeChallenge({ ...reqChallenge, kind: 'revoke' }, 'request'),
    null,
  );
  assert.equal(
    normalizeDockerHostPrivilegeChallenge({ ...reqChallenge, nonce: '' }, 'request'),
    null,
  );
  assert.equal(
    normalizeDockerHostPrivilegeChallenge({ ...reqChallenge, ttlSec: 0 }, 'request'),
    null,
  );

  assert.equal(isHostPrivilegeChallengeInvalidatedError('HOST_PRIVILEGE_CHALLENGE_INVALID'), true);
  assert.equal(isHostPrivilegeChallengeInvalidatedError('HOST_PRIVILEGE_CHALLENGE_EXPIRED'), true);
  for (const code of ['ALREADY_PENDING', 'ALREADY_ENABLED', 'NOT_ENABLED']) {
    assert.equal(isHostPrivilegeChallengeInvalidatedError('HOST_PRIVILEGE_' + code), true);
  }
  assert.equal(isHostPrivilegeChallengeInvalidatedError('HOST_PRIVILEGE_CONFIRMATION_REQUIRED'), false);
  assert.equal(isHostPrivilegeChallengeInvalidatedError('HOST_PRIVILEGE_COUNTDOWN_NOT_ELAPSED'), false);
  assert.equal(computeChallengeRemainingSec(10_000, 12_100), 3);
  assert.equal(computeChallengeRemainingSec(13_000, 12_100), 0);

  const baseReqGate = {
    hasChallenge: true,
    invalidated: false,
    expired: false,
    countdownRemainingSec: 0,
    checkboxChecked: true,
    confirmAcked: true,
    confirmSending: false,
    submitting: false,
  };
  assert.equal(canSubmitHostPrivilegeRequest(baseReqGate), true);
  assert.equal(canSubmitHostPrivilegeRequest({ ...baseReqGate, countdownRemainingSec: 1 }), false);
  assert.equal(canSubmitHostPrivilegeRequest({ ...baseReqGate, checkboxChecked: false }), false);
  assert.equal(canSubmitHostPrivilegeRequest({ ...baseReqGate, confirmAcked: false }), false);
  assert.equal(canSubmitHostPrivilegeRequest({ ...baseReqGate, invalidated: true }), false);
  assert.equal(canSubmitHostPrivilegeRequest({ ...baseReqGate, expired: true }), false);

  assert.equal(
    canSubmitHostPrivilegeRevoke({
      hasChallenge: true,
      invalidated: false,
      expired: false,
      countdownRemainingSec: 0,
      submitting: false,
    }),
    true,
  );
  assert.equal(
    canSubmitHostPrivilegeRevoke({
      hasChallenge: true,
      invalidated: false,
      expired: false,
      countdownRemainingSec: 1,
      submitting: false,
    }),
    false,
  );
  assert.equal(
    canSubmitHostPrivilegeRevoke({
      hasChallenge: true,
      invalidated: true,
      expired: false,
      countdownRemainingSec: 0,
      submitting: false,
    }),
    false,
  );

  const parsedConfirm = parseHostPrivilegeConfirmPayload(
    {
      errorCode: 'HOST_PRIVILEGE_CONFIRM_REQUIRED',
      actionKind: 'compose_engine_install',
      error: '需要确认自定义 Compose 二进制',
      actualSha256: 'a'.repeat(64),
      digestTrustSource: 'host_privileged_recorded_sha256',
      findings: [{ category: 'custom_compose_binary', title: '自定义二进制', summary: '仅防篡改', items: ['url'], highRisk: true }],
    },
    'compose_engine_install',
  );
  assert.equal(parsedConfirm?.actionKind, 'compose_engine_install');
  assert.equal(parsedConfirm?.actualSha256, 'a'.repeat(64));
  assert.equal(parsedConfirm?.findings.length, 1);

  const liveEmpty = renderToStaticMarkup(React.createElement(DockerWorkbench));
  assertNoDemoComparisonCopy(liveEmpty, 'DockerWorkbench');
  assert.ok(liveEmpty.includes('data-testid="docker-live-empty-state"'));
  assert.ok(!liveEmpty.includes('jellyfin-hw'));
  assert.ok(!liveEmpty.includes('data-testid="docker-host-privilege-banner"'));
  assert.equal(resolveDockerContainersEmptyState(true).state, 'verified_empty');
  assert.ok(renderToStaticMarkup(React.createElement(DockerWorkbench, { initialLiveSnapshot: { containers: [], hostPrivilege: hpDisabled } })).includes('0 / 0'));
  assert.ok(!renderToStaticMarkup(React.createElement(DockerWorkbench, { initialLiveSnapshot: { containers: [], hostPrivilege: hpDisabled } })).includes('data-testid="docker-host-privilege-banner"'));
  const pendingHtml = renderToStaticMarkup(React.createElement(DockerWorkbench, { initialLiveSnapshot: { containers: [], hostPrivilege: hpPending } }));
  assert.ok(pendingHtml.includes('data-testid="docker-host-privilege-banner"'));
  assert.ok(pendingHtml.includes('data-testid="docker-host-privilege-pending-countdown"'));
  assert.ok(pendingHtml.includes('剩余有效期 590 秒'));
  assert.ok(pendingHtml.includes('data-testid="docker-host-privilege-refresh-btn"'));
  assert.ok(pendingHtml.includes('class="hg-modal-warn-box"'));
  assert.ok(pendingHtml.includes('tabindex="-1"'));
  assert.ok(pendingHtml.includes('hg-host-priv-code-chip'));
  assert.ok(pendingHtml.includes('hg-host-priv-cmd-code'));
  assert.ok(pendingHtml.includes('ABCD1234'));
  const pendingExpiredHtml = renderToStaticMarkup(
    React.createElement(DockerWorkbench, {
      initialLiveSnapshot: {
        containers: [],
        hostPrivilege: { ...hpPending!, pendingRemainingSec: 0 },
      },
    }),
  );
  assert.ok(pendingExpiredHtml.includes('授权码可能已过期，请刷新状态或重新申请'));
  const pendingFractionHtml = renderToStaticMarkup(
    React.createElement(DockerWorkbench, {
      initialLiveSnapshot: {
        containers: [],
        hostPrivilege: { ...hpPending!, pendingRemainingSec: 590.9 },
      },
    }),
  );
  assert.ok(pendingFractionHtml.includes('剩余有效期 590 秒'));
  assert.ok(!pendingFractionHtml.includes('590.9'));
  const enabledHtml = renderToStaticMarkup(React.createElement(DockerWorkbench, { initialLiveSnapshot: { containers: [], hostPrivilege: hpEnabled } }));
  assert.ok(enabledHtml.includes('data-testid="docker-host-privilege-banner"'));
  assert.ok(enabledHtml.includes('class="hg-modal-danger-box"'));
  assert.ok(enabledHtml.includes('data-testid="docker-host-privilege-revoke-btn"'));
  assert.equal(
    computeScrollTargetTop({ elementTop: -320, containerTop: 0, currentScrollTop: 520, stickyHeaderHeight: 60, gapPx: 14 }),
    126,
  );
  assert.equal(
    computeScrollTargetTop({ elementTop: -260, containerTop: 44, currentScrollTop: 480, stickyHeaderHeight: 56, gapPx: 14 }),
    106,
  );
  assert.equal(
    computeScrollTargetTop({ elementTop: 50, containerTop: 0, currentScrollTop: 0, stickyHeaderHeight: 60, gapPx: 14 }),
    0,
  );
  assert.ok(renderToStaticMarkup(React.createElement(DockerWorkbench, { initialLiveSnapshot: clamped })).includes('data-testid="docker-unconfirmed-compose-banner"'));
  const dockerProtectedHtml = renderToStaticMarkup(
    React.createElement(DockerWorkbench, {
      initialLiveSnapshot: {
        containers: [
          {
            id: 'c-miot-central',
            name: 'miot_central',
            image: 'registry.mi.com/nas/miot-central:2.4.1',
            state: 'running',
            statusText: '运行中 · 已持续 18 天',
            ports: '127.0.0.1:8123->8123/tcp',
            cpuPercent: 1.8,
            memoryText: '148 MB',
            restartPolicy: 'always',
            protectedSystem: true,
          },
        ],
      },
    }),
  );
  assert.ok(dockerProtectedHtml.includes('data-testid="docker-container-row-miot_central"'));
  assert.match(
    dockerProtectedHtml,
    /<button[^>]*type="button"[^>]*data-testid="docker-miot-protected-badge"[^>]*>系统核心<\/button>/,
  );
  assert.ok(!dockerProtectedHtml.includes('title="小米 NAS 系统核心容器，禁止停止或删除"'));
  assert.ok(!dockerProtectedHtml.includes('系统核心容器 · 禁止停止或删除'));

  const topoOverview = normalizeDockerOverviewPayload({
    containers: [],
    volumes: [{ name: 'miot_data', driver: 'local', mountpoint: '/var/lib/docker/volumes/miot_data/_data', containers: ['miot_central'], protected: true, protectedReason: '原厂容器 miot_central 使用此卷' }],
    networks: [{ id: 'a'.repeat(64), name: 'media_net', driver: 'bridge', subnet: '172.28.0.0/16', gateway: '172.28.0.1', internal: true, containers: [], inUse: false, protected: false, protectedReason: '' }],
  });
  assert.equal(topoOverview?.volumes.length, 1);
  assert.equal(topoOverview?.volumes[0].inUse, true);
  assert.equal(topoOverview?.networks.length, 1);
  assert.equal(topoOverview?.networks[0].internal, true);
  assert.equal(normalizeDockerVolumesPayload(null).length, 0);
  assert.equal(normalizeDockerNetworksPayload([{ name: 'fallback_net' }])[0].name, 'fallback_net');
  assert.deepEqual(buildDockerNetworkRemovePayload({ id: 'A'.repeat(64), name: 'dup' }), { id: 'a'.repeat(64) });
  assert.deepEqual(buildDockerNetworkRemovePayload({ id: 'short', name: 'media_net' }), { name: 'media_net' });
  assert.equal(validateDockerVolumeCreateName('ok_vol-1.0'), null);
  assert.notEqual(validateDockerVolumeCreateName('-bad'), null);
  assert.equal(validateDockerNetworkCreateInput({ name: 'media_net', subnet: '172.28.0.0/16', gateway: '172.28.0.1' }), null);
  assert.notEqual(validateDockerNetworkCreateInput({ name: 'miot_internal', subnet: '', gateway: '' }), null);
  assert.notEqual(validateDockerNetworkCreateInput({ name: 'media_net', subnet: '', gateway: '172.28.0.1' }), null);
  assert.notEqual(validateDockerNetworkCreateInput({ name: 'media_net', subnet: '172.28.0.1/16', gateway: '' }), null);
  assert.notEqual(validateDockerNetworkCreateInput({ name: 'media_net', subnet: '172.28.0.0/24', gateway: '172.29.0.1' }), null);
});


test('Docker container upgrade eligibility, pending recovery overview normalization, and SSR', () => {
  const overview = normalizeDockerOverviewPayload({
    containers: [
      { id: 'c1', name: 'miot_central', image: 'mi:1', state: 'running', restartPolicy: 'always', protectedSystem: true },
      { id: 'c2', name: 'xiaomi-hub-qbittorrent', image: 'qb:5', state: 'running', restartPolicy: 'unless-stopped', managedByHub: true },
      { id: 'c3', name: 'immich-web', image: 'immich:1', state: 'running', restartPolicy: 'unless-stopped', composeProject: 'media' },
      { id: 'c4', name: 'portainer', image: 'portainer/portainer-ce:lts', state: 'running', restartPolicy: 'always' },
    ],
    pendingContainerUpgrades: [
      {
        transactionId: 'dk-upg-aabbcc112233',
        containerName: 'portainer',
        originalImage: 'portainer/portainer-ce:lts',
        targetImage: 'portainer/portainer-ce:2.21.5',
        backupContainerName: 'portainer-upgrade-bak-eeeeee',
        originalContainerId: 'e'.repeat(64),
        newContainerId: 'f'.repeat(64),
        wasRunning: true,
        stage: 'verifying',
        updatedAtMs: 1762600000000,
        backupExists: true,
        newContainerExists: true,
        newContainerState: 'paused',
        canRollback: true,
        canFinalize: true,
        lastError: '',
      },
      { transactionId: 'dk-upg-000000000002', containerName: 'unverified', inspectUnknown: true,
        canRollback: false, canFinalize: false },
    ],
  });
  assert.ok(overview !== null);
  assert.equal(overview.containers[0].upgradeSupported, false);
  assert.equal(overview.containers[1].managedByHub, true);
  assert.equal(overview.containers[1].upgradeSupported, false);
  assert.equal(overview.containers[2].composeProject, 'media');
  assert.equal(overview.containers[2].upgradeSupported, false);
  assert.equal(overview.containers[3].upgradeSupported, true);
  assert.equal(overview.pendingContainerUpgrades.length, 2);
  assert.equal(overview.pendingContainerUpgrades[0].inspectUnknown, false);
  assert.equal(overview.pendingContainerUpgrades[0].canRollback, true);

  assert.equal(
    resolveDockerContainerUpgradeEligibility({ name: 'portainer-upgrade-bak-123456' }).supported,
    false,
  );
  const confirm = parseContainerUpgradeConfirmPayload({
    errorCode: 'UPGRADE_HIGH_RISK_CONFIRM_REQUIRED',
    containerId: 'eeee',
    containerName: 'portainer',
    targetImage: 'portainer/portainer-ce:2.21.5',
    findings: [{ category: 'host_bind_mounts', title: '宿主机路径挂载', summary: 'socket', items: ['/var/run/docker.sock'], highRisk: true }],
  });
  assert.ok(confirm !== null);
  assert.equal(confirm.findings[0].items[0], '/var/run/docker.sock');

  const html = renderToStaticMarkup(
    React.createElement(DockerWorkbench, {
      initialLiveSnapshot: {
        containers: overview.containers,
        pendingContainerUpgrades: overview.pendingContainerUpgrades,
      },
    }),
  );
  assert.ok(html.includes('data-testid="docker-pending-upgrades-banner"'));
  assert.ok(html.includes('暂时无法确认容器状态，请刷新后重试。'));
  assert.doesNotMatch(html, /缺失|不存在/);
  for (const action of ['rollback', 'finalize']) {
    assert.match(html, new RegExp('<button[^>]*disabled=""[^>]*data-testid="docker-recover-' +
      action + '-dk-upg-000000000002"'));
  }
  assert.ok(html.includes('仍保留已暂停的新容器，删除旧备份'));
  assert.ok(html.includes('data-testid="docker-recover-rollback-dk-upg-aabbcc112233"'));
  assert.ok(html.includes('data-testid="docker-recover-finalize-dk-upg-aabbcc112233"'));
  assert.ok(html.includes('data-testid="docker-upgrade-btn-portainer"'));
  assert.ok(html.includes('data-testid="docker-managed-badge-xiaomi-hub-qbittorrent"'));
  assert.ok(html.includes('data-testid="docker-compose-badge-immich-web"'));
  // Compose container should expose an enabled "管理栈" navigation button instead of a disabled upgrade button
  assert.match(
    html,
    /<button(?![^>]*\bdisabled\b)[^>]*data-testid="docker-upgrade-btn-immich-web"[^>]*>.*?<span>管理栈<\/span><\/button>/,
  );

  // Enriched composeStacks & GET /api/compose/stack detail normalizer
  const enrichedOverview = normalizeDockerOverviewPayload({
    containers: [],
    composeStacks: [
      {
        name: 'media-stack',
        updatedAt: 1762600000,
        status: 'partial',
        serviceCount: 2,
        runningCount: 1,
        totalCount: 2,
        hasEnv: true,
        envCount: 3,
        containers: [
          { id: 'c1', name: 'media-stack-web-1', image: 'nginx:alpine', state: 'running', statusText: 'Up 1h' },
          { id: 'c2', name: 'media-stack-db-1', image: 'postgres:16', state: 'exited', statusText: 'Exited' },
        ],
      },
    ],
  });
  assert.ok(enrichedOverview);
  assert.equal(enrichedOverview.composeStacks[0].status, 'partial');
  assert.equal(enrichedOverview.composeStacks[0].serviceCount, 2);
  assert.equal(enrichedOverview.composeStacks[0].runningCount, 1);
  assert.equal(enrichedOverview.composeStacks[0].totalCount, 2);
  assert.equal(enrichedOverview.composeStacks[0].hasEnv, true);
  assert.equal(enrichedOverview.composeStacks[0].envCount, 3);
  assert.equal(enrichedOverview.composeStacks[0].containers?.length, 2);

  const stackDetail = normalizeDockerComposeStackDetail({
    stack: { name: 'media-stack', updatedAt: 1762600000, status: 'running', serviceCount: 1, runningCount: 1, totalCount: 1, hasEnv: true, envCount: 2 },
    yaml: 'services:\n  app:\n    image: nginx:alpine\n',
    hasSourceYaml: true,
    env: [
      { key: 'APP_PORT', value: '8080', secret: false, masked: false },
      { key: 'DB_PASSWORD', value: '', secret: true, masked: true },
    ],
    pendingUpdate: false,
  });
  assert.ok(stackDetail);
  assert.equal(stackDetail.stack.name, 'media-stack');
  assert.equal(stackDetail.env.length, 2);
  assert.equal(stackDetail.env[1].secret, true);
  assert.equal(stackDetail.env[1].masked, true);

  const pullConfirm = parseHostPrivilegeConfirmPayload(
    {
      errorCode: 'HOST_PRIVILEGE_CONFIRM_REQUIRED',
      actionKind: 'compose_pull',
      warning: '宿主级权限二次确认',
      findings: [{ category: 'host_network', title: '宿主机网络', items: ['web: network_mode: host'] }],
    },
    'compose_pull',
  );
  assert.ok(pullConfirm);
  assert.equal(pullConfirm.actionKind, 'compose_pull');

  // Container remove eligibility & protected restart SSR button states
  assert.deepEqual(
    resolveDockerContainerRemoveEligibility({
      name: 'miot_central',
      state: 'exited',
      protectedSystem: true,
    }),
    { allowed: false, reason: '系统核心容器 miot_central 受保护，禁止删除' },
  );
  assert.equal(
    resolveDockerContainerRemoveEligibility({
      name: 'jellyfin-hw',
      state: 'running',
    }).allowed,
    false,
  );
  assert.equal(
    resolveDockerContainerRemoveEligibility({
      name: 'immich-web',
      state: 'restarting',
    }).allowed,
    false,
  );
  assert.deepEqual(
    resolveDockerContainerRemoveEligibility({
      name: 'watchtower-once',
      state: 'exited',
    }),
    { allowed: true, reason: '' },
  );
  assert.equal(
    resolveDockerContainerRemoveEligibility({
      name: 'xiaomi-hub-qbittorrent',
      state: 'exited',
      managedByHub: true,
    }).allowed,
    true,
  );

  const opsSsrHtml = renderToStaticMarkup(
    React.createElement(DockerWorkbench, {
      initialLiveSnapshot: {
        containers: [
          {
            id: 'c-miot-central',
            name: 'miot_central',
            image: 'registry.mi.com/nas/miot-central:2.4.1',
            state: 'running',
            statusText: '运行中',
            ports: 'host',
            cpuPercent: 1.5,
            memoryText: '128 MB',
            restartPolicy: 'always',
            protectedSystem: true,
          },
          {
            id: 'c-jellyfin',
            name: 'jellyfin-hw',
            image: 'jellyfin/jellyfin:10.9.11',
            state: 'running',
            statusText: '运行中',
            ports: '8096',
            cpuPercent: 8.0,
            memoryText: '512 MB',
            restartPolicy: 'unless-stopped',
          },
          {
            id: 'c-watchtower',
            name: 'watchtower-once',
            image: 'containrrr/watchtower:latest',
            state: 'exited',
            statusText: '已停止',
            ports: '无端口映射',
            cpuPercent: 0,
            memoryText: '0 MB',
            restartPolicy: 'no',
          },
        ],
      },
    }),
  );
  const buttonTagByTestId = (testId: string) => {
    const m = opsSsrHtml.match(new RegExp(`<button[^>]*data-testid="${testId}"[^>]*>`));
    assert.ok(m, `missing button ${testId}`);
    return m[0];
  };
  assert.ok(!/\bdisabled(?:=|\b)/.test(buttonTagByTestId('docker-protected-restart-btn-miot_central')));
  assert.ok(/\bdisabled(?:=|\b)/.test(buttonTagByTestId('docker-toggle-btn-miot_central')));
  assert.ok(/\bdisabled(?:=|\b)/.test(buttonTagByTestId('docker-remove-container-btn-miot_central')));
  assert.ok(/\bdisabled(?:=|\b)/.test(buttonTagByTestId('docker-remove-container-btn-jellyfin-hw')));
  assert.ok(!/\bdisabled(?:=|\b)/.test(buttonTagByTestId('docker-remove-container-btn-watchtower-once')));
});


test('only a changed recorded custom Compose digest reopens a confirmed challenge', () => {
  const challenge = parseHostPrivilegeConfirmPayload({
    errorCode: 'HOST_PRIVILEGE_CONFIRM_REQUIRED', actionKind: 'compose_engine_install', sourceMode: 'custom',
    digestTrustSource: 'host_privileged_recorded_sha256', actualSha256: 'b'.repeat(64),
  }, 'compose_engine_install')!;
  assert.equal(needsNewComposeDigestConfirmation(challenge, 'a'.repeat(64)), true);
  assert.equal(needsNewComposeDigestConfirmation(challenge, 'b'.repeat(64)), false);
  assert.equal(needsNewComposeDigestConfirmation({ ...challenge, actionKind: 'compose_up' }, 'a'.repeat(64)), false);
});



test('Host-privilege endpoint registry and HostPrivilegeModals render risk acknowledgment without legacy SSH enable commands', () => {
  assert.equal(HOST_PRIVILEGE_ENDPOINTS.status, '/api/host-privilege');
  assert.equal(HOST_PRIVILEGE_ENDPOINTS.requestInit, '/api/host-privilege/request/init');
  assert.equal(HOST_PRIVILEGE_ENDPOINTS.requestConfirm, '/api/host-privilege/request/confirm');
  assert.equal(HOST_PRIVILEGE_ENDPOINTS.requestCancel, '/api/host-privilege/request/cancel');
  assert.equal(HOST_PRIVILEGE_ENDPOINTS.revokeInit, '/api/host-privilege/revoke/init');
  assert.equal(HOST_PRIVILEGE_ENDPOINTS.revokeCancel, '/api/host-privilege/revoke/cancel');
  assert.equal(HOST_PRIVILEGE_ENDPOINTS.pendingCancel, '/api/host-privilege/pending/cancel');
  assert.equal(
    HOST_PRIVILEGE_RISK_ACK_TEXT,
    '我已理解启用后会产生的权限变化，知晓该操作可能带来的风险，并自愿承担由此可能导致的不利后果',
  );

  const html = renderToStaticMarkup(
    React.createElement(HostPrivilegeModals, {
      requestModal: {
        open: true,
        loading: false,
        challenge: null,
        countdownEndMs: 0,
        expireAtMs: 0,
        countdownRemainingSec: 0,
        expired: false,
        invalidated: false,
        submitting: false,
        error: null,
        checkboxChecked: false,
        confirmSending: false,
        confirmAcked: false,
      },
      revokeModal: {
        open: false,
        loading: false,
        challenge: null,
        countdownEndMs: 0,
        expireAtMs: 0,
        countdownRemainingSec: 0,
        expired: false,
        invalidated: false,
        submitting: false,
        error: null,
        triggerElementId: undefined,
      },
      confirmState: null,
      composeCustomUrl: '',
      mutationBusy: false,
      onCloseRequestModal: () => undefined,
      onRequestCheckboxChange: () => undefined,
      onSubmitRequest: () => undefined,
      onCloseRevokeModal: () => undefined,
      onSubmitRevoke: () => undefined,
      onCloseConfirmModal: () => undefined,
      onConfirmHostPrivilegeSubmit: () => undefined,
    }),
  );
  assert.ok(html.includes(HOST_PRIVILEGE_RISK_ACK_TEXT));
  assert.ok(!html.includes('sshEnableCommand'));
  assert.ok(!html.includes('复制 SSH enable 命令'));
});

test('filterSelectedContainerIds prunes invisible selections when switching Compose stack filter', () => {
  const containers = [
    {
      id: 'c1',
      name: 'jellyfin',
      image: 'jellyfin/jellyfin:latest',
      state: 'running' as const,
      statusText: 'Up',
      ports: '8096',
      cpuPercent: 1,
      memoryText: '200 MB',
      restartPolicy: 'unless-stopped' as const,
      composeProject: 'media-stack',
    },
    {
      id: 'c2',
      name: 'homeassistant',
      image: 'ghcr.io/home-assistant/home-assistant:stable',
      state: 'running' as const,
      statusText: 'Up',
      ports: '8123',
      cpuPercent: 2,
      memoryText: '300 MB',
      restartPolicy: 'unless-stopped' as const,
      composeProject: 'home-automation',
    },
  ];
  assert.deepEqual(filterSelectedContainerIds(['c1', 'c2'], containers, null), ['c1', 'c2']);
  assert.deepEqual(filterSelectedContainerIds(['c1', 'c2'], containers, 'media-stack'), ['c1']);
  assert.deepEqual(filterSelectedContainerIds(['c1'], containers, 'home-automation'), []);
  assert.deepEqual(filterSelectedContainerIds(['c1', 'missing'], containers, null), ['c1']);
});
