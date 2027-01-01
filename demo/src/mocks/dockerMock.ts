import {
  buildHostPrivilegeChallengeTriplet,
  isProtectedDockerContainer,
  normalizeDockerContainerConfigSpec,
  sortDockerImages,
  validateDockerResourceLimitInput,
  type DockerComposeEngineStatus,
  type DockerComposeStackItem,
  type DockerContainerConfigSpec,
  type DockerContainerItem,
  type DockerHostPrivilegeStatus,
  type DockerImageItem,
  type DockerImageSortOrder,
  type DockerNetworkItem,
  type DockerVolumeItem,
} from '../../../frontend/src/lib/pluginWorkbenches';
import { errorResponse, jsonResponse, type DemoEndpointHandler, type DemoRequestContext } from './types';

export class DockerMock implements DemoEndpointHandler {
  private containers: DockerContainerItem[] = [];
  private containerConfigs = new Map<string, DockerContainerConfigSpec>();
  private images: DockerImageItem[] = [];
  private volumes: DockerVolumeItem[] = [];
  private networks: DockerNetworkItem[] = [];
  private composeStacks: DockerComposeStackItem[] = [];
  private composeStackFiles: Record<
    string,
    { yaml: string; env: Record<string, string>; updatedAt: number }
  > = {};
  private composeEngine!: DockerComposeEngineStatus;
  private hostPrivilege!: DockerHostPrivilegeStatus;
  private pendingChallengeNonce = '';
  private opSeq = 0;
  private readonly onNotify?: (payload: Record<string, unknown>) => void;

  constructor(onNotify?: (payload: Record<string, unknown>) => void) {
    this.onNotify = onNotify;
    this.reset();
  }

  private notifyOpSucceeded(
    title: string,
    detail: string,
    testId: string,
  ): void {
    const opId = `demo-dk-op-${Date.now()}-${++this.opSeq}`;
    this.onNotify?.({
      id: `dockerctl:op:${opId}`,
      ownerPluginId: 'dockerctl',
      ownerLabel: 'Docker 控制台',
      title,
      status: 'succeeded',
      stage: '已完成',
      progressMode: 'determinate',
      percent: 100,
      detail,
      testId,
    });
  }

  reset(): void {
    this.containers = [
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
        cpuLimitCores: 2,
        memoryLimitBytes: 1024 * 1024 * 1024,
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
        cpuLimitCores: 4,
        memoryLimitBytes: 2 * 1024 * 1024 * 1024,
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
        cpuLimitCores: 0,
        memoryLimitBytes: 0,
        restartPolicy: 'no',
      },
    ];
    this.containerConfigs = new Map<string, DockerContainerConfigSpec>([
      [
        'jellyfin-hw',
        {
          schemaVersion: 1,
          kind: 'dockerctl.container-config',
          name: 'jellyfin-hw',
          image: 'jellyfin/jellyfin:10.9.11',
          restartPolicy: 'unless-stopped',
          network: 'bridge',
          ports: [{ hostPort: 8096, containerPort: 8096, protocol: 'tcp', hostIp: '0.0.0.0' }],
          mounts: [
            {
              type: 'bind',
              source: '/nas/pool0/owner/data/jellyfin',
              target: '/config',
              readOnly: false,
            },
          ],
          env: [{ key: 'TZ', value: 'Asia/Shanghai' }],
          cpuLimitCores: 2,
          memoryLimitBytes: 1024 * 1024 * 1024,
          privileged: false,
          devices: [],
        },
      ],
      [
        'immich-server',
        {
          schemaVersion: 1,
          kind: 'dockerctl.container-config',
          name: 'immich-server',
          image: 'ghcr.io/immich-app/immich-server:release',
          restartPolicy: 'unless-stopped',
          network: 'bridge',
          ports: [{ hostPort: 2283, containerPort: 3001, protocol: 'tcp', hostIp: '0.0.0.0' }],
          mounts: [
            {
              type: 'bind',
              source: '/nas/pool0/owner/data/immich',
              target: '/usr/src/app/upload',
              readOnly: false,
            },
          ],
          env: [{ key: 'TZ', value: 'Asia/Shanghai' }],
          cpuLimitCores: 4,
          memoryLimitBytes: 2 * 1024 * 1024 * 1024,
          privileged: false,
          devices: [],
        },
      ],
      [
        'watchtower-once',
        {
          schemaVersion: 1,
          kind: 'dockerctl.container-config',
          name: 'watchtower-once',
          image: 'containrrr/watchtower:latest',
          restartPolicy: 'no',
          network: 'bridge',
          ports: [],
          mounts: [],
          env: [],
          cpuLimitCores: 0,
          memoryLimitBytes: 0,
          privileged: false,
          devices: [],
        },
      ],
    ]);
    this.images = [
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
    this.volumes = [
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
    this.networks = [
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
    const nowSec = Math.floor(Date.now() / 1000);
    this.composeStackFiles = {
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
    this.composeStacks = this.buildComposeStackSummaries();
    this.composeEngine = {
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
    this.hostPrivilege = {
      state: 'DISABLED',
      enabled: false,
      pendingCode: '',
      pendingExpiresAtMs: null,
      pendingRemainingSec: 0,
      enabledAtMs: null,
      expiresAtMs: null,
      enabledVia: null,
      updatedAtMs: Date.now(),
      sshApproveCommand: '',
      sshRequestCommand: 'sudo xmhub-dockerctl-hostpriv request',
      sshRevokeCommand: 'sudo xmhub-dockerctl-hostpriv revoke',
    };
    this.pendingChallengeNonce = '';
  }

  private liveHostPrivilege(): DockerHostPrivilegeStatus {
    if (this.hostPrivilege.state === 'PENDING') {
      const expMs = this.hostPrivilege.pendingExpiresAtMs;
      const nowMs = Date.now();
      if (expMs !== null && nowMs < expMs) {
        return {
          ...this.hostPrivilege,
          pendingRemainingSec: Math.max(1, Math.ceil((expMs - nowMs) / 1000)),
        };
      }
      this.hostPrivilege = {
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
    return { ...this.hostPrivilege };
  }

  private isSecretEnvKey(key: string): boolean {
    return /(?:PASS(?:WORD)?|SECRET|TOKEN|API_?KEY|PRIVATE_?KEY|ACCESS_?KEY|AUTH|CREDENTIAL)/i.test(key);
  }

  private countServicesInYaml(yaml: string): number {
    const lines = yaml.split('\n');
    let inServices = false;
    let count = 0;
    for (const line of lines) {
      if (/^services:\s*$/.test(line)) {
        inServices = true;
        continue;
      }
      if (inServices) {
        if (/^\S/.test(line) && !line.trim().startsWith('#')) {
          break;
        }
        if (/^ {2}[A-Za-z0-9._-]+:\s*$/.test(line)) {
          count += 1;
        }
      }
    }
    return count;
  }

  private buildComposeStackSummaries(): DockerComposeStackItem[] {
    return Object.entries(this.composeStackFiles)
      .sort((a, b) => b[1].updatedAt - a[1].updatedAt)
      .map(([name, meta]) => {
        const linked = this.containers.filter((c) => c.composeProject === name);
        const runningCount = linked.filter(
          (c) => c.state === 'running' || c.state === 'restarting',
        ).length;
        const totalCount = linked.length;
        const status: DockerComposeStackItem['status'] =
          totalCount === 0
            ? 'empty'
            : runningCount === totalCount
              ? 'running'
              : runningCount > 0
                ? 'partial'
                : 'stopped';
        const envCount = Object.keys(meta.env).length;
        return {
          name,
          updatedAt: meta.updatedAt,
          status,
          serviceCount: this.countServicesInYaml(meta.yaml),
          runningCount,
          totalCount,
          hasEnv: envCount > 0,
          envCount,
          containers: linked.map((c) => ({
            id: c.id,
            name: c.name,
            image: c.image,
            state: c.state,
            statusText: c.statusText,
            ports: c.ports,
          })),
        };
      });
  }

  private overviewPayload() {
    this.composeStacks = this.buildComposeStackSummaries();
    return {
      ok: true,
      containers: this.containers,
      images: this.images,
      volumes: this.volumes,
      networks: this.networks,
      composeStacks: this.composeStacks,
      unconfirmedComposeDeployments: [],
      pendingContainerUpgrades: [],
      composeEngine: this.composeEngine,
      hostPrivilege: this.liveHostPrivilege(),
      operations: [],
    };
  }

  handle(req: DemoRequestContext): Response {
    const p = req.path;
    if (p === '/api/overview' && req.method === 'GET') {
      return jsonResponse(this.overviewPayload());
    }
    if (p === '/api/images' && req.method === 'GET') {
      const sortOrder = req.searchParams.get('sort') ?? 'pulled_desc';
      if (sortOrder !== 'pulled_desc' && sortOrder !== 'pulled_asc' && sortOrder !== 'created_desc') {
        return errorResponse('不支持的镜像排序方式', 400, { errorCode: 'INVALID_SORT_ORDER' });
      }
      return jsonResponse({
        ok: true,
        images: sortDockerImages(this.images, sortOrder as DockerImageSortOrder),
      });
    }
    if (p === '/api/volumes' && req.method === 'GET') {
      return jsonResponse({ ok: true, volumes: this.volumes });
    }
    if (p === '/api/networks' && req.method === 'GET') {
      return jsonResponse({ ok: true, networks: this.networks });
    }
    if (p === '/api/compose/engine' && req.method === 'GET') {
      return jsonResponse({ ok: true, composeEngine: this.composeEngine });
    }
    if (p === '/api/compose/stack' && req.method === 'GET') {
      const name = String(req.searchParams.get('name') ?? '').trim().toLowerCase();
      const revealRaw = String(req.searchParams.get('reveal') ?? '').trim().toLowerCase();
      const reveal = revealRaw === '1' || revealRaw === 'true';
      const stack = this.composeStackFiles[name];
      if (!stack) {
        return errorResponse(`未找到编排栈 ${name}`, 404, { errorCode: 'COMPOSE_STACK_NOT_FOUND' });
      }
      const envEntries = Object.entries(stack.env).map(([key, value]) => {
        const secret = this.isSecretEnvKey(key);
        const masked = secret && !reveal;
        return {
          key,
          value: masked ? '' : value,
          secret,
          masked,
        };
      });
      const summary = this.buildComposeStackSummaries().find((s) => s.name === name);
      return jsonResponse({
        ok: true,
        stack: summary ?? { name, updatedAt: stack.updatedAt },
        yaml: stack.yaml,
        hasSourceYaml: true,
        env: envEntries,
        envRevealed: reveal,
        pendingUpdate: false,
        candidateYaml: undefined,
      });
    }
    if (p === '/api/host-privilege' && req.method === 'GET') {
      return jsonResponse({ ok: true, hostPrivilege: this.liveHostPrivilege() });
    }
    if (p === '/api/operations' && req.method === 'GET') {
      return jsonResponse({ ok: true, operations: [] });
    }
    if (p === '/api/containers/logs' && req.method === 'GET') {
      const cid = req.searchParams.get('id') ?? 'c-jellyfin';
      const rawTail = req.searchParams.get('tail') || '200';
      if (!/^-?\d+$/.test(rawTail.trim())) {
        return errorResponse('tail 参数必须为整数', 400, { errorCode: 'INVALID_TAIL' });
      }
      const parsedTail = Number.parseInt(rawTail.trim(), 10);
      if (!Number.isSafeInteger(parsedTail)) {
        return errorResponse('tail 参数必须为整数', 400, { errorCode: 'INVALID_TAIL' });
      }
      const rawTimestamps = (req.searchParams.get('timestamps') ?? '').trim();
      let includeTimestamps = false;
      if (rawTimestamps) {
        const lowerTs = rawTimestamps.toLowerCase();
        if (lowerTs === '1' || lowerTs === 'true') {
          includeTimestamps = true;
        } else if (lowerTs === '0' || lowerTs === 'false') {
          includeTimestamps = false;
        } else {
          return errorResponse('timestamps 参数仅允许 0 / 1 / true / false', 400, {
            errorCode: 'INVALID_TIMESTAMPS',
          });
        }
      }
      const rawSince = (req.searchParams.get('since') ?? '').trim();
      if (rawSince) {
        const validSince =
          !rawSince.startsWith('-') &&
          rawSince.length <= 64 &&
          (/^\d{1,12}(?:\.\d{1,9})?$/.test(rawSince) ||
            /^(?:\d+(?:ms|s|m|h))+$/.test(rawSince) ||
            /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})?$/.test(rawSince));
        if (!validSince) {
          return errorResponse('since 参数格式无效', 400, { errorCode: 'INVALID_SINCE' });
        }
      }
      const boundedTail = Math.max(1, Math.min(500, parsedTail));
      const c = this.containers.find((x) => x.id === cid || x.name === cid) ?? this.containers[0];
      const fetchedAt = new Date().toISOString().replace(/\.\d{3}Z$/, 'Z');
      const now = fetchedAt.slice(0, 19).replace('T', ' ');
      const formatLine = (body: string) => (includeTimestamps ? `${fetchedAt} ${body}` : body);
      let selectedLines: string[];
      if (rawSince) {
        selectedLines = [
          formatLine(`[${now}] INFO  [${c.name}] Incremental follow tick (${fetchedAt})`),
        ];
      } else {
        const lines: string[] = [];
        for (let idx = 1; idx <= 496; idx += 1) {
          lines.push(formatLine(`[${now}] INFO  [${c.name}] Heartbeat tick #${String(idx).padStart(3, '0')}`));
        }
        lines.push(formatLine(`[${now}] INFO  Container ${c.name} (${c.id}) image=${c.image}`));
        lines.push(formatLine(`[${now}] INFO  Bound ports: ${c.ports}`));
        lines.push(formatLine(`[${now}] INFO  RestartPolicy=${c.restartPolicy} Status=${c.statusText}`));
        lines.push(formatLine(`[${now}] INFO  Memory footprint ${c.memoryText} · Healthcheck passing`));
        selectedLines = lines.slice(-boundedTail);
      }
      const combined = selectedLines.join('\n');
      return jsonResponse({
        ok: true,
        containerId: c.id,
        logs: combined.slice(-65536),
        truncated: combined.length > 65536,
        fetchedAt,
      });
    }
    if (p === '/api/containers/restart-policy' && req.method === 'POST') {
      const body = req.bodyJson<{ id?: string; restartPolicy?: DockerContainerItem['restartPolicy'] }>();
      const targetId = String(body.id ?? '');
      let nextPolicy = body.restartPolicy;
      this.containers = this.containers.map((c) => {
        if (c.id === targetId) {
          nextPolicy = body.restartPolicy ?? c.restartPolicy;
          return { ...c, restartPolicy: nextPolicy };
        }
        return c;
      });
      return jsonResponse({ ok: true, containerId: targetId, restartPolicy: nextPolicy ?? 'no' });
    }
    if (p === '/api/containers/action' && req.method === 'POST') {
      const body = req.bodyJson<{
        id?: unknown;
        ids?: unknown;
        action?: unknown;
        confirmProtectedRestart?: unknown;
      }>();
      const action = typeof body.action === 'string' ? body.action : '';
      if (!['start', 'stop', 'restart', 'remove'].includes(action)) {
        return errorResponse('不支持的容器生命周期操作', 400, { errorCode: 'INVALID_ACTION' });
      }
      if (
        body.confirmProtectedRestart !== undefined &&
        typeof body.confirmProtectedRestart !== 'boolean'
      ) {
        return errorResponse('字段 confirmProtectedRestart 必须为布尔值', 400, {
          errorCode: 'INVALID_FIELD_TYPE',
        });
      }
      const confirmProtectedRestart = body.confirmProtectedRestart === true;
      const rawIds: string[] = [];
      if (typeof body.id === 'string' && body.id.trim()) {
        rawIds.push(body.id.trim());
      }
      if (Array.isArray(body.ids)) {
        for (const item of body.ids) {
          if (typeof item === 'string' && item.trim()) {
            rawIds.push(item.trim());
          }
        }
      }
      if (rawIds.length === 0 || rawIds.length > 32) {
        return errorResponse('请指定 1 到 32 个目标容器', 400, { errorCode: 'INVALID_TARGETS' });
      }

      const matchedTargets: DockerContainerItem[] = [];
      for (const ref of rawIds) {
        const target = this.containers.find((c) => c.id === ref || c.name === ref);
        const isProtected =
          Boolean(target?.protectedSystem) ||
          (target ? isProtectedDockerContainer(target.name) : false) ||
          isProtectedDockerContainer(ref);
        if (isProtected && (action === 'stop' || action === 'remove')) {
          return errorResponse(
            '系统核心守护容器 miot_central 受保护，禁止通过名称或容器 ID 停止或删除',
            403,
            { errorCode: 'PROTECTED_CONTAINER' },
          );
        }
        if (isProtected && action === 'restart' && !confirmProtectedRestart) {
          return errorResponse(
            '重启小米 NAS 核心守护容器 miot_central 属于高影响操作，须由机主明确确认（confirmProtectedRestart: true）后方可执行',
            409,
            { errorCode: 'PROTECTED_CONTAINER_CONFIRM_REQUIRED' },
          );
        }
        if (!target) {
          continue;
        }
        if (action === 'remove' && (target.state === 'running' || target.state === 'restarting')) {
          return errorResponse('目标资源正在被运行中的容器占用，请先停止关联容器', 409, {
            errorCode: 'CONTAINER_IN_USE',
          });
        }
        matchedTargets.push(target);
      }

      if (action === 'remove') {
        const removedIds = new Set(matchedTargets.map((t) => t.id));
        const removedNames = new Set(matchedTargets.map((t) => t.name));
        this.containers = this.containers.filter((c) => !removedIds.has(c.id));
        this.volumes = this.volumes.map((v) => {
          const nextContainers = v.containers.filter((name) => !removedNames.has(name));
          return { ...v, containers: nextContainers, inUse: nextContainers.length > 0 };
        });
        this.networks = this.networks.map((n) => {
          const nextContainers = n.containers.filter((name) => !removedNames.has(name));
          return { ...n, containers: nextContainers, inUse: nextContainers.length > 0 };
        });
      } else {
        for (const target of matchedTargets) {
          const start = action === 'start' || action === 'restart';
          target.state = start ? 'running' : 'exited';
          target.statusText =
            action === 'restart'
              ? '运行中 · 刚刚重启'
              : start
                ? '运行中 · 刚刚操作'
                : '已停止 · 刚刚操作';
          target.cpuPercent = start ? (target.protectedSystem ? 1.8 : 2.8) : 0;
        }
      }
      return jsonResponse({ ok: true, action, targets: rawIds, containers: this.containers });
    }
    if (p === '/api/containers/upgrade' && req.method === 'POST') {
      const body = req.bodyJson<{ id?: string; targetImage?: string; forceRecreate?: boolean }>();
      const target = this.containers.find((c) => c.id === body.id || c.name === body.id);
      if (!target) {
        return errorResponse('未找到目标容器', 404, { errorCode: 'CONTAINER_NOT_FOUND' });
      }
      if (target.protectedSystem || isProtectedDockerContainer(target.name)) {
        return errorResponse('系统核心守护容器 miot_central 受保护，禁止单容器重建升级', 403, {
          errorCode: 'PROTECTED_CONTAINER',
        });
      }
      if (target.managedByHub) {
        return errorResponse('插件托管容器请前往对应插件工作台管理或升级', 403, {
          errorCode: 'MANAGED_PLUGIN_CONTAINER',
        });
      }
      if (target.composeProject) {
        return errorResponse(`属于 Compose 编排栈「${target.composeProject}」，请在「Compose 编排」页更新`, 409, {
          errorCode: 'COMPOSE_CONTAINER_UNSUPPORTED',
        });
      }
      const nextImage = String(body.targetImage ?? target.image).trim() || target.image;
      target.image = nextImage;
      const running = target.state === 'running' || target.state === 'restarting';
      target.statusText = running ? '运行中 · 刚刚升级' : '已停止 · 刚刚重建';
      const summary = running
        ? `容器 ${target.name} 已按 ${nextImage} 重建并通过健康稳定性核验（旧镜像已保留）。`
        : `容器 ${target.name} 升级前处于停止状态，已按新镜像原地重建并保持停止（旧镜像已保留）。`;
      this.notifyOpSucceeded(
        `升级容器 ${target.name}`,
        summary,
        'docker-container-upgrade-operation-card',
      );
      return jsonResponse({
        ok: true,
        accepted: false,
        containerName: target.name,
        targetImage: nextImage,
        recreated: true,
        oldImageRetained: true,
        healthVerificationMode: running ? 'running_stability_15s' : 'stopped_recreated',
        healthVerificationSummary: summary,
        containers: this.containers,
      });
    }
    if (p === '/api/containers/upgrade/recover' && req.method === 'POST') {
      return jsonResponse({
        ok: true,
        pendingContainerUpgrades: [],
        containers: this.containers,
      });
    }
    if (p === '/api/containers/config' && req.method === 'GET') {
      const ref = String(req.searchParams.get('id') ?? '').trim();
      const target = this.containers.find((c) => c.id === ref || c.name === ref);
      if (!target) {
        return errorResponse('未找到目标容器', 404, { errorCode: 'CONTAINER_NOT_FOUND' });
      }
      if (target.protectedSystem || isProtectedDockerContainer(target.name)) {
        return errorResponse('系统核心守护容器 miot_central 受保护，禁止导出配置', 403, {
          errorCode: 'PROTECTED_CONTAINER',
        });
      }
      if (target.managedByHub) {
        return errorResponse('插件托管容器请前往对应插件工作台管理', 403, {
          errorCode: 'MANAGED_PLUGIN_CONTAINER',
        });
      }
      if (target.composeProject) {
        return errorResponse(`属于 Compose 编排栈「${target.composeProject}」，请在「Compose 编排」页管理`, 409, {
          errorCode: 'COMPOSE_CONTAINER_UNSUPPORTED',
        });
      }
      const stored =
        this.containerConfigs.get(target.name) ??
        normalizeDockerContainerConfigSpec({
          name: target.name,
          image: target.image,
          restartPolicy: target.restartPolicy,
          cpuLimitCores: target.cpuLimitCores,
          memoryLimitBytes: target.memoryLimitBytes,
        });
      return jsonResponse({
        ok: true,
        containerId: target.id,
        containerName: target.name,
        config: {
          ...stored,
          name: target.name,
          image: target.image,
          restartPolicy: target.restartPolicy,
          cpuLimitCores: target.cpuLimitCores ?? null,
          memoryLimitBytes: target.memoryLimitBytes ?? null,
        },
      });
    }
    if (p === '/api/containers/resources' && req.method === 'POST') {
      const body = req.bodyJson<{
        id?: string;
        cpuLimitCores?: number | null;
        memoryLimitBytes?: number | null;
      }>();
      const ref = String(body.id ?? '').trim();
      const target = this.containers.find((c) => c.id === ref || c.name === ref);
      if (!target) {
        return errorResponse('未找到目标容器', 404, { errorCode: 'CONTAINER_NOT_FOUND' });
      }
      if (target.protectedSystem || isProtectedDockerContainer(target.name)) {
        return errorResponse('系统核心守护容器 miot_central 受保护，禁止修改资源限制', 403, {
          errorCode: 'PROTECTED_CONTAINER',
        });
      }
      const rawCpu = body.cpuLimitCores;
      const rawMem = body.memoryLimitBytes;
      const validated = validateDockerResourceLimitInput(
        rawCpu === null || rawCpu === undefined ? '' : String(rawCpu),
        rawMem === null || rawMem === undefined ? '' : String(rawMem / (1024 * 1024)),
      );
      if (!validated.ok) {
        return errorResponse(validated.error ?? '资源限制参数无效', 400, {
          errorCode: 'INVALID_RESOURCE_LIMIT',
        });
      }
      const nextCpu = validated.cpuLimitCores && validated.cpuLimitCores > 0 ? validated.cpuLimitCores : 0;
      const nextMem =
        validated.memoryLimitBytes && validated.memoryLimitBytes > 0 ? validated.memoryLimitBytes : 0;
      target.cpuLimitCores = nextCpu;
      target.memoryLimitBytes = nextMem;
      const existingCfg = this.containerConfigs.get(target.name);
      if (existingCfg) {
        existingCfg.cpuLimitCores = nextCpu;
        existingCfg.memoryLimitBytes = nextMem;
      }
      return jsonResponse({
        ok: true,
        containerId: target.id,
        containerName: target.name,
        cpuLimitCores: nextCpu,
        memoryLimitBytes: nextMem,
        containers: this.containers,
      });
    }
    if (p === '/api/containers/create' && req.method === 'POST') {
      const body = req.bodyJson<
        Partial<DockerContainerConfigSpec> & { start?: boolean; confirmHostPrivilege?: boolean }
      >();
      const spec = normalizeDockerContainerConfigSpec(body);
      if (!spec || !spec.name || !/^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$/.test(spec.name)) {
        return errorResponse('容器名称不合法', 400, { errorCode: 'INVALID_CONTAINER_NAME' });
      }
      if (isProtectedDockerContainer(spec.name)) {
        return errorResponse('禁止创建与原厂核心容器同名的容器', 403, {
          errorCode: 'PROTECTED_CONTAINER',
        });
      }
      if (!spec.image) {
        return errorResponse('镜像名称不能为空', 400, { errorCode: 'INVALID_IMAGE_REF' });
      }
      if (this.containers.some((c) => c.name === spec.name)) {
        return errorResponse(`容器名称 ${spec.name} 已存在`, 409, {
          errorCode: 'CONTAINER_NAME_CONFLICT',
        });
      }
      const findings: string[] = [];
      if (spec.privileged) {
        findings.push('privileged: true');
      }
      if (spec.network === 'host') {
        findings.push('network: host');
      }
      if (spec.devices.length > 0) {
        findings.push(`devices (${spec.devices.length})`);
      }
      for (const m of spec.mounts) {
        if (m.type === 'bind') {
          if (m.source.startsWith('/data/docker') || /^\/nas\/pool0\/[^/]+\/bak(\/|$)/.test(m.source)) {
            return errorResponse(`路径 ${m.source} 属于系统受保护目录，禁止挂载`, 403, {
              errorCode: 'PROTECTED_HOST_PATH_DENIED',
            });
          }
          if (!/^\/nas\/pool0\/[^/]+\/data(\/|$)/.test(m.source)) {
            findings.push(`bind: ${m.source}`);
          }
        }
      }
      if (findings.length > 0) {
        if (!this.hostPrivilege.enabled) {
          return errorResponse('当前处于普通隔离模式，请先通过 root SSH 批准宿主级权限模式', 403, {
            errorCode: 'PRIVILEGED_MODE_DENIED',
          });
        }
        if (body.confirmHostPrivilege !== true) {
          return errorResponse('创建容器包含宿主级高权限配置，请核对风险后确认继续', 409, {
            errorCode: 'HOST_PRIVILEGE_CONFIRM_REQUIRED',
            actionKind: 'container_create',
            containerName: spec.name,
            findings,
            warning: '本次创建包含宿主级权限配置，请确认您了解其影响。',
          });
        }
      }
      const start = body.start !== false;
      const newId = `c-${Date.now().toString(36)}`;
      const portSummary =
        spec.ports.length > 0
          ? spec.ports
              .map((pm) => `${pm.hostIp || '0.0.0.0'}:${pm.hostPort}->${pm.containerPort}/${pm.protocol}`)
              .join(', ')
          : '无端口映射';
      const item: DockerContainerItem = {
        id: newId,
        name: spec.name,
        image: spec.image,
        state: start ? 'running' : 'exited',
        statusText: start ? '运行中 · 刚刚创建' : '已创建 · 未启动',
        ports: portSummary,
        cpuPercent: start ? 1.2 : 0,
        memoryText: start ? '48 MB' : '0 MB',
        cpuLimitCores: spec.cpuLimitCores,
        memoryLimitBytes: spec.memoryLimitBytes,
        restartPolicy: spec.restartPolicy,
      };
      this.containers.unshift(item);
      this.containerConfigs.set(spec.name, spec);
      return jsonResponse({
        ok: true,
        containerId: newId,
        containerName: spec.name,
        started: start,
        containers: this.containers,
      });
    }
    if (p === '/api/containers/recreate' && req.method === 'POST') {
      const body = req.bodyJson<
        Partial<DockerContainerConfigSpec> & { id?: string; confirmHostPrivilege?: boolean }
      >();
      const ref = String(body.id ?? '').trim();
      const target = this.containers.find((c) => c.id === ref || c.name === ref);
      if (!target) {
        return errorResponse('未找到目标容器', 404, { errorCode: 'CONTAINER_NOT_FOUND' });
      }
      if (target.protectedSystem || isProtectedDockerContainer(target.name)) {
        return errorResponse('系统核心守护容器 miot_central 受保护，禁止编辑重建', 403, {
          errorCode: 'PROTECTED_CONTAINER',
        });
      }
      if (target.managedByHub) {
        return errorResponse('插件托管容器请前往对应插件工作台管理', 403, {
          errorCode: 'MANAGED_PLUGIN_CONTAINER',
        });
      }
      if (target.composeProject) {
        return errorResponse(`属于 Compose 编排栈「${target.composeProject}」，请在「Compose 编排」页管理`, 409, {
          errorCode: 'COMPOSE_CONTAINER_UNSUPPORTED',
        });
      }
      const spec = normalizeDockerContainerConfigSpec({
        ...body,
        name: target.name,
      });
      if (!spec || !spec.image) {
        return errorResponse('镜像名称不能为空', 400, { errorCode: 'INVALID_IMAGE_REF' });
      }
      const findings: string[] = [];
      if (spec.privileged) {
        findings.push('privileged: true');
      }
      if (spec.network === 'host') {
        findings.push('network: host');
      }
      if (spec.devices.length > 0) {
        findings.push(`devices (${spec.devices.length})`);
      }
      for (const m of spec.mounts) {
        if (m.type === 'bind') {
          if (m.source.startsWith('/data/docker') || /^\/nas\/pool0\/[^/]+\/bak(\/|$)/.test(m.source)) {
            return errorResponse(`路径 ${m.source} 属于系统受保护目录，禁止挂载`, 403, {
              errorCode: 'PROTECTED_HOST_PATH_DENIED',
            });
          }
          if (!/^\/nas\/pool0\/[^/]+\/data(\/|$)/.test(m.source)) {
            findings.push(`bind: ${m.source}`);
          }
        }
      }
      if (findings.length > 0) {
        if (!this.hostPrivilege.enabled) {
          return errorResponse('当前处于普通隔离模式，请先通过 root SSH 批准宿主级权限模式', 403, {
            errorCode: 'PRIVILEGED_MODE_DENIED',
          });
        }
        if (body.confirmHostPrivilege !== true) {
          return errorResponse('重建容器包含宿主级高权限配置，请核对风险后确认继续', 409, {
            errorCode: 'HOST_PRIVILEGE_CONFIRM_REQUIRED',
            actionKind: 'container_recreate',
            containerName: target.name,
            findings,
            warning: '本次重建包含宿主级权限配置，请确认您了解其影响。',
          });
        }
      }
      const oldId = target.id;
      const wasRunning = target.state === 'running' || target.state === 'restarting';
      target.id = `c-${Date.now().toString(36)}`;
      target.image = spec.image;
      target.restartPolicy = spec.restartPolicy;
      target.cpuLimitCores = spec.cpuLimitCores;
      target.memoryLimitBytes = spec.memoryLimitBytes;
      target.ports =
        spec.ports.length > 0
          ? spec.ports
              .map((pm) => `${pm.hostIp || '0.0.0.0'}:${pm.hostPort}->${pm.containerPort}/${pm.protocol}`)
              .join(', ')
          : '无端口映射';
      target.statusText = wasRunning ? '运行中 · 刚刚重建' : '已停止 · 刚刚重建';
      this.containerConfigs.set(target.name, spec);
      return jsonResponse({
        ok: true,
        containerId: target.id,
        oldContainerId: oldId,
        containerName: target.name,
        started: wasRunning,
        healthVerificationMode: wasRunning ? 'running_stability_15s' : 'stopped_recreated',
        healthVerificationSummary: wasRunning
          ? `容器 ${target.name} 已按新配置重建并通过稳定性核验。`
          : `容器 ${target.name} 已按新配置重建并保持停止状态。`,
        containers: this.containers,
      });
    }
    if (p === '/api/images/pull' && req.method === 'POST') {
      const body = req.bodyJson<{ image?: string }>();
      const ref = String(body.image ?? '').trim();
      const [repository, tag = 'latest'] = ref.split(':');
      const now = Date.now();
      this.images.unshift({
        id: `sha256:${now.toString(16).slice(-6)}`,
        repository,
        tag,
        sizeText: '286 MB',
        pulledAtMs: now,
        createdAtMs: now - 3600_000,
        pulledAtLabel: '刚刚拉取',
        createdAtLabel: '今日创建',
        inUse: false,
      });
      const pulledRef = `${repository}:${tag}`;
      this.notifyOpSucceeded(
        `拉取镜像 ${pulledRef}`,
        `已完成镜像拉取：${pulledRef}`,
        'docker-pull-operation-card',
      );
      return jsonResponse({ ok: true, pulledImage: pulledRef });
    }
    if (p === '/api/images/remove' && req.method === 'POST') {
      const body = req.bodyJson<{ image?: string }>();
      const removedImage = String(body.image ?? '');
      this.images = this.images.filter((img) => {
        const ref = img.tag && img.tag !== '<none>' ? `${img.repository}:${img.tag}` : img.id;
        return ref !== removedImage && img.id !== removedImage;
      });
      return jsonResponse({
        ok: true,
        removedImage,
        images: sortDockerImages(this.images, 'pulled_desc'),
      });
    }
    if (p === '/api/compose/up' && req.method === 'POST') {
      const body = req.bodyJson<{
        stackName?: string;
        yaml?: string;
        env?:
          | Record<string, string>
          | Array<{ key?: string; value?: string; keepExisting?: boolean }>;
      }>();
      const stackName = String(body.stackName || 'media-stack').trim().toLowerCase();
      const existing = this.composeStackFiles[stackName];
      const nextEnv: Record<string, string> = {};
      if (Array.isArray(body.env)) {
        for (const item of body.env) {
          const k = String(item.key ?? '').trim();
          if (!k) continue;
          if (item.keepExisting && existing && Object.prototype.hasOwnProperty.call(existing.env, k)) {
            nextEnv[k] = existing.env[k];
          } else {
            nextEnv[k] = String(item.value ?? '');
          }
        }
      } else if (body.env && typeof body.env === 'object') {
        for (const [k, v] of Object.entries(body.env)) {
          if (k.trim()) nextEnv[k.trim()] = String(v ?? '');
        }
      } else if (existing) {
        Object.assign(nextEnv, existing.env);
      }
      const nextYaml = String(body.yaml ?? existing?.yaml ?? 'services:\n  app:\n    image: nginx:alpine\n');
      this.composeStackFiles[stackName] = {
        yaml: nextYaml,
        env: nextEnv,
        updatedAt: Math.floor(Date.now() / 1000),
      };
      const existingStackContainers = this.containers.filter((c) => c.composeProject === stackName);
      if (existingStackContainers.length > 0) {
        for (const c of existingStackContainers) {
          c.state = 'running';
          c.statusText = '运行中 · 刚刚部署';
          c.cpuPercent = c.cpuPercent || 3.2;
        }
      } else {
        const serviceNames: string[] = [];
        let inServices = false;
        for (const line of nextYaml.split('\n')) {
          if (/^services:\s*$/.test(line)) {
            inServices = true;
            continue;
          }
          if (inServices) {
            if (/^\S/.test(line) && !line.trim().startsWith('#')) {
              break;
            }
            const m = /^ {2}([A-Za-z0-9._-]+):\s*$/.exec(line);
            if (m) {
              serviceNames.push(m[1]);
            }
          }
        }
        const servicesToCreate = serviceNames.length > 0 ? serviceNames : ['app'];
        for (const svc of servicesToCreate) {
          const imageMatch = nextYaml.match(new RegExp(`${svc}:[\\s\\S]*?image:\\s*([^\\s#]+)`));
          this.containers.push({
            id: `c-${stackName}-${svc}`,
            name: `${stackName}-${svc}-1`,
            image: imageMatch?.[1] || 'nginx:alpine',
            state: 'running',
            statusText: '运行中 · 刚刚部署',
            ports: '无端口映射',
            cpuPercent: 2.1,
            memoryText: '96 MB',
            restartPolicy: 'unless-stopped',
            composeProject: stackName,
          });
        }
      }
      this.composeStacks = this.buildComposeStackSummaries();
      this.notifyOpSucceeded(
        `部署 Compose 栈 ${stackName}`,
        `已验证并部署 Compose 编排栈：${stackName}`,
        'docker-compose-up-operation-card',
      );
      return jsonResponse({ ok: true, accepted: false, stackName, composeStacks: this.composeStacks });
    }
    if (p === '/api/compose/action' && req.method === 'POST') {
      const body = req.bodyJson<{ stackName?: string; action?: string }>();
      const stackName = String(body.stackName ?? '').trim().toLowerCase();
      const action = String(body.action ?? '').trim().toLowerCase();
      if (!this.composeStackFiles[stackName]) {
        return errorResponse(`未找到编排栈 ${stackName}`, 404, { errorCode: 'COMPOSE_STACK_NOT_FOUND' });
      }
      if (action !== 'start' && action !== 'stop' && action !== 'restart') {
        return errorResponse('不支持的 Compose 操作', 400, { errorCode: 'INVALID_COMPOSE_ACTION' });
      }
      for (const c of this.containers) {
        if (c.composeProject === stackName) {
          const isRunning = action === 'start' || action === 'restart';
          c.state = isRunning ? 'running' : 'exited';
          c.statusText =
            action === 'restart'
              ? '运行中 · 刚刚重启'
              : isRunning
                ? '运行中 · 刚刚启动'
                : '已停止 · 刚刚停止';
          c.cpuPercent = isRunning ? 4.2 : 0;
        }
      }
      this.composeStacks = this.buildComposeStackSummaries();
      return jsonResponse({
        ok: true,
        stackName,
        action,
        composeStacks: this.composeStacks,
        containers: this.containers,
      });
    }
    if (p === '/api/compose/pull' && req.method === 'POST') {
      const body = req.bodyJson<{ stackName?: string }>();
      const stackName = String(body.stackName ?? '').trim().toLowerCase();
      if (!this.composeStackFiles[stackName]) {
        return errorResponse(`未找到编排栈 ${stackName}`, 404, { errorCode: 'COMPOSE_STACK_NOT_FOUND' });
      }
      for (const c of this.containers) {
        if (c.composeProject === stackName) {
          c.state = 'running';
          c.statusText = '运行中 · 已拉取最新镜像并重建';
        }
      }
      this.composeStackFiles[stackName].updatedAt = Math.floor(Date.now() / 1000);
      this.composeStacks = this.buildComposeStackSummaries();
      this.notifyOpSucceeded(
        `拉取并更新 Compose 栈 ${stackName}`,
        `已拉取镜像并安全重建 Compose 编排栈：${stackName}`,
        'docker-compose-pull-operation-card',
      );
      return jsonResponse({ ok: true, accepted: false, stackName, composeStacks: this.composeStacks });
    }
    if (p === '/api/compose/down' && req.method === 'POST') {
      const body = req.bodyJson<{ stackName?: string; removeConfig?: boolean }>();
      const stackName = String(body.stackName ?? '').trim().toLowerCase();
      if (!this.composeStackFiles[stackName]) {
        return errorResponse(`未找到编排栈 ${stackName}`, 404, { errorCode: 'COMPOSE_STACK_NOT_FOUND' });
      }
      this.containers = this.containers.filter((c) => c.composeProject !== stackName);
      if (body.removeConfig) {
        delete this.composeStackFiles[stackName];
      }
      this.composeStacks = this.buildComposeStackSummaries();
      this.notifyOpSucceeded(
        `清理 Compose 栈 ${stackName}`,
        `已移除 Compose 编排栈 ${stackName} 的容器与网络（持久化数据卷已保留）`,
        'docker-compose-down-operation-card',
      );
      return jsonResponse({
        ok: true,
        accepted: false,
        stackName,
        removedConfig: Boolean(body.removeConfig),
        composeStacks: this.composeStacks,
      });
    }
    if (p === '/api/compose/engine/install' && req.method === 'POST') {
      this.composeEngine = {
        ...this.composeEngine,
        available: true,
        source: 'managed_binary',
        managedInstalled: true,
        canUninstallManaged: true,
      };
      this.notifyOpSucceeded(
        '安装受管 Compose 引擎',
        '已完成受管 Compose 引擎安装与校验',
        'docker-compose-engine-operation-card',
      );
      return jsonResponse({ ok: true, accepted: false, composeEngine: this.composeEngine });
    }
    if (p === '/api/compose/engine/uninstall' && req.method === 'POST') {
      this.composeEngine = {
        ...this.composeEngine,
        available: false,
        source: 'missing',
        managedInstalled: false,
        canUninstallManaged: false,
      };
      return jsonResponse({ ok: true, composeEngine: this.composeEngine });
    }
    if (p === '/api/volumes/create' && req.method === 'POST') {
      const body = req.bodyJson<{ name?: string }>();
      const name = String(body.name ?? '').trim();
      if (this.volumes.some((v) => v.name === name)) {
        return errorResponse('同名存储卷已存在', 409, { errorCode: 'VOLUME_ALREADY_EXISTS' });
      }
      this.volumes.push({
        name,
        driver: 'local',
        mountpoint: `/var/lib/docker/volumes/${name}/_data`,
        scope: 'local',
        createdAt: new Date().toISOString(),
        labels: {},
        inUse: false,
        containers: [],
        protected: false,
        protectedReason: '',
      });
      return jsonResponse({ ok: true, volumes: this.volumes });
    }
    if (p === '/api/volumes/remove' && req.method === 'POST') {
      const body = req.bodyJson<{ name?: string }>();
      this.volumes = this.volumes.filter((v) => v.name !== body.name);
      return jsonResponse({ ok: true, volumes: this.volumes });
    }
    if (p === '/api/networks/create' && req.method === 'POST') {
      const body = req.bodyJson<{ name?: string; subnet?: string; gateway?: string; internal?: boolean }>();
      const name = String(body.name ?? '').trim();
      if (this.networks.some((n) => n.name === name)) {
        return errorResponse('同名网络已存在', 409, { errorCode: 'NETWORK_ALREADY_EXISTS' });
      }
      this.networks.push({
        id: Date.now().toString(16).padStart(64, '0').slice(-64),
        name,
        driver: 'bridge',
        scope: 'local',
        subnet: body.subnet?.trim() || '172.29.0.0/16',
        gateway: body.gateway?.trim() || '172.29.0.1',
        internal: Boolean(body.internal),
        containers: [],
        inUse: false,
        protected: false,
        protectedReason: '',
      });
      return jsonResponse({ ok: true, networks: this.networks });
    }
    if (p === '/api/networks/remove' && req.method === 'POST') {
      const body = req.bodyJson<{ id?: string; name?: string }>();
      this.networks = this.networks.filter((n) => (body.id ? n.id !== body.id : n.name !== body.name));
      return jsonResponse({ ok: true, networks: this.networks });
    }
    if (p === '/api/host-privilege/request/init' || p === '/api/host-privilege/revoke/init') {
      const kind = p.includes('/request/') ? ('request' as const) : ('revoke' as const);
      this.pendingChallengeNonce = `nonce-${Date.now()}`;
      const challenge = buildHostPrivilegeChallengeTriplet({
        challengeId: `hp-${Date.now()}`,
        kind,
        nonce: this.pendingChallengeNonce,
        issuedAtMs: Date.now(),
        expiresAtMs: Date.now() + 300_000,
        ttlSec: 300,
        minDelaySec: kind === 'request' ? 3 : 1,
      });
      return jsonResponse({
        ok: true,
        challenge: {
          ...challenge,
          kind,
          expiresAtMs: Date.now() + 300_000,
          ttlSec: 300,
          minDelaySec: kind === 'request' ? 3 : 1,
        },
      });
    }
    if (p === '/api/host-privilege/request/confirm') {
      return jsonResponse({ ok: true, confirmed: true });
    }
    if (p === '/api/host-privilege/request/cancel' || p === '/api/host-privilege/revoke/cancel') {
      return jsonResponse({ ok: true });
    }
    if (p === '/api/host-privilege/request') {
      this.hostPrivilege = {
        state: 'PENDING',
        enabled: false,
        pendingCode: 'XMHUB-7A9C',
        pendingExpiresAtMs: Date.now() + 600_000,
        pendingRemainingSec: 600,
        enabledAtMs: null,
        expiresAtMs: null,
        enabledVia: null,
        updatedAtMs: Date.now(),
        sshApproveCommand: 'sudo xmhub-dockerctl-hostpriv approve XMHUB-7A9C',
        sshRequestCommand: 'sudo xmhub-dockerctl-hostpriv request',
        sshRevokeCommand: 'sudo xmhub-dockerctl-hostpriv revoke',
      };
      return jsonResponse({ ok: true, hostPrivilege: this.hostPrivilege });
    }
    if (p === '/api/host-privilege/revoke' || p === '/api/host-privilege/pending/cancel') {
      this.hostPrivilege = {
        state: 'DISABLED',
        enabled: false,
        pendingCode: '',
        pendingExpiresAtMs: null,
        pendingRemainingSec: 0,
        enabledAtMs: null,
        expiresAtMs: null,
        enabledVia: null,
        updatedAtMs: Date.now(),
        sshApproveCommand: '',
        sshRequestCommand: 'sudo xmhub-dockerctl-hostpriv request',
        sshRevokeCommand: 'sudo xmhub-dockerctl-hostpriv revoke',
      };
      return jsonResponse({ ok: true, hostPrivilege: this.hostPrivilege });
    }
    return errorResponse(`Unsupported dockerctl endpoint: ${req.method} ${p}`, 404);
  }
}
