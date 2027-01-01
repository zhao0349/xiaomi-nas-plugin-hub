import test from 'node:test';
import assert from 'node:assert/strict';
import {
  buildDockerComposeStackRows,
  filterSelectedContainerIds,
  formatComposeStackUpdatedAt,
  isDockerComposeEngineHealthy,
  resolveDockerComposeEnginePresentation,
  shouldConfirmComposeStackNameSwitch,
} from './composeModel.ts';

test('isDockerComposeEngineHealthy and resolveDockerComposeEnginePresentation separate active engine availability from managed copy state', () => {
  const managedReady = {
    available: true,
    source: 'managed_binary' as const,
    version: 'v2.40.3',
    binaryPath: '/data/plugin/dockerctl/bin/docker-compose',
    managedInstalled: true,
    managedBinaryPath: '/data/plugin/dockerctl/bin/docker-compose',
    managedTrusted: true,
    canUninstallManaged: true,
    defaultRelease: { version: 'v2.40.3', url: 'https://example.com', sha256: 'abc' },
  };
  assert.equal(isDockerComposeEngineHealthy(managedReady, false), true);
  assert.equal(isDockerComposeEngineHealthy(managedReady, true), false);
  assert.equal(isDockerComposeEngineHealthy(null, false), false);
  assert.equal(isDockerComposeEngineHealthy({ ...managedReady, available: false }, false), false);
  assert.equal(isDockerComposeEngineHealthy({ ...managedReady, managedTrusted: false }, false), false);

  // Native plugin available while managed copy is NOT installed (backend sets managedTrusted=false)
  const nativeWithoutManaged = {
    ...managedReady,
    available: true,
    source: 'native_plugin' as const,
    version: 'v2.32.4',
    binaryPath: '/usr/libexec/docker/cli-plugins/docker-compose',
    managedInstalled: false,
    managedTrusted: false,
    canUninstallManaged: false,
  };
  assert.equal(isDockerComposeEngineHealthy(nativeWithoutManaged, false), true);
  const nativePres = resolveDockerComposeEnginePresentation(nativeWithoutManaged, true);
  assert.equal(nativePres.activeAvailable, true);
  assert.equal(nativePres.statusBadge.label, '● 已就绪');
  assert.equal(nativePres.statusBadge.tone, 'hg-pill-ok');
  assert.equal(nativePres.activeEngineLabel, '原生插件 · v2.32.4');
  assert.equal(nativePres.managedCopyLabel, '受管副本：未安装');
  assert.equal(nativePres.managedCopyUntrusted, false);

  // External binary available while managed copy is NOT installed
  const externalWithoutManaged = {
    ...nativeWithoutManaged,
    source: 'external_binary' as const,
    binaryPath: '/usr/local/bin/docker-compose',
  };
  assert.equal(isDockerComposeEngineHealthy(externalWithoutManaged, false), true);
  const extPres = resolveDockerComposeEnginePresentation(externalWithoutManaged, true);
  assert.equal(extPres.activeAvailable, true);
  assert.equal(extPres.statusBadge.label, '● 已就绪');
  assert.equal(extPres.activeEngineLabel, '外部二进制 · v2.32.4');
  assert.equal(extPres.managedCopyLabel, '受管副本：未安装');

  // Native plugin available while an untrusted managed copy also exists on disk
  const nativeWithUntrustedManaged = {
    ...nativeWithoutManaged,
    managedInstalled: true,
    managedTrusted: false,
    canUninstallManaged: true,
  };
  assert.equal(isDockerComposeEngineHealthy(nativeWithUntrustedManaged, false), true);
  const nativeUntrustedPres = resolveDockerComposeEnginePresentation(nativeWithUntrustedManaged, true);
  assert.equal(nativeUntrustedPres.activeAvailable, true);
  assert.equal(nativeUntrustedPres.statusBadge.label, '● 已就绪');
  assert.equal(nativeUntrustedPres.managedCopyUntrusted, true);
  assert.match(nativeUntrustedPres.managedCopyLabel, /校验未通过/);

  // No active engine and untrusted managed copy
  const missingUntrusted = {
    ...managedReady,
    available: false,
    source: 'missing' as const,
    managedInstalled: true,
    managedTrusted: false,
  };
  assert.equal(isDockerComposeEngineHealthy(missingUntrusted, false), false);
  const missingUntrustedPres = resolveDockerComposeEnginePresentation(missingUntrusted, true);
  assert.equal(missingUntrustedPres.activeAvailable, false);
  assert.equal(missingUntrustedPres.statusBadge.tone, 'hg-pill-danger');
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

test('shouldConfirmComposeStackNameSwitch prompts only when YAML draft is non-empty and target stack changes', () => {
  assert.equal(shouldConfirmComposeStackNameSwitch('', 'media-stack', ''), false);
  assert.equal(shouldConfirmComposeStackNameSwitch('other-stack', 'media-stack', '   \n  '), false);
  assert.equal(shouldConfirmComposeStackNameSwitch('media-stack', 'media-stack', 'services:\n  web:\n    image: nginx'), false);
  assert.equal(shouldConfirmComposeStackNameSwitch('media-stack', 'home-automation', 'services:\n  web:\n    image: nginx'), true);
  assert.equal(shouldConfirmComposeStackNameSwitch('', 'home-automation', 'services:\n  web:\n    image: nginx'), true);
});

test('buildDockerComposeStackRows merges stacks, unconfirmed deployments, and associated container counts', () => {
  const rows = buildDockerComposeStackRows(
    [
      { name: 'media-stack', updatedAt: 1_762_600_000 },
      { name: 'home-automation', updatedAt: 1_762_500_000_000, pendingUpdate: true },
    ],
    [
      { name: 'home-automation', kind: 'update', updatedAt: 1_762_550_000 },
      { name: 'fresh-draft', kind: 'create', updatedAt: 1_762_650_000 },
    ],
    [
      {
        id: 'c1',
        name: 'jellyfin',
        image: 'jellyfin/jellyfin:latest',
        state: 'running',
        statusText: 'Up',
        ports: '8096',
        cpuPercent: 1,
        memoryText: '200 MB',
        restartPolicy: 'unless-stopped',
        composeProject: 'media-stack',
      },
      {
        id: 'c2',
        name: 'sonarr',
        image: 'lscr.io/linuxserver/sonarr:latest',
        state: 'exited',
        statusText: 'Exited',
        ports: '8989',
        cpuPercent: 0,
        memoryText: '0 MB',
        restartPolicy: 'unless-stopped',
        composeProject: 'media-stack',
      },
    ],
  );
  assert.equal(rows.length, 3);
  assert.deepEqual(rows[0], {
    name: 'media-stack',
    updatedAt: 1_762_600_000,
    pendingBadge: null,
    containerCount: 2,
    runningContainerCount: 1,
  });
  assert.deepEqual(rows[1], {
    name: 'home-automation',
    updatedAt: 1_762_500_000_000,
    pendingBadge: '更新待确认',
    containerCount: 0,
    runningContainerCount: 0,
  });
  assert.deepEqual(rows[2], {
    name: 'fresh-draft',
    updatedAt: 1_762_650_000,
    pendingBadge: '新建待确认',
    containerCount: 0,
    runningContainerCount: 0,
  });
  assert.equal(formatComposeStackUpdatedAt(0), '--');
  assert.equal(formatComposeStackUpdatedAt(Number.NaN), '--');
  assert.match(formatComposeStackUpdatedAt(1_762_600_000), /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/);
  assert.match(formatComposeStackUpdatedAt(1_762_600_000_000), /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/);
});
