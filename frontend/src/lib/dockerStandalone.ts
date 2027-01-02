import type { DockerContainerItem, DockerRestartPolicy } from './pluginWorkbenches';

export interface DockerContainerPortMapping {
  hostIp?: string;
  hostPort?: number;
  containerPort: number;
  protocol: 'tcp' | 'udp';
}

export interface DockerContainerMountSpec {
  type: 'bind' | 'volume';
  source: string;
  target: string;
  readOnly: boolean;
}

export interface DockerContainerEnvVar {
  key: string;
  value: string;
}

export interface DockerContainerConfigSpec {
  schemaVersion: number;
  kind: 'dockerctl.container-config';
  name: string;
  image: string;
  restartPolicy: DockerRestartPolicy;
  network: string;
  ports: DockerContainerPortMapping[];
  mounts: DockerContainerMountSpec[];
  env: DockerContainerEnvVar[];
  cpuLimitCores: number;
  memoryLimitBytes: number;
  privileged: boolean;
  devices: string[];
}

export type DockerContainerWizardMode = 'create' | 'duplicate' | 'edit';

export function resolveDockerContainerUpgradeEligibility(
  container: Pick<
    DockerContainerItem,
    'name' | 'protectedSystem' | 'composeProject' | 'managedByHub' | 'upgradeSupported' | 'upgradeDisabledReason'
  >,
): { supported: boolean; reason: string } {
  const normalizedName = container.name.trim().replace(/^\/+/, '').toLowerCase();
  if (container.protectedSystem || normalizedName === 'miot_central') {
    return {
      supported: false,
      reason: container.upgradeDisabledReason || '小米 NAS 系统核心容器 miot_central 禁止单容器重建升级',
    };
  }
  if (container.managedByHub) {
    return {
      supported: false,
      reason: container.upgradeDisabledReason || '插件托管容器请在对应插件工作台管理或升级',
    };
  }
  if (container.composeProject) {
    return {
      supported: false,
      reason:
        container.upgradeDisabledReason ||
        `属于 Compose 编排栈「${container.composeProject}」，请在「Compose 编排」页更新`,
    };
  }
  if (container.upgradeSupported === false || container.name.includes('-upgrade-bak-')) {
    return {
      supported: false,
      reason: container.upgradeDisabledReason || '当前容器不支持直接重建升级',
    };
  }
  return { supported: true, reason: '' };
}

export const DOCKER_MIN_MEMORY_LIMIT_MIB = 16;
export const DOCKER_MAX_MEMORY_LIMIT_MIB = 1024 * 1024;
export const DOCKER_MIN_CPU_LIMIT_CORES = 0.05;
export const DOCKER_MAX_CPU_LIMIT_CORES = 128;

export function formatDockerCpuLimit(cores?: number): string {
  if (!cores || !Number.isFinite(cores) || cores <= 0) {
    return '不限';
  }
  const rounded = Number(cores.toFixed(2));
  return `${rounded} 核`;
}

export function formatDockerMemoryLimit(bytes?: number): string {
  if (!bytes || !Number.isFinite(bytes) || bytes <= 0) {
    return '不限';
  }
  const mib = bytes / (1024 * 1024);
  if (mib >= 1024 && Number.isInteger(Number((mib / 1024).toFixed(2)))) {
    return `${Number((mib / 1024).toFixed(2))} GiB`;
  }
  if (mib >= 1024) {
    return `${(mib / 1024).toFixed(2).replace(/\.?0+$/, '')} GiB`;
  }
  return `${Math.round(mib)} MiB`;
}

export function validateDockerResourceLimitInput(
  cpuInput: string,
  memoryMibInput: string,
): { ok: true; cpuLimitCores: number; memoryLimitBytes: number } | { ok: false; error: string } {
  const cpuTrim = cpuInput.trim();
  const memTrim = memoryMibInput.trim();
  let cpuLimitCores = 0;
  if (cpuTrim !== '' && cpuTrim !== '0') {
    const parsedCpu = Number(cpuTrim);
    if (!Number.isFinite(parsedCpu) || parsedCpu < 0) {
      return { ok: false, error: 'CPU 上限必须为非负数字（留空或 0 表示不限制）' };
    }
    if (parsedCpu > 0 && (parsedCpu < DOCKER_MIN_CPU_LIMIT_CORES || parsedCpu > DOCKER_MAX_CPU_LIMIT_CORES)) {
      return {
        ok: false,
        error: `CPU 上限须在 ${DOCKER_MIN_CPU_LIMIT_CORES} 至 ${DOCKER_MAX_CPU_LIMIT_CORES} 核之间（留空或 0 表示不限制）`,
      };
    }
    cpuLimitCores = Number(parsedCpu.toFixed(4));
  }
  let memoryLimitBytes = 0;
  if (memTrim !== '' && memTrim !== '0') {
    const parsedMem = Number(memTrim);
    if (!Number.isFinite(parsedMem) || !Number.isInteger(parsedMem) || parsedMem < 0) {
      return { ok: false, error: '内存上限必须为非负整数（单位 MiB，留空或 0 表示不限制）' };
    }
    if (parsedMem > 0 && (parsedMem < DOCKER_MIN_MEMORY_LIMIT_MIB || parsedMem > DOCKER_MAX_MEMORY_LIMIT_MIB)) {
      return {
        ok: false,
        error: `内存上限须在 ${DOCKER_MIN_MEMORY_LIMIT_MIB} 至 ${DOCKER_MAX_MEMORY_LIMIT_MIB} MiB 之间（留空或 0 表示不限制）`,
      };
    }
    memoryLimitBytes = parsedMem * 1024 * 1024;
  }
  return { ok: true, cpuLimitCores, memoryLimitBytes };
}

export function normalizeDockerContainerConfigSpec(raw: unknown): DockerContainerConfigSpec | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  const name = typeof obj.name === 'string' ? obj.name.trim() : '';
  const image = typeof obj.image === 'string' ? obj.image.trim() : '';
  const rawPolicy = typeof obj.restartPolicy === 'string' ? obj.restartPolicy.trim() : 'unless-stopped';
  const restartPolicy: DockerRestartPolicy =
    rawPolicy === 'no' || rawPolicy === 'always' || rawPolicy === 'unless-stopped' || rawPolicy === 'on-failure'
      ? rawPolicy
      : 'unless-stopped';
  const network = typeof obj.network === 'string' && obj.network.trim() ? obj.network.trim() : 'bridge';

  const ports: DockerContainerPortMapping[] = [];
  if (Array.isArray(obj.ports)) {
    for (const item of obj.ports) {
      if (!item || typeof item !== 'object') continue;
      const p = item as Record<string, unknown>;
      const containerPort = Number(p.containerPort);
      if (!Number.isInteger(containerPort) || containerPort < 1 || containerPort > 65535) continue;
      const protocol: 'tcp' | 'udp' = p.protocol === 'udp' ? 'udp' : 'tcp';
      const rawHostPort = p.hostPort;
      const hostPort =
        rawHostPort !== undefined && rawHostPort !== null && rawHostPort !== ''
          ? Number(rawHostPort)
          : undefined;
      const entry: DockerContainerPortMapping = { containerPort, protocol };
      if (hostPort !== undefined && Number.isInteger(hostPort) && hostPort >= 1 && hostPort <= 65535) {
        entry.hostPort = hostPort;
      }
      if (typeof p.hostIp === 'string' && p.hostIp.trim()) {
        entry.hostIp = p.hostIp.trim();
      }
      ports.push(entry);
    }
  }

  const mounts: DockerContainerMountSpec[] = [];
  if (Array.isArray(obj.mounts)) {
    for (const item of obj.mounts) {
      if (!item || typeof item !== 'object') continue;
      const m = item as Record<string, unknown>;
      const type: 'bind' | 'volume' = m.type === 'volume' ? 'volume' : 'bind';
      const source = typeof m.source === 'string' ? m.source.trim() : '';
      const target = typeof m.target === 'string' ? m.target.trim() : '';
      if (!source || !target) continue;
      mounts.push({ type, source, target, readOnly: Boolean(m.readOnly) });
    }
  }

  const env: DockerContainerEnvVar[] = [];
  if (Array.isArray(obj.env)) {
    for (const item of obj.env) {
      if (typeof item === 'string' && item.includes('=')) {
        const eqIdx = item.indexOf('=');
        const key = item.slice(0, eqIdx).trim();
        const value = item.slice(eqIdx + 1);
        if (key) env.push({ key, value });
      } else if (item && typeof item === 'object') {
        const e = item as Record<string, unknown>;
        const key = typeof e.key === 'string' ? e.key.trim() : '';
        const value = e.value === undefined || e.value === null ? '' : String(e.value);
        if (key) env.push({ key, value });
      }
    }
  }

  const rawCpu = Number(obj.cpuLimitCores ?? 0);
  const cpuLimitCores = Number.isFinite(rawCpu) && rawCpu > 0 ? Number(rawCpu.toFixed(4)) : 0;
  const rawMem = Number(obj.memoryLimitBytes ?? 0);
  const memoryLimitBytes = Number.isFinite(rawMem) && rawMem > 0 ? Math.floor(rawMem) : 0;
  const devices = Array.isArray(obj.devices)
    ? obj.devices.filter((d): d is string => typeof d === 'string' && Boolean(d.trim())).map((d) => d.trim())
    : [];

  return {
    schemaVersion: 1,
    kind: 'dockerctl.container-config',
    name,
    image,
    restartPolicy,
    network,
    ports,
    mounts,
    env,
    cpuLimitCores,
    memoryLimitBytes,
    privileged: Boolean(obj.privileged),
    devices,
  };
}

export function parseImportedDockerContainerConfigJson(
  rawText: string,
): { ok: true; config: DockerContainerConfigSpec } | { ok: false; error: string } {
  const trimmed = rawText.trim();
  if (!trimmed) {
    return { ok: false, error: '请先选择或粘贴容器配置 JSON 内容' };
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(trimmed);
  } catch {
    return { ok: false, error: 'JSON 语法无效，请检查导入文件内容' };
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    return { ok: false, error: '配置文件顶层必须为 JSON 对象' };
  }
  const obj = parsed as Record<string, unknown>;
  const candidate =
    obj.config && typeof obj.config === 'object' && !Array.isArray(obj.config)
      ? (obj.config as Record<string, unknown>)
      : obj;
  if (candidate.kind !== undefined && candidate.kind !== 'dockerctl.container-config') {
    return { ok: false, error: '不支持的 JSON 配置类型（期望 dockerctl.container-config）' };
  }
  const normalized = normalizeDockerContainerConfigSpec(candidate);
  if (!normalized || !normalized.image) {
    return { ok: false, error: '导入配置缺少必需的 image 镜像字段' };
  }
  return { ok: true, config: normalized };
}

export function validateDockerWizardBasicStep(input: {
  name: string;
  image: string;
  cpuInput: string;
  memoryMibInput: string;
}):
  | { ok: true; trimmedName: string; trimmedImage: string; cpuLimitCores: number; memoryLimitBytes: number }
  | { ok: false; error: string } {
  const trimmedName = input.name.trim();
  const trimmedImage = input.image.trim();
  if (!trimmedName) {
    return { ok: false, error: '请填写容器名称' };
  }
  if (!trimmedImage) {
    return { ok: false, error: '请填写目标镜像名称与标签' };
  }
  const limitValidation = validateDockerResourceLimitInput(input.cpuInput, input.memoryMibInput);
  if (!limitValidation.ok) {
    return { ok: false, error: limitValidation.error };
  }
  return {
    ok: true,
    trimmedName,
    trimmedImage,
    cpuLimitCores: limitValidation.cpuLimitCores,
    memoryLimitBytes: limitValidation.memoryLimitBytes,
  };
}

export interface DockerWizardFileReaderLike {
  result: string | ArrayBuffer | null;
  onload: ((ev: ProgressEvent<FileReader>) => unknown) | null;
  onerror: ((ev: ProgressEvent<FileReader>) => unknown) | null;
  onabort?: ((ev: ProgressEvent<FileReader>) => unknown) | null;
  abort?: () => void;
  readAsText: (file: Blob, encoding?: string) => void;
}

export interface DockerWizardFileImportCallbacks {
  onSuccess: (config: DockerContainerConfigSpec) => void;
  onError: (error: string) => void;
}

export interface DockerWizardFileImportController {
  beginSession: () => void;
  invalidateSession: () => void;
  cancelPendingRead: () => void;
  setBusy: (busy: boolean) => void;
  isBusy: () => boolean;
  importJsonText: (rawText: string, callbacks: DockerWizardFileImportCallbacks) => boolean;
  readFile: (file: Blob, callbacks: DockerWizardFileImportCallbacks) => boolean;
}

export function createDockerWizardFileImportController(
  createReader: () => DockerWizardFileReaderLike = () => new FileReader(),
): DockerWizardFileImportController {
  let sessionId = 0;
  let readSeq = 0;
  let busy = false;
  let activeReader: DockerWizardFileReaderLike | null = null;

  const abortActiveReader = () => {
    const reader = activeReader;
    activeReader = null;
    if (!reader) return;
    try {
      reader.abort?.();
    } catch {
      // Ignore abort errors from readers that already settled.
    }
  };

  return {
    beginSession() {
      sessionId += 1;
      readSeq += 1;
      busy = false;
      abortActiveReader();
    },
    invalidateSession() {
      sessionId += 1;
      readSeq += 1;
      busy = false;
      abortActiveReader();
    },
    cancelPendingRead() {
      readSeq += 1;
      abortActiveReader();
    },
    setBusy(nextBusy) {
      busy = nextBusy;
      if (nextBusy) {
        readSeq += 1;
        abortActiveReader();
      }
    },
    isBusy() {
      return busy;
    },
    importJsonText(rawText, callbacks) {
      if (busy) {
        return false;
      }
      readSeq += 1;
      abortActiveReader();
      const parsed = parseImportedDockerContainerConfigJson(rawText);
      if (!parsed.ok) {
        callbacks.onError(parsed.error);
        return false;
      }
      callbacks.onSuccess(parsed.config);
      return true;
    },
    readFile(file, callbacks) {
      if (busy) {
        return false;
      }
      readSeq += 1;
      abortActiveReader();
      const capturedSession = sessionId;
      const capturedReadSeq = readSeq;
      const reader = createReader();
      activeReader = reader;

      const isCurrent = () => !busy && sessionId === capturedSession && readSeq === capturedReadSeq;

      reader.onload = () => {
        if (activeReader === reader) {
          activeReader = null;
        }
        if (!isCurrent()) {
          return;
        }
        const parsed = parseImportedDockerContainerConfigJson(
          typeof reader.result === 'string' ? reader.result : '',
        );
        if (!parsed.ok) {
          callbacks.onError(parsed.error);
          return;
        }
        callbacks.onSuccess(parsed.config);
      };

      reader.onerror = () => {
        if (activeReader === reader) {
          activeReader = null;
        }
        if (!isCurrent()) {
          return;
        }
        callbacks.onError('读取本地 JSON 文件失败');
      };

      reader.onabort = () => {
        if (activeReader === reader) {
          activeReader = null;
        }
      };

      reader.readAsText(file, 'utf-8');
      return true;
    },
  };
}
