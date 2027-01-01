import type {
  DockerComposeEngineStatus,
  DockerContainerItem,
  DockerUnconfirmedComposeDeploymentItem,
} from './model';

export type DockerComposeStackStatus = 'running' | 'partial' | 'stopped' | 'empty';

export interface DockerComposeStackContainerSummary {
  id: string;
  name: string;
  image: string;
  state: string;
  statusText: string;
  ports: string;
}

export interface DockerComposeEnvEntry {
  key: string;
  value: string;
  secret: boolean;
  masked: boolean;
}

export interface DockerComposeStackItem {
  name: string;
  updatedAt: number;
  pendingUpdate?: boolean;
  status?: DockerComposeStackStatus;
  serviceCount?: number;
  runningCount?: number;
  totalCount?: number;
  hasEnv?: boolean;
  envCount?: number;
  containers?: DockerComposeStackContainerSummary[];
}

export interface DockerComposeStackDetail {
  stack: DockerComposeStackItem;
  yaml: string;
  hasSourceYaml: boolean;
  pendingUpdate: boolean;
  candidateYaml?: string;
  env: DockerComposeEnvEntry[];
}

export function normalizeDockerComposeStackItem(raw: Record<string, unknown>): DockerComposeStackItem {
  const updatedAt = Number(raw.updatedAt ?? 0);
  const rawStatus = String(raw.status ?? '').trim().toLowerCase();
  const status: DockerComposeStackStatus =
    rawStatus === 'running' || rawStatus === 'partial' || rawStatus === 'stopped' || rawStatus === 'empty'
      ? rawStatus
      : 'empty';
  const serviceCount = Number(raw.serviceCount ?? 0);
  const runningCount = Number(raw.runningCount ?? 0);
  const totalCount = Number(raw.totalCount ?? 0);
  const envCount = Number(raw.envCount ?? 0);
  const containers: DockerComposeStackContainerSummary[] = Array.isArray(raw.containers)
    ? raw.containers
        .filter((c): c is Record<string, unknown> => Boolean(c && typeof c === 'object'))
        .map((c) => ({
          id: String(c.id ?? ''),
          name: String(c.name ?? ''),
          image: String(c.image ?? ''),
          state: String(c.state ?? 'exited'),
          statusText: String(c.statusText ?? ''),
          ports: String(c.ports ?? '-'),
        }))
        .filter((c) => Boolean(c.name || c.id))
    : [];
  const entry: DockerComposeStackItem = {
    name: String(raw.name ?? ''),
    updatedAt: Number.isFinite(updatedAt) ? updatedAt : 0,
    status,
    serviceCount: Number.isFinite(serviceCount) && serviceCount >= 0 ? serviceCount : 0,
    runningCount: Number.isFinite(runningCount) && runningCount >= 0 ? runningCount : 0,
    totalCount: Number.isFinite(totalCount) && totalCount >= 0 ? totalCount : containers.length,
    hasEnv: Boolean(raw.hasEnv || envCount > 0),
    envCount: Number.isFinite(envCount) && envCount >= 0 ? envCount : 0,
    containers,
  };
  if (raw.pendingUpdate === true) {
    entry.pendingUpdate = true;
  }
  return entry;
}

export function normalizeDockerComposeStackDetail(raw: unknown): DockerComposeStackDetail | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  const stackObj = obj.stack && typeof obj.stack === 'object' ? (obj.stack as Record<string, unknown>) : null;
  if (!stackObj) {
    return null;
  }
  const stack = normalizeDockerComposeStackItem(stackObj);
  if (!stack.name) {
    return null;
  }
  const env: DockerComposeEnvEntry[] = Array.isArray(obj.env)
    ? obj.env
        .filter((item): item is Record<string, unknown> => Boolean(item && typeof item === 'object'))
        .map((item) => ({
          key: String(item.key ?? ''),
          value: String(item.value ?? ''),
          secret: Boolean(item.secret),
          masked: Boolean(item.masked),
        }))
        .filter((item) => Boolean(item.key))
    : [];
  return {
    stack,
    yaml: typeof obj.yaml === 'string' ? obj.yaml : '',
    hasSourceYaml: Boolean(obj.hasSourceYaml),
    pendingUpdate: Boolean(obj.pendingUpdate),
    candidateYaml: typeof obj.candidateYaml === 'string' ? obj.candidateYaml : undefined,
    env,
  };
}

export function isDockerComposeEngineHealthy(
  composeEngine: DockerComposeEngineStatus | null,
  hasActiveOp: boolean = false,
): boolean {
  if (!composeEngine || hasActiveOp) {
    return false;
  }
  if (!composeEngine.available) {
    return false;
  }
  if (composeEngine.source === 'managed_binary' && composeEngine.managedTrusted === false) {
    return false;
  }
  return true;
}

export interface DockerComposeEnginePresentation {
  activeAvailable: boolean;
  statusBadge: {
    label: string;
    tone: 'hg-pill-neutral' | 'hg-pill-ok' | 'hg-pill-danger' | 'hg-pill-warn';
  };
  activeEngineLabel: string;
  managedCopyLabel: string;
  managedCopyUntrusted: boolean;
}

export function resolveDockerComposeEnginePresentation(
  composeEngine: DockerComposeEngineStatus | null,
  liveSnapshotLoaded: boolean,
): DockerComposeEnginePresentation {
  if (!liveSnapshotLoaded || !composeEngine) {
    return {
      activeAvailable: false,
      statusBadge: { label: '探测中', tone: 'hg-pill-neutral' },
      activeEngineLabel: '正在探测本地运行环境',
      managedCopyLabel: '受管副本：探测中',
      managedCopyUntrusted: false,
    };
  }
  const activeAvailable =
    composeEngine.available &&
    !(composeEngine.source === 'managed_binary' && composeEngine.managedTrusted === false);
  const managedCopyUntrusted =
    composeEngine.managedInstalled && composeEngine.managedTrusted === false;

  const statusBadge: DockerComposeEnginePresentation['statusBadge'] = activeAvailable
    ? { label: '● 已就绪', tone: 'hg-pill-ok' }
    : managedCopyUntrusted
      ? { label: '受管副本校验未通过', tone: 'hg-pill-danger' }
      : { label: '未安装', tone: 'hg-pill-warn' };

  const activeEngineLabel = activeAvailable
    ? composeEngine.source === 'native_plugin'
      ? `原生插件${composeEngine.version ? ` · ${composeEngine.version}` : ''}`
      : composeEngine.source === 'managed_binary'
        ? `受管引擎${composeEngine.version ? ` · ${composeEngine.version}` : ''}`
        : composeEngine.source === 'external_binary'
          ? `外部二进制${composeEngine.version ? ` · ${composeEngine.version}` : ''}`
          : `可用引擎${composeEngine.version ? ` · ${composeEngine.version}` : ''}`
    : managedCopyUntrusted
      ? '无可用引擎（受管副本未通过可信摘要校验）'
      : `目标版本 ${composeEngine.defaultRelease.version}（ARM64）`;

  const managedCopyLabel = !composeEngine.managedInstalled
    ? '受管副本：未安装'
    : managedCopyUntrusted
      ? '受管副本：校验未通过（已禁止执行）'
      : composeEngine.source === 'managed_binary'
        ? '受管副本：已安装（当前使用）'
        : '受管副本：已安装';

  return {
    activeAvailable,
    statusBadge,
    activeEngineLabel,
    managedCopyLabel,
    managedCopyUntrusted,
  };
}

export function filterSelectedContainerIds(
  selectedIds: readonly string[],
  containers: readonly DockerContainerItem[],
  stackFilter: string | null,
): string[] {
  if (selectedIds.length === 0) {
    return [];
  }
  const visibleIds = new Set(
    (stackFilter
      ? containers.filter((c) => c.composeProject === stackFilter)
      : containers
    ).map((c) => c.id),
  );
  return selectedIds.filter((id) => visibleIds.has(id));
}

export function shouldConfirmComposeStackNameSwitch(
  currentStackName: string,
  targetStackName: string,
  composeYaml: string,
): boolean {
  const target = targetStackName.trim();
  if (!target) {
    return false;
  }
  if (!composeYaml.trim()) {
    return false;
  }
  return currentStackName.trim() !== target;
}

export interface DockerComposeStackRow {
  name: string;
  updatedAt: number;
  pendingBadge: '更新待确认' | '新建待确认' | null;
  containerCount: number;
  runningContainerCount: number;
}

export function buildDockerComposeStackRows(
  composeStacks: readonly DockerComposeStackItem[],
  unconfirmedComposeDeployments: readonly DockerUnconfirmedComposeDeploymentItem[],
  containers: readonly DockerContainerItem[],
): DockerComposeStackRow[] {
  const containerStats = new Map<string, { total: number; running: number }>();
  for (const container of containers) {
    const project = container.composeProject?.trim();
    if (!project) {
      continue;
    }
    const prev = containerStats.get(project) ?? { total: 0, running: 0 };
    prev.total += 1;
    if (container.state === 'running') {
      prev.running += 1;
    }
    containerStats.set(project, prev);
  }

  const unconfirmedByName = new Map<string, DockerUnconfirmedComposeDeploymentItem>();
  for (const item of unconfirmedComposeDeployments) {
    const name = item.name.trim();
    if (!name) {
      continue;
    }
    unconfirmedByName.set(name, item);
  }

  const rows: DockerComposeStackRow[] = [];
  const seen = new Set<string>();

  for (const stack of composeStacks) {
    const name = stack.name.trim();
    if (!name || seen.has(name)) {
      continue;
    }
    seen.add(name);
    const unconfirmed = unconfirmedByName.get(name);
    const pendingBadge: DockerComposeStackRow['pendingBadge'] = unconfirmed
      ? unconfirmed.kind === 'update'
        ? '更新待确认'
        : '新建待确认'
      : stack.pendingUpdate
        ? '更新待确认'
        : null;
    const stats = containerStats.get(name) ?? { total: 0, running: 0 };
    rows.push({
      name,
      updatedAt: stack.updatedAt > 0 ? stack.updatedAt : (unconfirmed?.updatedAt ?? 0),
      pendingBadge,
      containerCount: stats.total,
      runningContainerCount: stats.running,
    });
  }

  for (const item of unconfirmedComposeDeployments) {
    const name = item.name.trim();
    if (!name || seen.has(name)) {
      continue;
    }
    seen.add(name);
    const stats = containerStats.get(name) ?? { total: 0, running: 0 };
    rows.push({
      name,
      updatedAt: item.updatedAt,
      pendingBadge: item.kind === 'update' ? '更新待确认' : '新建待确认',
      containerCount: stats.total,
      runningContainerCount: stats.running,
    });
  }

  return rows;
}

export function formatComposeStackUpdatedAt(updatedAt: number): string {
  if (!Number.isFinite(updatedAt) || updatedAt <= 0) {
    return '--';
  }
  const ms = updatedAt < 1e12 ? updatedAt * 1000 : updatedAt;
  const date = new Date(ms);
  if (Number.isNaN(date.getTime())) {
    return '--';
  }
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}
