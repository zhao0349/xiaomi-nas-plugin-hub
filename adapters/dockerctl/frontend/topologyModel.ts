export interface DockerVolumeItem {
  name: string;
  driver: string;
  mountpoint: string;
  scope: string;
  createdAt: string;
  labels: Record<string, string>;
  inUse: boolean;
  containers: string[];
  protected: boolean;
  protectedReason: string;
}

export interface DockerNetworkItem {
  id: string;
  name: string;
  driver: string;
  scope: string;
  subnet: string;
  gateway: string;
  internal: boolean;
  containers: string[];
  inUse: boolean;
  protected: boolean;
  protectedReason: string;
}

export const DOCKER_RESOURCE_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/;
export const DOCKER_NETWORK_ID_RE = /^[0-9a-f]{64}$/;
export const DOCKER_SYSTEM_NETWORK_NAMES = new Set([
  'bridge',
  'host',
  'none',
  'docker_gwbridge',
  'miot_internal',
]);

export type DockerTopologyRemoveTarget =
  | {
      kind: 'volume';
      volume: DockerVolumeItem;
    }
  | {
      kind: 'network';
      network: DockerNetworkItem;
    };

export function normalizeDockerVolumesPayload(raw: unknown): DockerVolumeItem[] {
  if (!Array.isArray(raw)) {
    return [];
  }
  const out: DockerVolumeItem[] = [];
  for (const item of raw) {
    if (!item || typeof item !== 'object') {
      continue;
    }
    const row = item as Record<string, unknown>;
    const name = String(row.name ?? '').trim();
    if (!name) {
      continue;
    }
    const labels: Record<string, string> = {};
    if (row.labels && typeof row.labels === 'object' && !Array.isArray(row.labels)) {
      for (const [k, v] of Object.entries(row.labels as Record<string, unknown>)) {
        labels[String(k)] = String(v ?? '');
      }
    }
    const containers = Array.isArray(row.containers)
      ? row.containers.map((c) => String(c ?? '').trim()).filter(Boolean)
      : [];
    out.push({
      name,
      driver: String(row.driver ?? 'local') || 'local',
      mountpoint: String(row.mountpoint ?? ''),
      scope: String(row.scope ?? 'local'),
      createdAt: String(row.createdAt ?? ''),
      labels,
      containers,
      inUse: Boolean(row.inUse) || containers.length > 0,
      protected: Boolean(row.protected),
      protectedReason: String(row.protectedReason ?? ''),
    });
  }
  return out;
}

export function normalizeDockerNetworksPayload(raw: unknown): DockerNetworkItem[] {
  if (!Array.isArray(raw)) {
    return [];
  }
  const out: DockerNetworkItem[] = [];
  for (const item of raw) {
    if (!item || typeof item !== 'object') {
      continue;
    }
    const row = item as Record<string, unknown>;
    const id = String(row.id ?? '').trim();
    const name = String(row.name ?? '').trim();
    if (!id && !name) {
      continue;
    }
    const containers = Array.isArray(row.containers)
      ? row.containers.map((c) => String(c ?? '').trim()).filter(Boolean)
      : [];
    out.push({
      id,
      name: name || id.slice(0, 12),
      driver: String(row.driver ?? 'bridge') || 'bridge',
      scope: String(row.scope ?? 'local'),
      subnet: String(row.subnet ?? ''),
      gateway: String(row.gateway ?? ''),
      internal: Boolean(row.internal),
      containers,
      inUse: Boolean(row.inUse) || containers.length > 0,
      protected: Boolean(row.protected),
      protectedReason: String(row.protectedReason ?? ''),
    });
  }
  return out;
}

export function buildDockerNetworkRemovePayload(
  network: Pick<DockerNetworkItem, 'id' | 'name'>,
): { id: string } | { name: string } {
  const trimmedId = (network.id ?? '').trim().toLowerCase();
  if (DOCKER_NETWORK_ID_RE.test(trimmedId)) {
    return { id: trimmedId };
  }
  return { name: (network.name ?? '').trim() };
}

export function validateDockerVolumeCreateName(rawName: string): string | null {
  const trimmed = (rawName ?? '').trim();
  if (!trimmed) {
    return '请输入存储卷名称';
  }
  if (!DOCKER_RESOURCE_NAME_RE.test(trimmed)) {
    return '存储卷名称须以字母或数字开头，仅支持字母、数字、下划线、点或短横线（最长 128 位）';
  }
  return null;
}

function parseStrictIpv4ToInt(rawIp: string): number | null {
  const m = rawIp.match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/);
  if (!m) {
    return null;
  }
  const parts = [m[1], m[2], m[3], m[4]];
  let out = 0;
  for (const part of parts) {
    if (part.length > 1 && part.startsWith('0')) {
      return null;
    }
    const n = Number(part);
    if (!Number.isInteger(n) || n < 0 || n > 255) {
      return null;
    }
    out = ((out << 8) | n) >>> 0;
  }
  return out;
}

export function validateDockerNetworkCreateInput(input: {
  name: string;
  subnet: string;
  gateway: string;
}): string | null {
  const trimmedName = (input.name ?? '').trim();
  if (!trimmedName) {
    return '请输入网络名称';
  }
  if (!DOCKER_RESOURCE_NAME_RE.test(trimmedName)) {
    return '网络名称须以字母或数字开头，仅支持字母、数字、下划线、点或短横线（最长 128 位）';
  }
  if (DOCKER_SYSTEM_NETWORK_NAMES.has(trimmedName)) {
    return '该名称为 Docker / NAS 系统保留网络名，请更换其他名称';
  }

  const trimmedSubnet = (input.subnet ?? '').trim();
  const trimmedGateway = (input.gateway ?? '').trim();
  let subnetIpInt: number | null = null;
  let subnetMask: number | null = null;

  if (trimmedSubnet) {
    const cidrMatch = trimmedSubnet.match(/^([^/]+)\/(\d{1,2})$/);
    if (!cidrMatch || (cidrMatch[2].length > 1 && cidrMatch[2].startsWith('0'))) {
      return '子网必须为有效的 IPv4 CIDR 网段（如 172.28.0.0/16）';
    }
    const parsedIp = parseStrictIpv4ToInt(cidrMatch[1]);
    const prefix = Number(cidrMatch[2]);
    if (parsedIp === null || !Number.isInteger(prefix) || prefix < 0 || prefix > 32) {
      return '子网必须为有效的 IPv4 CIDR 网段（如 172.28.0.0/16）';
    }
    const mask = prefix === 0 ? 0 : (0xffffffff << (32 - prefix)) >>> 0;
    if ((parsedIp & (~mask >>> 0)) !== 0) {
      return '子网必须为有效的 IPv4 CIDR 网络地址（主机位须为 0，如 172.28.0.0/16）';
    }
    subnetIpInt = parsedIp;
    subnetMask = mask;
  }

  if (trimmedGateway) {
    if (!trimmedSubnet || subnetIpInt === null || subnetMask === null) {
      return '填写网关地址时必须同时填写包含它的 IPv4 CIDR 子网（如 172.28.0.0/16）';
    }
    const gwInt = parseStrictIpv4ToInt(trimmedGateway);
    if (gwInt === null) {
      return '网关必须为有效的 IPv4 地址（如 172.28.0.1）';
    }
    if ((gwInt & subnetMask) >>> 0 !== (subnetIpInt & subnetMask) >>> 0) {
      return '网关必须为指定 IPv4 子网内的地址';
    }
  }

  return null;
}
