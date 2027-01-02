import type {
  DockerComposeEngineStatus,
  DockerContainerItem,
  DockerHostPrivilegeStatus,
  DockerImageItem,
  DockerNetworkItem,
  DockerVolumeItem,
} from '../../../../frontend/src/lib/pluginWorkbenches';

export interface DockerComposeStackFile {
  yaml: string;
  env: Record<string, string>;
  updatedAt: number;
}

export function buildInitialDockerContainers(): DockerContainerItem[] {
  return [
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
    {
      id: 'c-jellyfin',
      name: 'jellyfin-hw',
      image: 'jellyfin/jellyfin:10.9.11',
      state: 'running',
      statusText: '运行中 · 已持续 6 天',
      ports: '0.0.0.0:8096->8096/tcp',
      cpuPercent: 14.2,
      memoryText: '920 MB',
      restartPolicy: 'unless-stopped',
    },
    {
      id: 'c-immich',
      name: 'immich-server',
      image: 'ghcr.io/immich-app/immich-server:release',
      state: 'running',
      statusText: '运行中 · 已持续 4 天',
      ports: '0.0.0.0:2283->3001/tcp',
      cpuPercent: 6.4,
      memoryText: '1.24 GB',
      restartPolicy: 'unless-stopped',
      composeProject: 'media-stack',
    },
    {
      id: 'c-watchtower',
      name: 'watchtower-once',
      image: 'containrrr/watchtower:latest',
      state: 'exited',
      statusText: '已停止 (Exit 0) · 9 小时前',
      ports: '无端口映射',
      cpuPercent: 0,
      memoryText: '0 MB',
      restartPolicy: 'no',
    },
  ];
}

export function buildInitialDockerImages(): DockerImageItem[] {
  return [
    {
      id: 'sha256:9f82a1',
      repository: 'ghcr.io/immich-app/immich-server',
      tag: 'release',
      sizeText: '1.38 GB',
      pulledAtMs: 1762600000000,
      createdAtMs: 1762100000000,
      pulledAtLabel: '2 小时前拉取',
      createdAtLabel: '2026-11-02 创建',
      inUse: true,
    },
    {
      id: 'sha256:7d31b8',
      repository: 'jellyfin/jellyfin',
      tag: '10.9.11',
      sizeText: '1.06 GB',
      pulledAtMs: 1762200000000,
      createdAtMs: 1762400000000,
      pulledAtLabel: '5 天前拉取',
      createdAtLabel: '2026-11-05 创建',
      inUse: true,
    },
    {
      id: 'sha256:3c09e4',
      repository: 'containrrr/watchtower',
      tag: 'latest',
      sizeText: '28.4 MB',
      pulledAtMs: 1761500000000,
      createdAtMs: 1761800000000,
      pulledAtLabel: '14 天前拉取',
      createdAtLabel: '2026-10-28 创建',
      inUse: false,
    },
  ];
}

export function buildInitialDockerVolumes(): DockerVolumeItem[] {
  return [
    {
      name: 'miot_data',
      driver: 'local',
      mountpoint: '/var/lib/docker/volumes/miot_data/_data',
      scope: 'local',
      createdAt: '2026-10-01T08:00:00Z',
      labels: {},
      inUse: true,
      containers: ['miot_central'],
      protected: true,
      protectedReason: '原厂容器 miot_central 使用此卷',
    },
    {
      name: 'jellyfin_config',
      driver: 'local',
      mountpoint: '/var/lib/docker/volumes/jellyfin_config/_data',
      scope: 'local',
      createdAt: '2026-10-18T12:30:00Z',
      labels: {},
      inUse: true,
      containers: ['jellyfin-hw'],
      protected: false,
      protectedReason: '',
    },
    {
      name: 'immich_pgdata',
      driver: 'local',
      mountpoint: '/var/lib/docker/volumes/immich_pgdata/_data',
      scope: 'local',
      createdAt: '2026-10-20T09:15:00Z',
      labels: {},
      inUse: false,
      containers: [],
      protected: false,
      protectedReason: '',
    },
  ];
}

export function buildInitialDockerNetworks(): DockerNetworkItem[] {
  return [
    {
      id: 'a'.repeat(64),
      name: 'bridge',
      driver: 'bridge',
      scope: 'local',
      subnet: '172.17.0.0/16',
      gateway: '172.17.0.1',
      internal: false,
      containers: ['jellyfin-hw'],
      inUse: true,
      protected: true,
      protectedReason: 'Docker 或 NAS 系统网络',
    },
    {
      id: 'b'.repeat(64),
      name: 'miot_internal',
      driver: 'bridge',
      scope: 'local',
      subnet: '172.18.0.0/24',
      gateway: '172.18.0.1',
      internal: true,
      containers: ['miot_central'],
      inUse: true,
      protected: true,
      protectedReason: 'Docker 或 NAS 系统网络',
    },
    {
      id: 'c'.repeat(64),
      name: 'media_net',
      driver: 'bridge',
      scope: 'local',
      subnet: '172.28.0.0/16',
      gateway: '172.28.0.1',
      internal: false,
      containers: [],
      inUse: false,
      protected: false,
      protectedReason: '',
    },
  ];
}

export function buildInitialComposeStackFiles(nowSec: number): Record<string, DockerComposeStackFile> {
  return {
    'media-stack': {
      yaml: [
        'services:',
        '  immich-server:',
        '    image: ghcr.io/immich-app/immich-server:release',
        '    ports:',
        '      - "${IMMICH_PORT:-2283}:3001"',
        '    environment:',
        '      TZ: "${TZ:-Asia/Shanghai}"',
        '      DB_PASSWORD: "${DB_PASSWORD}"',
        '    volumes:',
        '      - /nas/pool0/docker/immich:/usr/src/app/upload',
        '    restart: unless-stopped',
      ].join('\n'),
      env: {
        IMMICH_PORT: '2283',
        TZ: 'Asia/Shanghai',
        DB_PASSWORD: 'demo-immich-secret-password',
      },
      updatedAt: nowSec - 86_400,
    },
    'home-automation': {
      yaml: [
        'services:',
        '  homeassistant:',
        '    image: ghcr.io/home-assistant/home-assistant:stable',
        '    ports:',
        '      - "${HA_PORT:-8123}:8123"',
        '    volumes:',
        '      - /nas/pool0/docker/homeassistant:/config',
        '    restart: unless-stopped',
      ].join('\n'),
      env: {
        HA_PORT: '8123',
      },
      updatedAt: nowSec - 172_800,
    },
  };
}

export function buildInitialComposeEngine(): DockerComposeEngineStatus {
  return {
    available: true,
    source: 'managed_binary',
    version: 'v2.40.3',
    binaryPath: '/data/plugin/dockerctl/bin/docker-compose',
    managedInstalled: true,
    managedBinaryPath: '/data/plugin/dockerctl/bin/docker-compose',
    managedTrusted: true,
    managedDigestTrustSource: 'official_trusted',
    managedSha256: 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855',
    canUninstallManaged: true,
    defaultRelease: {
      version: 'v2.40.3',
      url: 'https://github.com/docker/compose/releases/download/v2.40.3/docker-compose-linux-aarch64',
      sha256: 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855',
    },
  };
}

export function buildDisabledHostPrivilege(nowMs = Date.now()): DockerHostPrivilegeStatus {
  return {
    state: 'DISABLED',
    enabled: false,
    pendingCode: '',
    pendingExpiresAtMs: null,
    pendingRemainingSec: 0,
    enabledAtMs: null,
    expiresAtMs: null,
    enabledVia: null,
    updatedAtMs: nowMs,
    sshApproveCommand: '',
    sshRequestCommand: 'sudo xmhub-dockerctl-hostpriv request',
    sshRevokeCommand: 'sudo xmhub-dockerctl-hostpriv revoke',
  };
}
