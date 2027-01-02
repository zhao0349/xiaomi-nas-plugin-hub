import {
  isProtectedDockerContainer,
  sortDockerImages,
  type DockerContainerItem,
  type DockerImageItem,
  type DockerImageSortOrder,
} from '../../../adapters/dockerctl/frontend/model';
import {
  buildHostPrivilegeChallengeTriplet,
  type DockerHostPrivilegeStatus,
} from '../../../frontend/src/lib/pluginWorkbenches';
import type {
  DockerNetworkItem,
  DockerVolumeItem,
} from '../../../adapters/dockerctl/frontend/topologyModel';
import { DockerComposeHandler } from './docker/compose';
import { createInitialDockerMockFixtures } from './docker/fixtures';
import { errorResponse, jsonResponse, type DemoEndpointHandler, type DemoRequestContext } from './types';

export class DockerMock implements DemoEndpointHandler {
  private containers: DockerContainerItem[] = [];
  private images: DockerImageItem[] = [];
  private volumes: DockerVolumeItem[] = [];
  private networks: DockerNetworkItem[] = [];
  private hostPrivilege!: DockerHostPrivilegeStatus;
  private pendingChallengeNonce = '';
  private opSeq = 0;
  private readonly composeHandler = new DockerComposeHandler();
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
    const seed = createInitialDockerMockFixtures();
    this.containers = seed.containers;
    this.images = seed.images;
    this.volumes = seed.volumes;
    this.networks = seed.networks;
    const nowSec = Math.floor(Date.now() / 1000);
    this.composeHandler.reset(nowSec, this.containers);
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

  private overviewPayload() {
    const composeStacks = this.composeHandler.refreshComposeStacks(this.containers);
    return {
      ok: true,
      containers: this.containers,
      images: this.images,
      volumes: this.volumes,
      networks: this.networks,
      composeStacks,
      unconfirmedComposeDeployments: [],
      pendingContainerUpgrades: [],
      composeEngine: this.composeHandler.getComposeEngine(),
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
    const composeResponse = this.composeHandler.handle(req, {
      getContainers: () => this.containers,
      setContainers: (next) => {
        this.containers = next;
      },
      notifyOpSucceeded: (title, detail, testId) => this.notifyOpSucceeded(title, detail, testId),
    });
    if (composeResponse) return composeResponse;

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
