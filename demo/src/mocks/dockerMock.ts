import {
  buildHostPrivilegeChallengeTriplet,
  DOCKER_IMAGE_SORT_OPTIONS,
  isProtectedDockerContainer,
  sortDockerImages,
  type DockerComposeEngineStatus,
  type DockerComposeStackItem,
  type DockerContainerItem,
  type DockerHostPrivilegeStatus,
  type DockerImageItem,
  type DockerNetworkItem,
  type DockerVolumeItem,
} from '../../../frontend/src/lib/pluginWorkbenches';
import {
  dispatchRoutes,
  errorResponse,
  okResponse,
  type DemoEndpointHandler,
  type DemoRequestContext,
} from './types';

function makeHostPrivilege(state: 'DISABLED' | 'PENDING' = 'DISABLED'): DockerHostPrivilegeStatus {
  const now = Date.now();
  return {
    state, enabled: false, pendingCode: state === 'PENDING' ? 'XMHUB-7A9C' : '',
    pendingExpiresAtMs: state === 'PENDING' ? now + 600_000 : null, pendingRemainingSec: state === 'PENDING' ? 600 : 0,
    enabledAtMs: null, expiresAtMs: null, enabledVia: null, updatedAtMs: now,
    sshApproveCommand: state === 'PENDING' ? 'sudo xmhub-dockerctl-hostpriv approve XMHUB-7A9C' : '',
    sshRequestCommand: 'sudo xmhub-dockerctl-hostpriv request',
    sshRevokeCommand: 'sudo xmhub-dockerctl-hostpriv revoke',
  };
}

export class DockerMock implements DemoEndpointHandler {
  private containers: DockerContainerItem[] = [];
  private images: DockerImageItem[] = [];
  private volumes: DockerVolumeItem[] = [];
  private networks: DockerNetworkItem[] = [];
  private composeFiles: Record<string, { yaml: string; env: Record<string, string>; updatedAt: number }> = {};
  private composeEngine!: DockerComposeEngineStatus;
  private hostPrivilege!: DockerHostPrivilegeStatus;
  private opSeq = 0;
  private readonly onNotify?: (payload: Record<string, unknown>) => void;

  constructor(onNotify?: (payload: Record<string, unknown>) => void) {
    this.onNotify = onNotify;
    this.reset();
  }

  private notifyOp(title: string, detail: string, testId: string): void {
    this.onNotify?.({
      id: `dockerctl:op:demo-${Date.now()}-${++this.opSeq}`, ownerPluginId: 'dockerctl', ownerLabel: 'Docker 控制台',
      title, status: 'succeeded', stage: '已完成', progressMode: 'determinate', percent: 100, detail, testId,
    });
  }

  reset(): void {
    this.containers = [
      { id: 'c-miot-central', name: 'miot_central', image: 'registry.mi.com/nas/miot-central:2.4.1', state: 'running', statusText: '运行中 · 已持续 18 天', ports: '127.0.0.1:8123->8123/tcp', cpuPercent: 1.8, memoryText: '148 MB', restartPolicy: 'always', protectedSystem: true },
      { id: 'c-jellyfin', name: 'jellyfin-hw', image: 'jellyfin/jellyfin:10.9.11', state: 'running', statusText: '运行中 · 已持续 6 天', ports: '0.0.0.0:8096->8096/tcp', cpuPercent: 14.2, memoryText: '920 MB', restartPolicy: 'unless-stopped' },
      { id: 'c-immich', name: 'immich-server', image: 'ghcr.io/immich-app/immich-server:release', state: 'running', statusText: '运行中 · 已持续 4 天', ports: '0.0.0.0:2283->3001/tcp', cpuPercent: 6.4, memoryText: '1.24 GB', restartPolicy: 'unless-stopped', composeProject: 'media-stack' },
      { id: 'c-watchtower', name: 'watchtower-once', image: 'containrrr/watchtower:latest', state: 'exited', statusText: '已停止 (Exit 0) · 9 小时前', ports: '无端口映射', cpuPercent: 0, memoryText: '0 MB', restartPolicy: 'no' },
    ];
    this.images = [
      { id: 'sha256:9f82a1', repository: 'ghcr.io/immich-app/immich-server', tag: 'release', sizeText: '1.38 GB', pulledAtMs: 1762600000000, createdAtMs: 1762100000000, pulledAtLabel: '2 小时前拉取', createdAtLabel: '2026-11-02 创建', inUse: true },
      { id: 'sha256:7d31b8', repository: 'jellyfin/jellyfin', tag: '10.9.11', sizeText: '1.06 GB', pulledAtMs: 1762200000000, createdAtMs: 1762400000000, pulledAtLabel: '5 天前拉取', createdAtLabel: '2026-11-05 创建', inUse: true },
      { id: 'sha256:3c09e4', repository: 'containrrr/watchtower', tag: 'latest', sizeText: '28.4 MB', pulledAtMs: 1761500000000, createdAtMs: 1761800000000, pulledAtLabel: '14 天前拉取', createdAtLabel: '2026-10-28 创建', inUse: false },
    ];
    this.volumes = [
      { name: 'miot_data', driver: 'local', mountpoint: '/var/lib/docker/volumes/miot_data/_data', scope: 'local', createdAt: '2026-10-01T08:00:00Z', labels: {}, inUse: true, containers: ['miot_central'], protected: true, protectedReason: '原厂容器 miot_central 使用此卷' },
      { name: 'jellyfin_config', driver: 'local', mountpoint: '/var/lib/docker/volumes/jellyfin_config/_data', scope: 'local', createdAt: '2026-10-18T12:30:00Z', labels: {}, inUse: true, containers: ['jellyfin-hw'], protected: false, protectedReason: '' },
      { name: 'immich_pgdata', driver: 'local', mountpoint: '/var/lib/docker/volumes/immich_pgdata/_data', scope: 'local', createdAt: '2026-10-20T09:15:00Z', labels: {}, inUse: false, containers: [], protected: false, protectedReason: '' },
    ];
    this.networks = [
      { id: 'a'.repeat(64), name: 'bridge', driver: 'bridge', scope: 'local', subnet: '172.17.0.0/16', gateway: '172.17.0.1', internal: false, containers: ['jellyfin-hw'], inUse: true, protected: true, protectedReason: 'Docker 或 NAS 系统网络' },
      { id: 'c'.repeat(64), name: 'media_net', driver: 'bridge', scope: 'local', subnet: '172.28.0.0/16', gateway: '172.28.0.1', internal: false, containers: [], inUse: false, protected: false, protectedReason: '' },
    ];
    const nowSec = Math.floor(Date.now() / 1000);
    this.composeFiles = {
      'media-stack': {
        yaml: 'services:\n  immich-server:\n    image: ghcr.io/immich-app/immich-server:release\n    environment:\n      DB_PASSWORD: "${DB_PASSWORD}"\n    ports:\n      - "${IMMICH_PORT:-2283}:3001"\n    restart: unless-stopped',
        env: { IMMICH_PORT: '2283', TZ: 'Asia/Shanghai', DB_PASSWORD: 'demo-immich-secret-password' },
        updatedAt: nowSec - 86_400,
      },
      'home-automation': {
        yaml: 'services:\n  homeassistant:\n    image: ghcr.io/home-assistant/home-assistant:stable\n    ports:\n      - "${HA_PORT:-8123}:8123"\n    restart: unless-stopped',
        env: { HA_PORT: '8123' },
        updatedAt: nowSec - 172_800,
      },
    };
    this.composeEngine = {
      available: true, source: 'managed_binary', version: 'v2.40.3', binaryPath: '/data/plugin/dockerctl/bin/docker-compose',
      managedInstalled: true, managedBinaryPath: '/data/plugin/dockerctl/bin/docker-compose', managedTrusted: true,
      managedDigestTrustSource: 'official_trusted', managedSha256: 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855',
      canUninstallManaged: true,
      defaultRelease: { version: 'v2.40.3', url: 'https://github.com/docker/compose/releases/download/v2.40.3/docker-compose-linux-aarch64', sha256: 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855' },
    };
    this.hostPrivilege = makeHostPrivilege('DISABLED');
  }

  private stackSummaries(): DockerComposeStackItem[] {
    return Object.entries(this.composeFiles).map(([name, meta]) => {
      const linked = this.containers.filter((c) => c.composeProject === name);
      const runningCount = linked.filter((c) => c.state === 'running' || c.state === 'restarting').length;
      const status = linked.length === 0 ? 'empty' : runningCount === linked.length ? 'running' : runningCount > 0 ? 'partial' : 'stopped';
      const envCount = Object.keys(meta.env).length;
      return {
        name, updatedAt: meta.updatedAt, status, serviceCount: Math.max(1, linked.length), runningCount, totalCount: linked.length,
        hasEnv: envCount > 0, envCount,
        containers: linked.map(({ id, name: cn, image, state, statusText, ports }) => ({ id, name: cn, image, state, statusText, ports })),
      };
    });
  }

  private privilegeSnapshot() {
    if (this.hostPrivilege.pendingExpiresAtMs) {
      const seconds = Math.ceil((this.hostPrivilege.pendingExpiresAtMs - Date.now()) / 1000);
      if (seconds <= 0) this.hostPrivilege = makeHostPrivilege('DISABLED');
      else this.hostPrivilege.pendingRemainingSec = seconds;
    }
    return this.hostPrivilege;
  }

  private setStackRunning(name: string, running: boolean) {
    for (const c of this.containers.filter(c => c.composeProject === name)) {
      c.state = running ? 'running' : 'exited';
      c.statusText = running ? '运行中 · 刚刚操作' : '已停止 · 刚刚操作';
    }
  }

  handle(req: DemoRequestContext): Response {
    return dispatchRoutes(req, {
      'GET /api/overview': () => okResponse({
        containers: this.containers, images: this.images, volumes: this.volumes, networks: this.networks,
        composeStacks: this.stackSummaries(), unconfirmedComposeDeployments: [], pendingContainerUpgrades: [],
        composeEngine: this.composeEngine, hostPrivilege: this.privilegeSnapshot(), operations: [],
      }),
      'GET /api/images': () => {
        const requested = req.searchParams.get('sort') ?? 'pulled_desc';
        const sort = DOCKER_IMAGE_SORT_OPTIONS.find(option => option.value === requested)?.value;
        if (!sort) return errorResponse('无效的镜像排序方式', 400, { errorCode: 'INVALID_SORT_ORDER' });
        return okResponse({ images: sortDockerImages(this.images, sort) });
      },
      'GET /api/volumes': () => okResponse({ volumes: this.volumes }),
      'GET /api/networks': () => okResponse({ networks: this.networks }),
      'GET /api/compose/engine': () => okResponse({ composeEngine: this.composeEngine }),
      'GET /api/compose/stack': () => {
        const name = String(req.searchParams.get('name') ?? '').trim().toLowerCase();
        const reveal = ['1', 'true'].includes(String(req.searchParams.get('reveal') ?? '').toLowerCase());
        const stack = this.composeFiles[name];
        if (!stack) return errorResponse(`未找到编排栈 ${name}`, 404, { errorCode: 'COMPOSE_STACK_NOT_FOUND' });
        const env = Object.entries(stack.env).map(([key, value]) => {
          const secret = /(?:PASS|SECRET|TOKEN|KEY)/i.test(key);
          const masked = secret && !reveal;
          return { key, value: masked ? '' : value, secret, masked };
        });
        return okResponse({ stack: this.stackSummaries().find((s) => s.name === name) ?? { name, updatedAt: stack.updatedAt }, yaml: stack.yaml, hasSourceYaml: true, env, envRevealed: reveal, pendingUpdate: false });
      },
      'GET /api/host-privilege': () => okResponse({ hostPrivilege: this.privilegeSnapshot() }),
      'GET /api/operations': () => okResponse({ operations: [] }),
      'GET /api/containers/logs': () => {
        const cid = req.searchParams.get('id') ?? 'c-jellyfin';
        const c = this.containers.find((x) => x.id === cid || x.name === cid) ?? this.containers[0];
        const tail = Number(req.searchParams.get('tail') ?? 200);
        const timestamps = req.searchParams.get('timestamps') ?? '0';
        const since = req.searchParams.get('since');
        if (![100, 200, 500].includes(tail)) return errorResponse('无效的日志行数', 400, { errorCode: 'INVALID_TAIL' });
        if (!['0', '1'].includes(timestamps)) return errorResponse('无效的时间戳选项', 400, { errorCode: 'INVALID_TIMESTAMPS' });
        if (since && !Number.isFinite(Date.parse(since))) return errorResponse('无效的起始时间', 400, { errorCode: 'INVALID_SINCE' });
        const iso = (ms: number) => new Date(ms).toISOString().replace(/\.\d{3}Z$/, 'Z');
        const now = Date.now();
        const fetchedAt = iso(now);
        const count = since ? 1 : tail;
        const logs = Array.from({ length: count }, (_, i) => {
          const time = timestamps === '1' ? iso(now - (count - 1 - i) * 1000) + ' ' : '';
          const detail = since ? 'Incremental follow tick' : i % 2 ? 'Healthcheck passing' : `Memory footprint ${c.memoryText}`;
          return `${time}INFO ${c.name} · ${detail}`;
        }).join('\n');
        return okResponse({ containerId: c.id, logs, truncated: false, fetchedAt });
      },
      'POST /api/containers/restart-policy': () => {
        const b = req.bodyJson<{ id?: string; restartPolicy?: DockerContainerItem['restartPolicy'] }>();
        const targetId = String(b.id ?? '');
        this.containers = this.containers.map((c) => (c.id === targetId && b.restartPolicy ? { ...c, restartPolicy: b.restartPolicy } : c));
        return okResponse({ containerId: targetId, restartPolicy: b.restartPolicy ?? 'no' });
      },
      'POST /api/containers/action': () => {
        const b = req.bodyJson<{ id?: string; ids?: string[]; action?: string; confirmProtectedRestart?: boolean }>();
        if (b.confirmProtectedRestart !== undefined && typeof b.confirmProtectedRestart !== 'boolean') {
          return errorResponse('重启确认参数无效', 400, { errorCode: 'INVALID_FIELD_TYPE' });
        }
        const action = String(b.action || '');
        const ids = [b.id, ...(Array.isArray(b.ids) ? b.ids : [])].filter((x): x is string => Boolean(x));
        for (const ref of ids) {
          const target = this.containers.find((c) => c.id === ref || c.name === ref);
          const isProtected = Boolean(target?.protectedSystem) || isProtectedDockerContainer(target?.name ?? ref);
          if (isProtected && (action === 'stop' || action === 'remove')) {
            return errorResponse('系统核心守护容器 miot_central 受保护，禁止停止或删除', 403, { errorCode: 'PROTECTED_CONTAINER' });
          }
          if (action === 'remove' && target?.state === 'running') {
            return errorResponse('请先停止容器再删除', 409, { errorCode: 'CONTAINER_IN_USE' });
          }
          if (isProtected && action === 'restart' && !b.confirmProtectedRestart) {
            return errorResponse('重启核心守护容器需要机主二次确认', 409, { errorCode: 'PROTECTED_CONTAINER_CONFIRM_REQUIRED' });
          }
        }
        if (action === 'remove') {
          this.containers = this.containers.filter((c) => !ids.includes(c.id) && !ids.includes(c.name));
        } else {
          const start = action === 'start' || action === 'restart';
          this.containers = this.containers.map((c) => (!ids.includes(c.id) && !ids.includes(c.name) ? c : { ...c, state: start ? 'running' : 'exited', statusText: start ? '运行中 · 刚刚操作' : '已停止 · 刚刚操作', cpuPercent: start ? 2.8 : 0 }));
        }
        return okResponse({ action, targets: ids, containers: this.containers });
      },
      'POST /api/containers/upgrade': () => {
        const b = req.bodyJson<{ id?: string; targetImage?: string }>();
        const target = this.containers.find((c) => c.id === b.id || c.name === b.id);
        if (!target) return errorResponse('未找到目标容器', 404, { errorCode: 'CONTAINER_NOT_FOUND' });
        if (target.protectedSystem || isProtectedDockerContainer(target.name)) return errorResponse('系统核心守护容器禁止单容器升级', 403, { errorCode: 'PROTECTED_CONTAINER' });
        if (target.composeProject) return errorResponse(`请在 Compose 编排页更新「${target.composeProject}」`, 409, { errorCode: 'COMPOSE_CONTAINER_UNSUPPORTED' });
        const nextImage = String(b.targetImage ?? target.image).trim() || target.image;
        target.image = nextImage;
        target.statusText = '运行中 · 刚刚升级';
        this.notifyOp(`升级容器 ${target.name}`, `容器 ${target.name} 已升级至 ${nextImage}`, 'docker-container-upgrade-operation-card');
        return okResponse({ accepted: false, containerName: target.name, targetImage: nextImage, recreated: true, oldImageRetained: true, healthVerificationMode: 'running_stability_15s', healthVerificationSummary: '已完成重建与健康校验', containers: this.containers });
      },
      'POST /api/containers/upgrade/recover': () => okResponse({ pendingContainerUpgrades: [], containers: this.containers }),
      'POST /api/images/pull': () => {
        const ref = String(req.bodyJson<{ image?: string }>().image ?? '').trim();
        const [repository, tag = 'latest'] = ref.split(':');
        const now = Date.now();
        this.images.unshift({ id: `sha256:${now.toString(16).slice(-6)}`, repository, tag, sizeText: '286 MB', pulledAtMs: now, createdAtMs: now - 3600_000, pulledAtLabel: '刚刚拉取', createdAtLabel: '今日创建', inUse: false });
        this.notifyOp(`拉取镜像 ${repository}:${tag}`, `已完成镜像拉取：${repository}:${tag}`, 'docker-pull-operation-card');
        return okResponse({ pulledImage: `${repository}:${tag}` });
      },
      'POST /api/images/remove': () => {
        const removedImage = String(req.bodyJson<{ image?: string }>().image ?? '');
        this.images = this.images.filter((img) => `${img.repository}:${img.tag}` !== removedImage && img.id !== removedImage);
        return okResponse({ removedImage, images: sortDockerImages(this.images, 'pulled_desc') });
      },
      'POST /api/compose/up': () => {
        const b = req.bodyJson<{ stackName?: string; yaml?: string; env?: Record<string, string> | Array<{ key: string; value: string; keepExisting?: boolean }> }>();
        const stackName = String(b.stackName || 'media-stack').trim().toLowerCase();
        const existing = this.composeFiles[stackName];
        const nextEnv = Array.isArray(b.env)
          ? Object.fromEntries(b.env.map(item => [item.key, item.keepExisting ? existing?.env[item.key] ?? '' : item.value]))
          : b.env ?? existing?.env ?? {};
        this.composeFiles[stackName] = { yaml: String(b.yaml ?? existing?.yaml ?? 'services:\n  app:\n    image: nginx:alpine\n'), env: nextEnv, updatedAt: Math.floor(Date.now() / 1000) };
        if (!this.containers.some((c) => c.composeProject === stackName)) {
          this.containers.push({ id: `c-${stackName}-app`, name: `${stackName}-app-1`, image: 'nginx:alpine', state: 'running', statusText: '运行中 · 刚刚部署', ports: '无端口映射', cpuPercent: 2.1, memoryText: '96 MB', restartPolicy: 'unless-stopped', composeProject: stackName });
        }
        this.setStackRunning(stackName, true);
        this.notifyOp(`部署 Compose 栈 ${stackName}`, `已部署 Compose 编排栈：${stackName}`, 'docker-compose-up-operation-card');
        return okResponse({ accepted: false, stackName, composeStacks: this.stackSummaries() });
      },
      'POST /api/compose/action': () => {
        const b = req.bodyJson<{ stackName?: string; action?: string }>();
        const stackName = String(b.stackName ?? '').trim().toLowerCase();
        if (!this.composeFiles[stackName]) return errorResponse(`未找到编排栈 ${stackName}`, 404, { errorCode: 'COMPOSE_STACK_NOT_FOUND' });
        const running = b.action !== 'stop';
        this.setStackRunning(stackName, running);
        return okResponse({ stackName, action: b.action, composeStacks: this.stackSummaries(), containers: this.containers });
      },
      'POST /api/compose/pull': () => {
        const stackName = String(req.bodyJson<{ stackName?: string }>().stackName ?? '').trim().toLowerCase();
        if (!this.composeFiles[stackName]) return errorResponse(`未找到编排栈 ${stackName}`, 404, { errorCode: 'COMPOSE_STACK_NOT_FOUND' });
        this.setStackRunning(stackName, true);
        this.notifyOp(`拉取并更新 Compose 栈 ${stackName}`, `已更新 Compose 编排栈：${stackName}`, 'docker-compose-pull-operation-card');
        return okResponse({ accepted: false, stackName, composeStacks: this.stackSummaries() });
      },
      'POST /api/compose/down': () => {
        const b = req.bodyJson<{ stackName?: string; removeConfig?: boolean }>();
        const stackName = String(b.stackName ?? '').trim().toLowerCase();
        if (!this.composeFiles[stackName]) return errorResponse(`未找到编排栈 ${stackName}`, 404, { errorCode: 'COMPOSE_STACK_NOT_FOUND' });
        this.containers = this.containers.filter((c) => c.composeProject !== stackName);
        if (b.removeConfig) delete this.composeFiles[stackName];
        this.notifyOp(`清理 Compose 栈 ${stackName}`, `已移除 Compose 编排栈 ${stackName}`, 'docker-compose-down-operation-card');
        return okResponse({ accepted: false, stackName, removedConfig: Boolean(b.removeConfig), composeStacks: this.stackSummaries() });
      },
      'POST /api/compose/engine/install': () => {
        this.composeEngine = { ...this.composeEngine, available: true, source: 'managed_binary', managedInstalled: true, canUninstallManaged: true };
        this.notifyOp('安装受管 Compose 引擎', '已完成受管 Compose 引擎安装', 'docker-compose-engine-operation-card');
        return okResponse({ accepted: false, composeEngine: this.composeEngine });
      },
      'POST /api/compose/engine/uninstall': () => {
        this.composeEngine = { ...this.composeEngine, available: false, source: 'missing', managedInstalled: false, canUninstallManaged: false };
        return okResponse({ composeEngine: this.composeEngine });
      },
      'POST /api/volumes/create': () => {
        const name = String(req.bodyJson<{ name?: string }>().name ?? '').trim();
        if (this.volumes.some((v) => v.name === name)) return errorResponse('同名存储卷已存在', 409, { errorCode: 'VOLUME_ALREADY_EXISTS' });
        this.volumes.push({ name, driver: 'local', mountpoint: `/var/lib/docker/volumes/${name}/_data`, scope: 'local', createdAt: new Date().toISOString(), labels: {}, inUse: false, containers: [], protected: false, protectedReason: '' });
        return okResponse({ volumes: this.volumes });
      },
      'POST /api/volumes/remove': () => {
        const name = req.bodyJson<{ name?: string }>().name;
        this.volumes = this.volumes.filter((v) => v.name !== name);
        return okResponse({ volumes: this.volumes });
      },
      'POST /api/networks/create': () => {
        const b = req.bodyJson<{ name?: string; subnet?: string; gateway?: string; internal?: boolean }>();
        const name = String(b.name ?? '').trim();
        if (this.networks.some((n) => n.name === name)) return errorResponse('同名网络已存在', 409, { errorCode: 'NETWORK_ALREADY_EXISTS' });
        this.networks.push({ id: Date.now().toString(16).padStart(64, '0').slice(-64), name, driver: 'bridge', scope: 'local', subnet: b.subnet?.trim() || '172.29.0.0/16', gateway: b.gateway?.trim() || '172.29.0.1', internal: Boolean(b.internal), containers: [], inUse: false, protected: false, protectedReason: '' });
        return okResponse({ networks: this.networks });
      },
      'POST /api/networks/remove': () => {
        const b = req.bodyJson<{ id?: string; name?: string }>();
        this.networks = this.networks.filter((n) => (b.id ? n.id !== b.id : n.name !== b.name));
        return okResponse({ networks: this.networks });
      },
      'POST /api/host-privilege/request/init': () => okResponse({ challenge: { ...buildHostPrivilegeChallengeTriplet({ challengeId: `hp-${Date.now()}`, kind: 'request', nonce: `nonce-${Date.now()}`, issuedAtMs: Date.now(), expiresAtMs: Date.now() + 300_000, ttlSec: 300, minDelaySec: 3 }), kind: 'request', expiresAtMs: Date.now() + 300_000, ttlSec: 300, minDelaySec: 3 } }),
      'POST /api/host-privilege/revoke/init': () => okResponse({ challenge: { ...buildHostPrivilegeChallengeTriplet({ challengeId: `hp-${Date.now()}`, kind: 'revoke', nonce: `nonce-${Date.now()}`, issuedAtMs: Date.now(), expiresAtMs: Date.now() + 300_000, ttlSec: 300, minDelaySec: 1 }), kind: 'revoke', expiresAtMs: Date.now() + 300_000, ttlSec: 300, minDelaySec: 1 } }),
      'POST /api/host-privilege/request/confirm': () => okResponse({ confirmed: true }),
      'POST /api/host-privilege/request/cancel': () => okResponse(),
      'POST /api/host-privilege/revoke/cancel': () => okResponse(),
      'POST /api/host-privilege/request': () => { this.hostPrivilege = makeHostPrivilege('PENDING'); return okResponse({ hostPrivilege: this.privilegeSnapshot() }); },
      'POST /api/host-privilege/revoke': () => { this.hostPrivilege = makeHostPrivilege('DISABLED'); return okResponse({ hostPrivilege: this.privilegeSnapshot() }); },
      'POST /api/host-privilege/pending/cancel': () => { this.hostPrivilege = makeHostPrivilege('DISABLED'); return okResponse({ hostPrivilege: this.privilegeSnapshot() }); },
    }, 'dockerctl') as Response;
  }
}
