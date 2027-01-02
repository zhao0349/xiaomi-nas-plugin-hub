import {
  isProtectedDockerContainer,
  type DockerContainerItem,
  type DockerHostPrivilegeStatus,
} from '../../../frontend/src/lib/pluginWorkbenches';
import {
  normalizeDockerContainerConfigSpec,
  validateDockerResourceLimitInput,
  type DockerContainerConfigSpec,
} from '../../../frontend/src/lib/dockerStandalone';
import { errorResponse, jsonResponse, type DemoRequestContext } from './types';

export function createInitialDockerContainers(): DockerContainerItem[] {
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
}

export function createInitialDockerContainerConfigs(): Map<string, DockerContainerConfigSpec> {
  return new Map<string, DockerContainerConfigSpec>([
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
}

function collectHostPrivilegeFindings(
  spec: DockerContainerConfigSpec,
): { protectedPathError?: Response; findings: string[] } {
  const findings: string[] = [];
  if (spec.privileged) findings.push('privileged: true');
  if (spec.network === 'host') findings.push('network: host');
  if (spec.devices.length > 0) findings.push(`devices (${spec.devices.length})`);
  for (const m of spec.mounts) {
    if (m.type === 'bind') {
      if (m.source.startsWith('/data/docker') || /^\/nas\/pool0\/[^/]+\/bak(\/|$)/.test(m.source)) {
        return {
          protectedPathError: errorResponse(`路径 ${m.source} 属于系统受保护目录，禁止挂载`, 403, {
            errorCode: 'PROTECTED_HOST_PATH_DENIED',
          }),
          findings,
        };
      }
      if (!/^\/nas\/pool0\/[^/]+\/data(\/|$)/.test(m.source)) {
        findings.push(`bind: ${m.source}`);
      }
    }
  }
  return { findings };
}

function formatPortSummary(spec: DockerContainerConfigSpec): string {
  return spec.ports.length > 0
    ? spec.ports
        .map((pm) => `${pm.hostIp || '0.0.0.0'}:${pm.hostPort}->${pm.containerPort}/${pm.protocol}`)
        .join(', ')
    : '无端口映射';
}

export function handleDockerStandaloneRequest(
  req: DemoRequestContext,
  p: string,
  state: {
    containers: DockerContainerItem[];
    containerConfigs: Map<string, DockerContainerConfigSpec>;
    hostPrivilege: DockerHostPrivilegeStatus;
  },
): Response | null {
  if (p === '/api/containers/config' && req.method === 'GET') {
    const ref = String(req.searchParams.get('id') ?? '').trim();
    const target = state.containers.find((c) => c.id === ref || c.name === ref);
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
      state.containerConfigs.get(target.name) ??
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
    const target = state.containers.find((c) => c.id === ref || c.name === ref);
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
    const existingCfg = state.containerConfigs.get(target.name);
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
      containers: state.containers,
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
    if (state.containers.some((c) => c.name === spec.name)) {
      return errorResponse(`容器名称 ${spec.name} 已存在`, 409, {
        errorCode: 'CONTAINER_NAME_CONFLICT',
      });
    }
    const { protectedPathError, findings } = collectHostPrivilegeFindings(spec);
    if (protectedPathError) return protectedPathError;
    if (findings.length > 0) {
      if (!state.hostPrivilege.enabled) {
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
    const item: DockerContainerItem = {
      id: newId,
      name: spec.name,
      image: spec.image,
      state: start ? 'running' : 'exited',
      statusText: start ? '运行中 · 刚刚创建' : '已创建 · 未启动',
      ports: formatPortSummary(spec),
      cpuPercent: start ? 1.2 : 0,
      memoryText: start ? '48 MB' : '0 MB',
      cpuLimitCores: spec.cpuLimitCores,
      memoryLimitBytes: spec.memoryLimitBytes,
      restartPolicy: spec.restartPolicy,
    };
    state.containers.unshift(item);
    state.containerConfigs.set(spec.name, spec);
    return jsonResponse({
      ok: true,
      containerId: newId,
      containerName: spec.name,
      started: start,
      containers: state.containers,
    });
  }

  if (p === '/api/containers/recreate' && req.method === 'POST') {
    const body = req.bodyJson<
      Partial<DockerContainerConfigSpec> & { id?: string; confirmHostPrivilege?: boolean }
    >();
    const ref = String(body.id ?? '').trim();
    const target = state.containers.find((c) => c.id === ref || c.name === ref);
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
    const spec = normalizeDockerContainerConfigSpec({ ...body, name: target.name });
    if (!spec || !spec.image) {
      return errorResponse('镜像名称不能为空', 400, { errorCode: 'INVALID_IMAGE_REF' });
    }
    const { protectedPathError, findings } = collectHostPrivilegeFindings(spec);
    if (protectedPathError) return protectedPathError;
    if (findings.length > 0) {
      if (!state.hostPrivilege.enabled) {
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
    target.ports = formatPortSummary(spec);
    target.statusText = wasRunning ? '运行中 · 刚刚重建' : '已停止 · 刚刚重建';
    state.containerConfigs.set(target.name, spec);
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
      containers: state.containers,
    });
  }

  return null;
}
