export type ManagedM5cPluginId =
  | 'dockerctl'
  | 'pcbackup'
  | 'webdav'
  | 'qbittorrent'
  | 'motrix'
  | '115sync'
  | 'aliyundrivesync';

export const M5C_PLUGIN_IDS: readonly ManagedM5cPluginId[] = [
  'dockerctl',
  'pcbackup',
  'webdav',
  'qbittorrent',
  'motrix',
  '115sync',
  'aliyundrivesync',
] as const;

export function isM5cPluginId(id: string | null | undefined): id is ManagedM5cPluginId {
  return Boolean(id && (M5C_PLUGIN_IDS as readonly string[]).includes(id));
}

export type WorkbenchExecutionMode = 'live' | 'demo';

export function isExplicitDemoSearch(search?: string): boolean {
  const rawSearch = (search ?? '').trim();
  if (!rawSearch) {
    return false;
  }
  const params = new URLSearchParams(rawSearch.startsWith('?') ? rawSearch : `?${rawSearch}`);
  const demoFlag = params.get('demo')?.trim().toLowerCase();
  const modeFlag = (params.get('mode') ?? params.get('workbench_mode') ?? '').trim().toLowerCase();
  return demoFlag === '1' || demoFlag === 'true' || modeFlag === 'demo';
}

export function resolveInitialWorkbenchExecutionMode(options: {
  isHubPreview?: boolean;
  search?: string;
}): WorkbenchExecutionMode {
  if (options.isHubPreview || isExplicitDemoSearch(options.search)) {
    return 'demo';
  }
  return 'live';
}

export type PluginOpenRouteDecision =
  | { target: 'm5c_workbench'; pluginId: ManagedM5cPluginId; executionMode: WorkbenchExecutionMode }
  | { target: 'host_bridge' }
  | { target: 'toast_fallback' }
  | { target: 'noop' };

export function resolvePluginOpenRoute(options: {
  pluginId: string;
  entryUrl?: string | null;
  isPreview: boolean;
  hasHostBridge: boolean;
  search?: string;
}): PluginOpenRouteDecision {
  const explicitDemo = isExplicitDemoSearch(options.search);
  const hasEntryUrl = Boolean(options.entryUrl && options.entryUrl.trim());

  if (isM5cPluginId(options.pluginId)) {
    if (!options.isPreview && !explicitDemo && options.hasHostBridge && hasEntryUrl) {
      return { target: 'host_bridge' };
    }
    return {
      target: 'm5c_workbench',
      pluginId: options.pluginId,
      executionMode: options.isPreview || explicitDemo ? 'demo' : 'live',
    };
  }

  if (!hasEntryUrl) {
    return { target: 'noop' };
  }
  if (options.hasHostBridge) {
    return { target: 'host_bridge' };
  }
  return { target: 'toast_fallback' };
}

export function formatWorkbenchMutationFeedback(
  mode: WorkbenchExecutionMode,
  actionLabel: string,
  demoSuccessDetail: string,
): { allowedInFrontend: boolean; message: string } {
  if (mode === 'live') {
    return {
      allowedInFrontend: false,
      message: `当前处于真实设备模式，「${actionLabel}」需由 NAS 后端服务确认执行；当前后端接口不可达或尚未就绪，已拒绝在前端伪造成功状态。`,
    };
  }
  return {
    allowedInFrontend: true,
    message: `[演示模拟] ${demoSuccessDetail}（仅前端交互沙箱演示，未修改真实 NAS 或云端数据）`,
  };
}

// ============================================================================
// 1. AdaptivePicker Pure Logic (Category II Wheel & Category III Dual-Line)
// ============================================================================

export interface AdaptivePickerOption<T extends string = string> {
  value: T;
  label: string;
  description?: string;
  badge?: string;
}

export interface WheelViewportSlot<T extends string = string> {
  offset: -2 | -1 | 0 | 1 | 2;
  index: number | null;
  option: AdaptivePickerOption<T> | null;
  distance: 0 | 1 | 2;
}

export function computeWheelViewport<T extends string>(
  options: readonly AdaptivePickerOption<T>[],
  selectedIndex: number,
): WheelViewportSlot<T>[] {
  const count = options.length;
  const clampedSelected = count > 0 ? Math.max(0, Math.min(count - 1, selectedIndex)) : 0;
  const offsets: readonly (-2 | -1 | 0 | 1 | 2)[] = [-2, -1, 0, 1, 2];

  return offsets.map((offset) => {
    const targetIndex = clampedSelected + offset;
    const distance = Math.abs(offset) as 0 | 1 | 2;
    if (targetIndex < 0 || targetIndex >= count) {
      return {
        offset,
        index: null,
        option: null,
        distance,
      };
    }
    return {
      offset,
      index: targetIndex,
      option: options[targetIndex],
      distance,
    };
  });
}

export function stepWheelIndex(optionsCount: number, currentIndex: number, delta: number): number {
  if (optionsCount <= 0) {
    return 0;
  }
  return Math.max(0, Math.min(optionsCount - 1, currentIndex + delta));
}

export interface MobilePickerDraftState<T extends string = string> {
  isOpen: boolean;
  committedValue: T;
  draftValue: T;
}

export function openMobilePickerDraft<T extends string>(committedValue: T): MobilePickerDraftState<T> {
  return {
    isOpen: true,
    committedValue,
    draftValue: committedValue,
  };
}

export function updateMobilePickerDraft<T extends string>(
  state: MobilePickerDraftState<T>,
  nextDraftValue: T,
): MobilePickerDraftState<T> {
  return {
    ...state,
    draftValue: nextDraftValue,
  };
}

export function cancelMobilePickerDraft<T extends string>(
  state: MobilePickerDraftState<T>,
): MobilePickerDraftState<T> {
  return {
    isOpen: false,
    committedValue: state.committedValue,
    draftValue: state.committedValue,
  };
}

export function confirmMobilePickerDraft<T extends string>(
  state: MobilePickerDraftState<T>,
): MobilePickerDraftState<T> {
  return {
    isOpen: false,
    committedValue: state.draftValue,
    draftValue: state.draftValue,
  };
}

// ============================================================================
// 2. Type B Task Completion ProgressBar Pure Logic (UI_UX_DESIGN.md §4.4)
// ============================================================================

export type TaskProgressStatus = 'transferring' | 'confirming' | 'completed' | 'paused' | 'error';

export interface TaskProgressPresentation {
  percent: number;
  widthPercent: number;
  tone: 'primary' | 'success' | 'warning' | 'danger';
  statusText: string;
  isIndeterminateConfirm: boolean;
}

export function resolveTaskProgressPresentation(
  rawPercent: number,
  serverConfirmedCompleted: boolean,
  status: TaskProgressStatus = 'transferring',
): TaskProgressPresentation {
  const clamped = Math.max(
    0,
    Math.min(100, Math.round(Number.isFinite(rawPercent) ? rawPercent : 0)),
  );

  if (status === 'error') {
    return {
      percent: clamped,
      widthPercent: clamped,
      tone: 'danger',
      statusText: `传输异常 · ${clamped}%`,
      isIndeterminateConfirm: false,
    };
  }

  if (status === 'paused') {
    return {
      percent: clamped,
      widthPercent: clamped,
      tone: 'warning',
      statusText: `已暂停 · ${clamped}%`,
      isIndeterminateConfirm: false,
    };
  }

  // Single source of truth: ONLY turn emerald green when serverConfirmedCompleted === true.
  // Even if status === 'completed', if serverConfirmedCompleted is false, stay in blue confirming state.
  if (serverConfirmedCompleted === true) {
    return {
      percent: 100,
      widthPercent: 100,
      tone: 'success',
      statusText: '已完成',
      isIndeterminateConfirm: false,
    };
  }

  if (clamped >= 100 || status === 'confirming' || status === 'completed') {
    return {
      percent: 100,
      widthPercent: 100,
      tone: 'primary',
      statusText: '已传输 100% · 正在确认',
      isIndeterminateConfirm: true,
    };
  }

  return {
    percent: clamped,
    widthPercent: clamped,
    tone: 'primary',
    statusText: `${clamped}%`,
    isIndeterminateConfirm: false,
  };
}

// ============================================================================
// 3. WebDAV Task Form & Nested Folder Browser State (UI_UX_DESIGN.md §3.3)
// ============================================================================

export type WebdavDirection = 'upload' | 'download';
export type WebdavSchedule = 'manual' | '15m' | '1h' | '6h' | '24h';

export interface WebdavConnection {
  id: string;
  name: string;
  url: string;
  username: string;
  directories: string[];
}

export const WEBDAV_SCHEDULE_OPTIONS: readonly AdaptivePickerOption<WebdavSchedule>[] = [
  { value: 'manual', label: '仅手动' },
  { value: '15m', label: '每 15 分钟' },
  { value: '1h', label: '每 1 小时' },
  { value: '6h', label: '每 6 小时' },
  { value: '24h', label: '每 24 小时' },
] as const;

export const EMPTY_NAS_DIRECTORIES: readonly string[] = [] as const;

export const DEFAULT_NAS_DIRECTORIES: readonly string[] = [
  '/nas/pool0/u10001/data',
  '/nas/pool0/u10001/data/Photos',
  '/nas/pool0/u10001/data/Photos/2026',
  '/nas/pool0/u10001/data/FamilyVideo',
  '/nas/pool0/u10001/data/Documents',
  '/nas/pool0/u10001/data/WorkArchive',
  '/nas/pool0/u10001/data/MediaLibrary',
] as const;

export const SEED_WEBDAV_CONNECTIONS: readonly WebdavConnection[] = [
  {
    id: 'conn-home',
    name: '家庭备份盘',
    url: 'https://dav.home.example.com/dav',
    username: 'xiaomi-family',
    directories: ['/Backup/Photos', '/Backup/FamilyVideo', '/Backup/SystemSnapshots'],
  },
  {
    id: 'conn-work',
    name: '工作盘',
    url: 'https://dav.work.example.com/dav',
    username: 'studio-archive',
    directories: ['/Projects/2026', '/Projects/DesignAssets', '/Archive/Releases'],
  },
  {
    id: 'conn-offsite',
    name: '异地灾备节点',
    url: 'https://vault.offsite.example.net/webdav',
    username: 'nas-replicator',
    directories: ['/ColdVault/Daily', '/ColdVault/Monthly'],
  },
] as const;

export interface WebdavTaskFormState {
  name: string;
  direction: WebdavDirection;
  connectionId: string;
  nasPath: string;
  remotePath: string;
  remotePlaceholder: string;
  schedule: WebdavSchedule;
}

export interface WebdavRouteSummary {
  directionLabel: string;
  source: string;
  destination: string;
  isComplete: boolean;
}

export function createInitialWebdavTaskForm(
  connections: readonly WebdavConnection[] = SEED_WEBDAV_CONNECTIONS,
): WebdavTaskFormState {
  const firstConn = connections[0];
  return {
    name: '家庭相册夜间同步',
    direction: 'upload',
    connectionId: firstConn ? firstConn.id : '',
    nasPath: firstConn ? '/nas/pool0/u10001/data/Photos' : '',
    remotePath: firstConn?.directories[0] ?? '',
    remotePlaceholder: firstConn ? `请选择${firstConn.name}中的目录` : '请选择远程目录',
    schedule: '6h',
  };
}

export function setWebdavDirection(
  state: WebdavTaskFormState,
  direction: WebdavDirection,
): WebdavTaskFormState {
  if (state.direction === direction) {
    return state;
  }
  return {
    ...state,
    direction,
  };
}

export function setWebdavConnection(
  state: WebdavTaskFormState,
  connectionId: string,
  connections: readonly WebdavConnection[],
): WebdavTaskFormState {
  if (state.connectionId === connectionId) {
    return state;
  }
  const targetConn = connections.find((item) => item.id === connectionId);
  const connName = targetConn ? targetConn.name : '远程连接';
  return {
    ...state,
    connectionId,
    remotePath: '',
    remotePlaceholder: `请选择${connName}中的目录`,
  };
}

export function setWebdavDirectoryPath(
  state: WebdavTaskFormState,
  target: 'nas' | 'remote',
  selectedPath: string,
): WebdavTaskFormState {
  if (!selectedPath.trim()) {
    return state;
  }
  if (target === 'nas') {
    return {
      ...state,
      nasPath: selectedPath,
    };
  }
  return {
    ...state,
    remotePath: selectedPath,
  };
}

export function computeWebdavRouteSummary(
  state: WebdavTaskFormState,
  connections: readonly WebdavConnection[],
): WebdavRouteSummary {
  const conn = connections.find((item) => item.id === state.connectionId);
  const nasEndpoint = state.nasPath.trim() ? `NAS (${state.nasPath})` : '待选择';
  const remoteEndpoint =
    state.remotePath.trim() && conn ? `${conn.name} (${state.remotePath})` : '待选择';

  if (state.direction === 'upload') {
    return {
      directionLabel: 'NAS → 远程 · 上传',
      source: nasEndpoint,
      destination: remoteEndpoint,
      isComplete: nasEndpoint !== '待选择' && remoteEndpoint !== '待选择',
    };
  }

  return {
    directionLabel: '远程 → NAS · 下载',
    source: remoteEndpoint,
    destination: nasEndpoint,
    isComplete: nasEndpoint !== '待选择' && remoteEndpoint !== '待选择',
  };
}

export function canSaveWebdavTask(state: WebdavTaskFormState): boolean {
  return Boolean(
    state.name.trim() &&
      state.connectionId.trim() &&
      state.nasPath.trim() &&
      state.remotePath.trim(),
  );
}

// ============================================================================
// 4. Docker Workbench Pure Logic (dockerctl, UI_UX_DESIGN.md §3.2 & §7.3)
// ============================================================================

export type DockerImageSortOrder = 'pulled_desc' | 'pulled_asc' | 'created_desc';
export type DockerRestartPolicy = 'no' | 'always' | 'unless-stopped' | 'on-failure';

export const DOCKER_IMAGE_SORT_OPTIONS: readonly AdaptivePickerOption<DockerImageSortOrder>[] = [
  { value: 'pulled_desc', label: '最近拉取' },
  { value: 'pulled_asc', label: '最早拉取' },
  { value: 'created_desc', label: '创建时间' },
] as const;

export const DOCKER_RESTART_POLICY_OPTIONS: readonly AdaptivePickerOption<DockerRestartPolicy>[] = [
  {
    value: 'no',
    label: 'no · 不自动重启',
    description: '容器退出后保持停止，仅在手动触发时启动',
  },
  {
    value: 'always',
    label: 'always · 始终自动重启',
    description: '无论退出状态码为何均自动拉起，适合常驻核心服务',
  },
  {
    value: 'unless-stopped',
    label: 'unless-stopped · 除非手动停止',
    description: '异常退出或守护进程重启时自动恢复，手动停止后不自动拉起',
  },
  {
    value: 'on-failure',
    label: 'on-failure · 仅异常退出时重启',
    description: '仅当容器以非 0 状态码退出时自动重启，正常完成不重启',
  },
] as const;

export interface DockerContainerItem {
  id: string;
  name: string;
  image: string;
  state: 'running' | 'exited' | 'restarting';
  statusText: string;
  ports: string;
  cpuPercent: number;
  memoryText: string;
  restartPolicy: DockerRestartPolicy;
  protectedSystem?: boolean;
}

export interface DockerImageItem {
  id: string;
  repository: string;
  tag: string;
  sizeText: string;
  pulledAtMs: number;
  createdAtMs: number;
  pulledAtLabel: string;
  createdAtLabel: string;
  inUse: boolean;
}

export interface DockerComposeStackItem {
  name: string;
  updatedAt: number;
  pendingUpdate?: boolean;
}

export interface DockerUnconfirmedComposeDeploymentItem {
  name: string;
  kind: 'create' | 'update';
  updatedAt: number;
}

export type DockerComposeEngineSource =
  | 'native_plugin'
  | 'managed_binary'
  | 'external_binary'
  | 'missing';

export type DockerHostPrivilegeState = 'DISABLED' | 'PENDING' | 'ENABLED';

export type DockerComposeDigestTrustSource =
  | 'official_trusted'
  | 'host_privileged_user_sha256'
  | 'host_privileged_recorded_sha256'
  | 'untrusted';

export interface DockerHostPrivilegeStatus {
  state: DockerHostPrivilegeState;
  enabled: boolean;
  pendingCode: string;
  pendingExpiresAtMs: number | null;
  pendingRemainingSec: number;
  enabledAtMs: number | null;
  expiresAtMs: number | null;
  enabledVia: 'ssh_approve' | 'ssh_enable' | null;
  updatedAtMs: number;
  sshApproveCommand: string;
  sshEnableCommand: string;
  sshRevokeCommand: string;
}

export interface DockerHostPrivilegeFinding {
  category: string;
  title: string;
  summary: string;
  items: string[];
  highRisk: boolean;
}

export interface DockerHostPrivilegeConfirmPayload {
  actionKind: 'compose_up' | 'compose_engine_install';
  message: string;
  warning: string;
  findings: DockerHostPrivilegeFinding[];
  stackName?: string;
  sourceMode?: 'official' | 'custom';
  url?: string;
  requestedSha256?: string;
  actualSha256?: string;
  digestTrustSource?: DockerComposeDigestTrustSource;
}

export interface DockerComposeEngineStatus {
  available: boolean;
  source: DockerComposeEngineSource;
  version: string;
  managedInstalled: boolean;
  managedTrusted?: boolean;
  managedUntrustedReason?: string;
  managedDigestTrustSource?: DockerComposeDigestTrustSource | null;
  managedRequiresHostPrivilege?: boolean;
  managedSha256?: string;
  canUninstallManaged: boolean;
  binaryPath: string;
  managedBinaryPath: string;
  defaultRelease: {
    version: string;
    url: string;
    sha256: string;
  };
}

export interface DockerOverviewSnapshot {
  containers: DockerContainerItem[];
  images: DockerImageItem[];
  composeStacks: DockerComposeStackItem[];
  unconfirmedComposeDeployments: DockerUnconfirmedComposeDeploymentItem[];
  composeEngine: DockerComposeEngineStatus | null;
  hostPrivilege: DockerHostPrivilegeStatus | null;
}

function normalizeOptionalFiniteNumber(raw: unknown): number | null {
  if (raw === null || raw === undefined) {
    return null;
  }
  const num = Number(raw);
  return Number.isFinite(num) ? num : null;
}

function normalizeDigestTrustSource(raw: unknown): DockerComposeDigestTrustSource | null {
  const val = typeof raw === 'string' ? raw.trim() : '';
  if (
    val === 'official_trusted' ||
    val === 'host_privileged_user_sha256' ||
    val === 'host_privileged_recorded_sha256' ||
    val === 'untrusted'
  ) {
    return val;
  }
  return null;
}

export function normalizeDockerHostPrivilegePayload(
  raw: unknown,
): DockerHostPrivilegeStatus | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  const rawState = String(obj.state ?? 'DISABLED').trim().toUpperCase();
  const state: DockerHostPrivilegeState =
    rawState === 'ENABLED' ? 'ENABLED' : rawState === 'PENDING' ? 'PENDING' : 'DISABLED';
  const pendingRem = Number(obj.pendingRemainingSec ?? 0);
  const updatedAtMs = Number(obj.updatedAtMs ?? 0);
  const viaRaw = typeof obj.enabledVia === 'string' ? obj.enabledVia.trim() : '';
  return {
    state,
    enabled: state === 'ENABLED' && obj.enabled !== false,
    pendingCode: state === 'PENDING' && typeof obj.pendingCode === 'string' ? obj.pendingCode : '',
    pendingExpiresAtMs:
      state === 'PENDING' ? normalizeOptionalFiniteNumber(obj.pendingExpiresAtMs) : null,
    pendingRemainingSec:
      state === 'PENDING' && Number.isFinite(pendingRem) && pendingRem > 0
        ? Math.floor(pendingRem)
        : 0,
    enabledAtMs: state === 'ENABLED' ? normalizeOptionalFiniteNumber(obj.enabledAtMs) : null,
    expiresAtMs: state === 'ENABLED' ? normalizeOptionalFiniteNumber(obj.expiresAtMs) : null,
    enabledVia:
      state === 'ENABLED' && (viaRaw === 'ssh_approve' || viaRaw === 'ssh_enable')
        ? viaRaw
        : null,
    updatedAtMs: Number.isFinite(updatedAtMs) ? updatedAtMs : 0,
    sshApproveCommand:
      typeof obj.sshApproveCommand === 'string' && obj.sshApproveCommand.trim()
        ? obj.sshApproveCommand
        : 'python3 /data/plugin/dockerctl/current/server.py host-privilege approve --code <CODE>',
    sshEnableCommand:
      typeof obj.sshEnableCommand === 'string' && obj.sshEnableCommand.trim()
        ? obj.sshEnableCommand
        : 'python3 /data/plugin/dockerctl/current/server.py host-privilege enable',
    sshRevokeCommand:
      typeof obj.sshRevokeCommand === 'string' && obj.sshRevokeCommand.trim()
        ? obj.sshRevokeCommand
        : 'python3 /data/plugin/dockerctl/current/server.py host-privilege revoke',
  };
}

export function parseHostPrivilegeConfirmPayload(
  raw: unknown,
  fallbackActionKind: 'compose_up' | 'compose_engine_install',
): DockerHostPrivilegeConfirmPayload | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  if (obj.errorCode !== 'HOST_PRIVILEGE_CONFIRM_REQUIRED') {
    return null;
  }
  const actionKind =
    obj.actionKind === 'compose_engine_install' || obj.actionKind === 'compose_up'
      ? obj.actionKind
      : fallbackActionKind;
  const findings: DockerHostPrivilegeFinding[] = Array.isArray(obj.findings)
    ? obj.findings
        .filter((item): item is Record<string, unknown> => Boolean(item && typeof item === 'object'))
        .map((item) => ({
          category: String(item.category ?? 'host_privilege'),
          title: String(item.title ?? '宿主级高权限能力'),
          summary: String(item.summary ?? ''),
          items: Array.isArray(item.items) ? item.items.map((x) => String(x)) : [],
          highRisk: Boolean(item.highRisk),
        }))
    : [];
  const trustSource = normalizeDigestTrustSource(obj.digestTrustSource);
  return {
    actionKind,
    message:
      typeof obj.error === 'string' && obj.error.trim()
        ? obj.error
        : '该操作需要启用宿主级权限能力，请确认风险后继续。',
    warning:
      typeof obj.warning === 'string' && obj.warning.trim()
        ? obj.warning
        : '一旦授权宿主级能力（如特权容器、Docker Socket 或系统路径挂载），容器可能绕过管理边界并影响系统组件或数据目录。',
    findings,
    stackName: typeof obj.stackName === 'string' ? obj.stackName : undefined,
    sourceMode: obj.sourceMode === 'official' || obj.sourceMode === 'custom' ? obj.sourceMode : undefined,
    url: typeof obj.url === 'string' ? obj.url : undefined,
    requestedSha256: typeof obj.requestedSha256 === 'string' ? obj.requestedSha256 : undefined,
    actualSha256: typeof obj.actualSha256 === 'string' ? obj.actualSha256 : undefined,
    digestTrustSource: trustSource ?? undefined,
  };
}

export function normalizeDockerComposeEnginePayload(
  raw: unknown,
): DockerComposeEngineStatus | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  const rawSource = String(obj.source ?? 'missing');
  const source: DockerComposeEngineSource =
    rawSource === 'native_plugin' ||
    rawSource === 'managed_binary' ||
    rawSource === 'external_binary'
      ? rawSource
      : 'missing';
  const rawDefault =
    obj.defaultRelease && typeof obj.defaultRelease === 'object'
      ? (obj.defaultRelease as Record<string, unknown>)
      : {};
  return {
    available: Boolean(obj.available),
    source,
    version: String(obj.version ?? ''),
    managedInstalled: Boolean(obj.managedInstalled),
    managedTrusted:
      obj.managedTrusted !== undefined ? Boolean(obj.managedTrusted) : undefined,
    managedUntrustedReason:
      typeof obj.managedUntrustedReason === 'string'
        ? obj.managedUntrustedReason
        : '',
    managedDigestTrustSource: normalizeDigestTrustSource(obj.managedDigestTrustSource),
    managedRequiresHostPrivilege:
      obj.managedRequiresHostPrivilege !== undefined
        ? Boolean(obj.managedRequiresHostPrivilege)
        : undefined,
    managedSha256: typeof obj.managedSha256 === 'string' ? obj.managedSha256 : '',
    canUninstallManaged:
      obj.canUninstallManaged !== undefined
        ? Boolean(obj.canUninstallManaged)
        : Boolean(obj.managedInstalled),
    binaryPath: String(obj.binaryPath ?? ''),
    managedBinaryPath: String(obj.managedBinaryPath ?? '/data/plugin/dockerctl/bin/docker-compose'),
    defaultRelease: {
      version: String(rawDefault.version ?? 'v2.40.3'),
      url: String(
        rawDefault.url ??
          'https://github.com/docker/compose/releases/download/v2.40.3/docker-compose-linux-aarch64',
      ),
      sha256: String(
        rawDefault.sha256 ??
          'd26373b19e89160546d15407516cc59f453030d9bc5b43ba7faf16f7b4980137',
      ),
    },
  };
}

export function normalizeDockerOverviewPayload(data: unknown): DockerOverviewSnapshot | null {
  if (!data || typeof data !== 'object') {
    return null;
  }
  const obj = data as Record<string, unknown>;
  if (!Array.isArray(obj.containers)) {
    return null;
  }
  const containers: DockerContainerItem[] = obj.containers.map((rawItem, idx) => {
    const raw = (rawItem && typeof rawItem === 'object' ? rawItem : {}) as Record<string, unknown>;
    const name = String(raw.name ?? `container-${idx}`);
    const rawState = raw.state;
    const state: DockerContainerItem['state'] =
      rawState === 'running' ? 'running' : rawState === 'restarting' ? 'restarting' : 'exited';
    const rawPolicy = raw.restartPolicy;
    const restartPolicy: DockerRestartPolicy =
      rawPolicy === 'no' ||
      rawPolicy === 'always' ||
      rawPolicy === 'unless-stopped' ||
      rawPolicy === 'on-failure'
        ? rawPolicy
        : 'no';
    const rawCpu = Number(raw.cpuPercent ?? raw.cpu_percent ?? 0);
    return {
      id: String(raw.id ?? `c-${idx}`),
      name,
      image: String(raw.image ?? 'unknown:latest'),
      state,
      statusText: String(raw.statusText ?? raw.status ?? (state === 'running' ? '运行中' : '已停止')),
      ports: String(raw.ports ?? '-'),
      cpuPercent: Number.isFinite(rawCpu) ? rawCpu : 0,
      memoryText: String(raw.memoryText ?? raw.memory ?? '0 B'),
      restartPolicy,
      protectedSystem: Boolean(raw.protectedSystem) || isProtectedDockerContainer(name),
    };
  });
  const images: DockerImageItem[] = Array.isArray(obj.images)
    ? obj.images.map((rawItem, idx) => {
        const raw = (rawItem && typeof rawItem === 'object' ? rawItem : {}) as Record<string, unknown>;
        const pulledAtMs = Number(raw.pulledAtMs ?? 0);
        const createdAtMs = Number(raw.createdAtMs ?? 0);
        return {
          id: String(raw.id ?? `img-${idx}`),
          repository: String(raw.repository ?? '<none>'),
          tag: String(raw.tag ?? 'latest'),
          sizeText: String(raw.sizeText ?? '0 B'),
          pulledAtMs: Number.isFinite(pulledAtMs) ? pulledAtMs : 0,
          createdAtMs: Number.isFinite(createdAtMs) ? createdAtMs : 0,
          pulledAtLabel: String(raw.pulledAtLabel ?? '--'),
          createdAtLabel: String(raw.createdAtLabel ?? '--'),
          inUse: Boolean(raw.inUse),
        };
      })
    : [];
  const composeStacks: DockerComposeStackItem[] = Array.isArray(obj.composeStacks)
    ? obj.composeStacks
        .filter((item): item is Record<string, unknown> => Boolean(item && typeof item === 'object'))
        .map((raw) => {
          const updatedAt = Number(raw.updatedAt ?? 0);
          const entry: DockerComposeStackItem = {
            name: String(raw.name ?? ''),
            updatedAt: Number.isFinite(updatedAt) ? updatedAt : 0,
          };
          if (raw.pendingUpdate === true) {
            entry.pendingUpdate = true;
          }
          return entry;
        })
        .filter((s) => Boolean(s.name))
    : [];
  const unconfirmedComposeDeployments: DockerUnconfirmedComposeDeploymentItem[] = Array.isArray(
    obj.unconfirmedComposeDeployments,
  )
    ? obj.unconfirmedComposeDeployments
        .filter((item): item is Record<string, unknown> => Boolean(item && typeof item === 'object'))
        .map((raw) => {
          const updatedAt = Number(raw.updatedAt ?? 0);
          return {
            name: String(raw.name ?? ''),
            kind: raw.kind === 'update' ? ('update' as const) : ('create' as const),
            updatedAt: Number.isFinite(updatedAt) ? updatedAt : 0,
          };
        })
        .filter((u) => Boolean(u.name))
    : [];
  const composeEngine = normalizeDockerComposeEnginePayload(obj.composeEngine);
  const hostPrivilege = normalizeDockerHostPrivilegePayload(obj.hostPrivilege);
  return { containers, images, composeStacks, unconfirmedComposeDeployments, composeEngine, hostPrivilege };
}

export function isProtectedDockerContainer(containerName: string): boolean {
  return containerName
    .split(',')
    .some((part) => part.trim().replace(/^\/+/, '').toLowerCase() === 'miot_central');
}

export interface DockerContainersEmptyStatePresentation {
  state: 'unverified_snapshot' | 'verified_empty';
  testId: 'docker-live-empty-state' | 'docker-live-verified-empty-containers';
  message: string;
}

export function resolveDockerContainersEmptyState(
  executionMode: WorkbenchExecutionMode,
  liveSnapshotLoaded: boolean,
): DockerContainersEmptyStatePresentation {
  if (executionMode === 'demo' || liveSnapshotLoaded) {
    return {
      state: 'verified_empty',
      testId: 'docker-live-verified-empty-containers',
      message: '已连接 Docker 守护进程 · 当前暂无容器实例（0 个容器）。',
    };
  }
  return {
    state: 'unverified_snapshot',
    testId: 'docker-live-empty-state',
    message:
      '尚未获取到真实 Docker 守护进程容器快照（真实设备模式下不展示任何演示容器或伪运行状态）。',
  };
}

export function sortDockerImages(
  images: readonly DockerImageItem[],
  sortOrder: DockerImageSortOrder,
): DockerImageItem[] {
  const copy = [...images];
  copy.sort((a, b) => {
    if (sortOrder === 'pulled_desc') {
      return b.pulledAtMs - a.pulledAtMs;
    }
    if (sortOrder === 'pulled_asc') {
      return a.pulledAtMs - b.pulledAtMs;
    }
    return b.createdAtMs - a.createdAtMs;
  });
  return copy;
}

// ============================================================================
// 5. PC Backup Workbench Pure Logic (pcbackup, UI_UX_DESIGN.md §2.5 & §7.3)
// ============================================================================

export const PC_BACKUP_STEP_1_TITLE = '1 · 选择这台电脑上的源目录';
export const PC_BACKUP_MOBILE_GUIDANCE_TEXT =
  '移动端不支持访问 Windows 本机磁盘目录；请在 PC 端打开并启动本机伴侣服务后再执行跨端配置。';
export const PC_BACKUP_WIP_NOTICE =
  '功能开发中：当前 NAS 端备份接收存储接口已就绪，但完整的 Windows PC 端备份伴侣（本地文件扫描、增量分片上传与安装包分发）尚未发布；即使已完成目录选择或伴侣探测，也暂不可启动完整 PC 增量备份。';

export type PcBackupSourceStepMode = 'desktop_local_picker' | 'mobile_cross_device_notice';

export function resolvePcBackupSourceStepMode(isMobileOrTouchViewport: boolean): PcBackupSourceStepMode {
  return isMobileOrTouchViewport ? 'mobile_cross_device_notice' : 'desktop_local_picker';
}

export const PC_BACKUP_COMPANION_LOOPBACK_ORIGIN = 'http://127.0.0.1:19303';
export const PC_BACKUP_COMPANION_HEALTH_URL = `${PC_BACKUP_COMPANION_LOOPBACK_ORIGIN}/healthz`;
export const PC_BACKUP_COMPANION_SELECT_FOLDER_URL = `${PC_BACKUP_COMPANION_LOOPBACK_ORIGIN}/api/select-folder`;

export type PcBackupBridgeTarget = { mode: 'loopback_http'; endpointUrl: string };

/**
 * Resolves the local PC loopback companion endpoint (`http://127.0.0.1:19303/api/select-folder`),
 * never sending a local PC folder-selection request to the remote NAS origin.
 */
export function resolvePcBackupFolderBridgeTarget(options?: {
  customLoopbackOrigin?: string;
}): PcBackupBridgeTarget {
  const baseOrigin = (options?.customLoopbackOrigin ?? PC_BACKUP_COMPANION_LOOPBACK_ORIGIN)
    .trim()
    .replace(/\/+$/, '');
  return {
    mode: 'loopback_http',
    endpointUrl: `${baseOrigin}/api/select-folder`,
  };
}

export function resolvePcBackupCompanionHealthUrl(customLoopbackOrigin?: string): string {
  const baseOrigin = (customLoopbackOrigin ?? PC_BACKUP_COMPANION_LOOPBACK_ORIGIN)
    .trim()
    .replace(/\/+$/, '');
  return `${baseOrigin}/healthz`;
}

export interface PcBackupCompanionHealthOutcome {
  ok: boolean;
  message: string;
}

export function resolvePcBackupCompanionHealthOutcome(response: {
  ok: boolean;
  status?: number | null;
  deviceScope?: string | null;
  service?: string | null;
}): PcBackupCompanionHealthOutcome {
  if (response.ok && response.deviceScope === 'local_pc') {
    return {
      ok: true,
      message:
        '本机伴侣目录选择服务在线（127.0.0.1:19303），仅支持源目录选择探测；完整 Windows PC 增量备份客户端尚未发布。',
    };
  }
  if (response.status === 401 || response.status === 403) {
    return {
      ok: false,
      message: `本机伴侣拒绝访问（HTTP ${response.status}），请核对本地配对令牌后重试。`,
    };
  }
  return {
    ok: false,
    message:
      '未检测到运行中的本机伴侣服务（127.0.0.1:19303 不可达）。完整 Windows PC 备份客户端尚未发布。',
  };
}

export const PC_BACKUP_COMPANION_TOKEN_HEADER = 'X-PCBackup-Companion-Token' as const;

export function resolvePcBackupCompanionToken(sources?: {
  inputToken?: string | null;
  windowToken?: string | null;
  metaToken?: string | null;
}): string | null {
  const candidates = [sources?.inputToken, sources?.windowToken, sources?.metaToken];
  for (const candidate of candidates) {
    if (typeof candidate === 'string' && candidate.trim().length > 0) {
      return candidate.trim();
    }
  }
  return null;
}

export function buildPcBackupCompanionRequestHeaders(
  companionToken?: string | null,
): Record<string, string> {
  const headers: Record<string, string> = { Accept: 'application/json' };
  const trimmed = typeof companionToken === 'string' ? companionToken.trim() : '';
  if (trimmed.length > 0) {
    headers[PC_BACKUP_COMPANION_TOKEN_HEADER] = trimmed;
  }
  return headers;
}

export interface PcBackupFolderBridgeOutcome {
  ok: boolean;
  cancelled?: boolean;
  selectedPath: string;
  error: string | null;
  notice: string | null;
}

/**
 * Resolves the local PC companion folder-selection bridge response without ever fabricating
 * a fake directory path when the bridge fails, is unreachable, lacks companion authentication,
 * or does not explicitly prove deviceScope === "local_pc" (fail-closed).
 */
export function resolvePcBackupFolderBridgeOutcome(response: {
  ok: boolean;
  path?: string | null;
  deviceScope?: 'local_pc' | 'nas' | string | null;
  bridgeSource?: 'native_host' | 'local_companion';
  status?: number | null;
  companionToken?: string | null;
  cancelled?: boolean;
  errorCode?: string | null;
  errorMessage?: string | null;
  retryAfterSec?: number | null;
}): PcBackupFolderBridgeOutcome {
  const rawPath = typeof response.path === 'string' ? response.path : '';
  const hasCompanionToken =
    typeof response.companionToken === 'string' && response.companionToken.trim().length > 0;

  if (response.bridgeSource === 'local_companion' && !hasCompanionToken) {
    return {
      ok: false,
      selectedPath: '',
      error:
        '尚未提供本机伴侣配对令牌（X-PCBackup-Companion-Token）。请先输入本机伴侣服务状态显示的配对码后再尝试。',
      notice: null,
    };
  }

  if (response.status === 401 || response.status === 403) {
    return {
      ok: false,
      selectedPath: '',
      error:
        'PC 本机伴侣桥接拒绝了配对令牌或 Origin 校验（HTTP 401/403）。请核对本机伴侣配对码后重试。',
      notice: null,
    };
  }

  if (response.deviceScope === 'nas') {
    return {
      ok: false,
      selectedPath: '',
      error:
        '检测到目录选择响应来自远端 NAS（deviceScope="nas"）而非这台电脑的本机伴侣服务，已拒绝将该路径作为本机源目录。',
      notice: null,
    };
  }

  if (response.status === 429 || response.errorCode === 'COMPANION_RATE_LIMITED') {
    const retrySec =
      typeof response.retryAfterSec === 'number' &&
      Number.isFinite(response.retryAfterSec) &&
      response.retryAfterSec > 0
        ? Math.ceil(response.retryAfterSec)
        : null;
    return {
      ok: false,
      selectedPath: '',
      error: retrySec
        ? `本机伴侣配对校验过于频繁（HTTP 429），请等待 ${retrySec} 秒后重试。`
        : '本机伴侣配对校验过于频繁（HTTP 429），请稍后重试。',
      notice: null,
    };
  }

  if (response.status === 503 || response.errorCode === 'FOLDER_PICKER_UNAVAILABLE') {
    const detail =
      typeof response.errorMessage === 'string' && response.errorMessage.trim().length > 0
        ? response.errorMessage.trim()
        : '桌面目录选择器当前不可用（请检查本机桌面环境或图形界面支持）';
    return {
      ok: false,
      selectedPath: '',
      error: detail,
      notice: null,
    };
  }

  if (
    response.cancelled === true &&
    !response.ok &&
    (response.deviceScope === 'local_pc' ||
      (response.bridgeSource === 'native_host' && response.deviceScope == null))
  ) {
    return {
      ok: false,
      cancelled: true,
      selectedPath: '',
      error: null,
      notice: '已取消本机目录选择',
    };
  }

  if (response.ok && rawPath.trim().length > 0) {
    if (response.deviceScope !== 'local_pc') {
      return {
        ok: false,
        selectedPath: '',
        error:
          '目录选择响应缺少有效的本机归属标识（需显式返回 deviceScope="local_pc"），已按 fail-closed 策略拒绝采用该路径。',
        notice: null,
      };
    }
    return {
      ok: true,
      selectedPath: rawPath,
      error: null,
      notice: `已从这台电脑选择源目录：${rawPath}`,
    };
  }

  return {
    ok: false,
    selectedPath: '',
    error:
      '未能连接这台电脑上的 PC 备份本机伴侣服务（http://127.0.0.1:19303 不可达）。完整 Windows PC 端伴侣客户端尚未随本仓库构建发布，请先使用「测试本机伴侣连接」确认服务状态，勿将 NAS 服务端路径当作本机源目录。',
    notice: null,
  };
}

export interface PcBackupJobItem {
  id: string;
  pcName: string;
  sourcePath: string;
  nasTargetPath: string;
  scheduleLabel: string;
  addedFiles: number;
  modifiedFiles: number;
  unchangedFiles: number;
  transferredBytesText: string;
  percent: number;
  serverConfirmedCompleted: boolean;
  status: TaskProgressStatus;
  lastSyncAt: string;
}

export function buildPcBackupDraftJob(input: {
  sourcePath: string;
  nasTargetPath: string;
  schedule: WebdavSchedule;
  executionMode: WorkbenchExecutionMode;
  nowMs?: number;
}): {
  ok: boolean;
  notice: string | null;
  job: PcBackupJobItem | null;
} {
  if (!input.sourcePath.trim() || !input.nasTargetPath.trim()) {
    return { ok: false, notice: null, job: null };
  }
  const feedback = formatWorkbenchMutationFeedback(
    input.executionMode,
    '启动 PC 增量备份任务',
    `已创建 PC 备份任务：${input.sourcePath} → NAS (${input.nasTargetPath})`,
  );
  if (!feedback.allowedInFrontend) {
    return { ok: false, notice: feedback.message, job: null };
  }
  const scheduleOption = WEBDAV_SCHEDULE_OPTIONS.find((o) => o.value === input.schedule);
  return {
    ok: true,
    notice: feedback.message,
    job: {
      id: `pc-job-${input.nowMs ?? Date.now()}`,
      pcName: 'Current-PC-Client',
      sourcePath: input.sourcePath,
      nasTargetPath: input.nasTargetPath,
      scheduleLabel: `${scheduleOption?.label ?? '每 6 小时'}增量同步`,
      addedFiles: 19,
      modifiedFiles: 4,
      unchangedFiles: 640,
      transferredBytesText: '480 MB / 505 MB',
      percent: 95,
      serverConfirmedCompleted: false,
      status: 'transferring',
      lastSyncAt: '正在传输增量分块 (95%)…',
    },
  };
}

// ============================================================================
// 6. Download Workbench Pure Logic (qbittorrent & motrix, UI_UX_DESIGN.md §7.3)
// ============================================================================

export type DownloadTaskFilter = 'all' | 'downloading' | 'completed' | 'stopped';

export const DOWNLOAD_FILTER_OPTIONS: readonly { value: DownloadTaskFilter; label: string }[] = [
  { value: 'all', label: '全部' },
  { value: 'downloading', label: '下载中' },
  { value: 'completed', label: '已完成' },
  { value: 'stopped', label: '已停止' },
] as const;

export interface DownloadTaskItem {
  id: string;
  name: string;
  sourceUri?: string;
  sizeText: string;
  downloadedBytes?: number;
  totalBytes?: number;
  downloadedSizeText?: string;
  downloadSpeedText: string;
  uploadSpeedText: string;
  etaText: string;
  percent: number;
  serverConfirmedCompleted: boolean;
  status: TaskProgressStatus;
  category: 'downloading' | 'completed' | 'stopped';
  engineStatus?: string;
  savePath: string;
  peersText: string;
}

export type DownloadTaskBadgeTone = 'primary' | 'success' | 'warning' | 'danger' | 'neutral';

export interface DownloadTaskCardModel {
  statusLabel: string;
  statusTone: DownloadTaskBadgeTone;
  percent: number;
  widthPercent: number;
  percentText: string;
  percentTone: 'primary' | 'success' | 'warning' | 'danger';
  isIndeterminateConfirm: boolean;
  sizeProgressText: string;
  activityText: string;
  sourceUri: string | null;
  canCopyLink: boolean;
}

function formatCompactBytes(bytes: number): string {
  const safe = Math.max(0, Math.round(Number.isFinite(bytes) ? bytes : 0));
  if (safe < 1024) {
    return `${safe} B`;
  }
  const units = ['KiB', 'MiB', 'GiB', 'TiB'];
  let val = safe;
  for (const unit of units) {
    val /= 1024;
    if (val < 1024 || unit === units[units.length - 1]) {
      return `${val.toFixed(1)} ${unit}`;
    }
  }
  return `${safe} B`;
}

function isSeedingDownloadTask(
  task: DownloadTaskItem,
  providerId: 'qbittorrent' | 'motrix',
): boolean {
  if (providerId !== 'qbittorrent' || task.serverConfirmedCompleted !== true) {
    return false;
  }
  const eng = (task.engineStatus ?? '').trim().toLowerCase();
  if (['uploading', 'stalledup', 'forcedup', 'queuedup', 'seeding'].includes(eng)) {
    return true;
  }
  if ((task.etaText ?? '').includes('做种')) {
    return true;
  }
  const ul = (task.uploadSpeedText ?? '').trim();
  return Boolean(ul && ul !== '0 B/s' && ul !== '0B/s');
}

function isRedundantActivitySegment(segment: string): boolean {
  const s = segment.trim();
  if (!s) {
    return true;
  }
  if (/^\d+(?:\.\d+)?%$/.test(s)) {
    return true;
  }
  if (/^下载进行中(?:\s*\(\d+%\))?$/.test(s)) {
    return true;
  }
  if (/^(?:已暂停|已手动暂停|暂停中|下载中|传输中|已完成|已确认|等待传输速率)$/.test(s)) {
    return true;
  }
  return false;
}

function normalizeActivitySegment(segment: string): string {
  const s = segment.trim();
  if (s === '已完成落盘完整性校验' || s === '落盘校验一致') {
    return '已完成落盘校验';
  }
  return s;
}

export function resolveDownloadTaskCardModel(
  task: DownloadTaskItem,
  providerId: 'qbittorrent' | 'motrix',
): DownloadTaskCardModel {
  const clamped = Math.max(
    0,
    Math.min(100, Math.round(Number.isFinite(task.percent) ? task.percent : 0)),
  );
  const progress = resolveTaskProgressPresentation(
    clamped,
    task.serverConfirmedCompleted,
    task.status,
  );

  let statusLabel = '下载中';
  let statusTone: DownloadTaskBadgeTone = 'primary';
  if (task.status === 'error') {
    statusLabel = '异常';
    statusTone = 'danger';
  } else if (task.status === 'paused') {
    statusLabel = '暂停中';
    statusTone = 'warning';
  } else if (task.serverConfirmedCompleted === true) {
    statusLabel = isSeedingDownloadTask(task, providerId) ? '做种中' : '已完成';
    statusTone = 'success';
  } else if (progress.isIndeterminateConfirm || task.status === 'confirming') {
    statusLabel = '校验中';
    statusTone = 'primary';
  } else if ((task.status as string) === 'queued') {
    statusLabel = '队列中';
    statusTone = 'neutral';
  }

  const rawTotalText = (task.sizeText ?? '').trim();
  const totalText = rawTotalText && rawTotalText !== '--' ? rawTotalText : '待解析';
  const rawDlBytes = typeof task.downloadedBytes === 'number' && Number.isFinite(task.downloadedBytes)
    ? Math.max(0, task.downloadedBytes)
    : undefined;
  const rawTotalBytes = typeof task.totalBytes === 'number' && Number.isFinite(task.totalBytes)
    ? Math.max(0, task.totalBytes)
    : undefined;
  let downloadedText = (task.downloadedSizeText ?? '').trim();
  if (!downloadedText) {
    if (task.serverConfirmedCompleted === true && totalText !== '待解析') {
      downloadedText = totalText;
    } else if (rawDlBytes !== undefined && rawDlBytes > 0) {
      downloadedText = formatCompactBytes(rawDlBytes);
    } else if (rawTotalBytes !== undefined && rawTotalBytes > 0 && progress.percent > 0) {
      downloadedText = formatCompactBytes(Math.round((progress.percent / 100) * rawTotalBytes));
    } else {
      downloadedText = '0 B';
    }
  }
  const resolvedTotalText =
    totalText === '待解析' && rawTotalBytes !== undefined && rawTotalBytes > 0
      ? formatCompactBytes(rawTotalBytes)
      : totalText;

  const sizeProgressText = `${downloadedText} / ${resolvedTotalText}`;

  const rawParts = [task.etaText ?? '', task.peersText ?? '']
    .flatMap((chunk) => chunk.split('·'))
    .map((s) => s.trim())
    .filter((s) => !isRedundantActivitySegment(s))
    .map((s) => normalizeActivitySegment(s));
  const uniqueParts: string[] = [];
  for (const part of rawParts) {
    if (!uniqueParts.includes(part)) {
      uniqueParts.push(part);
    }
  }

  const cleanSource = (task.sourceUri ?? '').trim();
  const sourceUri = cleanSource.length > 0 ? cleanSource : null;

  return {
    statusLabel,
    statusTone,
    percent: progress.percent,
    widthPercent: progress.widthPercent,
    percentText: `${progress.percent}%`,
    percentTone: progress.tone,
    isIndeterminateConfirm: progress.isIndeterminateConfirm,
    sizeProgressText,
    activityText: uniqueParts.join(' · '),
    sourceUri,
    canCopyLink: Boolean(sourceUri),
  };
}

export function filterDownloadTasks(
  tasks: readonly DownloadTaskItem[],
  filter: DownloadTaskFilter,
): DownloadTaskItem[] {
  if (filter === 'all') {
    return [...tasks];
  }
  return tasks.filter((task) => task.category === filter);
}

export function stepSpeedLimitValue(
  currentValue: number,
  stepDelta: number,
  min = 1,
  max = 1000,
): number {
  const next = Math.round(currentValue + stepDelta);
  return Math.max(min, Math.min(max, next));
}

/**
 * Fault-tolerant URI component decoder that never throws URIError on malformed `%`
 * (such as `100%-complete.zip`) or truncated/invalid UTF-8 escape sequences (`%E0%A4%A`),
 * while still decoding valid percent-encoded UTF-8 sequences in the same string.
 */
export function safeDecodeUriComponent(raw: string): string {
  if (!raw) {
    return '';
  }
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw.replace(/(?:%[0-9A-Fa-f]{2})+/g, (segment) => {
      try {
        return decodeURIComponent(segment);
      } catch {
        return segment;
      }
    });
  }
}

export function inferDownloadTaskName(rawInput: string, fallbackIndex = 1): string {
  const trimmed = rawInput.trim();
  if (!trimmed) {
    return `新建下载任务-${fallbackIndex}`;
  }

  if (trimmed.toLowerCase().startsWith('magnet:?')) {
    const queryPart = trimmed.slice(trimmed.indexOf('?') + 1);
    for (const pair of queryPart.split('&')) {
      const eqIdx = pair.indexOf('=');
      const key = (eqIdx >= 0 ? pair.slice(0, eqIdx) : pair).toLowerCase();
      if (key === 'dn') {
        const rawDn = eqIdx >= 0 ? pair.slice(eqIdx + 1) : '';
        const decodedDn = safeDecodeUriComponent(rawDn.replace(/\+/g, '%20')).trim();
        if (decodedDn) {
          return decodedDn;
        }
      }
    }
  }

  const withoutHashOrQuery = trimmed.split('#')[0].split('?')[0];
  const withoutScheme = withoutHashOrQuery.replace(/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\/[^/]*/, '');
  const segments = withoutScheme.split('/').filter(Boolean);
  const lastSegment = segments.pop() ?? '';
  const decodedSegment = safeDecodeUriComponent(lastSegment).trim();
  if (decodedSegment) {
    return decodedSegment;
  }

  return `新建下载任务-${fallbackIndex}`;
}

// ============================================================================
// 7. Cloud Sync Workbench State Machine (115sync & aliyundrivesync, §7.3.1-§7.3.4)
// ============================================================================

export type CloudSyncProviderId = '115sync' | 'aliyundrivesync';

export interface CloudSyncProviderMeta {
  id: CloudSyncProviderId;
  workbenchTitle: string;
  providerName: string;
  connectHeading: string;
  appIdPlaceholder: string;
  guideTitle: string;
  guideSteps: readonly string[];
}

export const CLOUD_SYNC_PROVIDERS: Record<CloudSyncProviderId, CloudSyncProviderMeta> = {
  '115sync': {
    id: '115sync',
    workbenchTitle: '115 云备份',
    providerName: '115 网盘',
    connectHeading: '连接 115 账号',
    appIdPlaceholder: '输入 115 开放平台 App ID（如 115-open-884210）',
    guideTitle: '如何获取 115 开放平台 App ID',
    guideSteps: [
      '1. 登录 115 开放平台开发者中心，创建个人 NAS 同步应用。',
      '2. 在应用详情页启用「设备扫码授权 (OAuth Device Flow)」权限。',
      '3. 复制分配的 App ID 粘贴至下方输入框，点击「验证并继续」。',
    ],
  },
  aliyundrivesync: {
    id: 'aliyundrivesync',
    workbenchTitle: '阿里云盘备份',
    providerName: '阿里云盘',
    connectHeading: '连接阿里云盘账号',
    appIdPlaceholder: '输入阿里云盘开放平台 App ID（如 aliyun-open-992031）',
    guideTitle: '如何获取阿里云盘开放平台 App ID',
    guideSteps: [
      '1. 登录阿里云盘开放平台控制台，创建个人存储同步应用。',
      '2. 勾选文件读取、写入与离线断点续传授权范围。',
      '3. 复制应用 App ID 粘贴至下方输入框，点击「验证并继续」。',
    ],
  },
};

export interface CloudSyncCompletedPathItem {
  side: 'NAS' | 'CLOUD';
  path: string;
}

export interface CloudSyncTask {
  id: string;
  accountId: string;
  name: string;
  direction: WebdavDirection;
  nasPath: string;
  cloudPath: string;
  schedule: WebdavSchedule;
  percent: number;
  serverConfirmedCompleted: boolean;
  status: TaskProgressStatus;
  lastRunText: string;
}

export interface CloudSyncAccountProfile {
  accountId: string;
  accountName: string;
  quotaUsedText: string;
  quotaTotalText: string;
  completedPaths: readonly CloudSyncCompletedPathItem[];
}

export type CloudSyncViewPhase =
  | 'unconfigured'
  | 'changing_app_id'
  | 'qr_connecting'
  | 'connected'
  | 'exception';

export type CloudSyncVerifyErrorReason = 'invalid_app_id' | 'network_error';
export type CloudSyncExceptionType = 'app_id_invalid' | 'auth_expired' | 'network_unreachable';
export type CloudSyncLogoutFailureType = 'timeout_unknown' | 'cleanup_incomplete' | 'pause_failed';

export interface CloudSyncState {
  providerId: CloudSyncProviderId;
  phase: CloudSyncViewPhase;
  savedAppId: string;
  appIdInput: string;
  isVerifyingAppId: boolean;
  appIdVerifyError: string | null;
  qrExpired: boolean;
  qrCodeToken: string;
  activeAccount: CloudSyncAccountProfile | null;
  knownAccounts: Record<string, CloudSyncAccountProfile>;
  tasksByAccountId: Record<string, CloudSyncTask[]>;
  exceptionType: CloudSyncExceptionType | null;
  logoutModalOpen: boolean;
  logoutWipeLocalData: boolean;
  logoutBusy: boolean;
  logoutFailure: CloudSyncLogoutFailureType | null;
}

export function createInitialCloudSyncState(
  providerId: CloudSyncProviderId,
  executionMode: WorkbenchExecutionMode = 'demo',
): CloudSyncState {
  if (executionMode === 'live') {
    return {
      providerId,
      phase: 'unconfigured',
      savedAppId: '',
      appIdInput: '',
      isVerifyingAppId: false,
      appIdVerifyError: null,
      qrExpired: false,
      qrCodeToken: '',
      activeAccount: null,
      knownAccounts: {},
      tasksByAccountId: {},
      exceptionType: null,
      logoutModalOpen: false,
      logoutWipeLocalData: false,
      logoutBusy: false,
      logoutFailure: null,
    };
  }
  const is115 = providerId === '115sync';
  const defaultAccountId = is115 ? '115-acct-main' : 'ali-acct-main';
  const secondaryAccountId = is115 ? '115-acct-studio' : 'ali-acct-studio';
  const providerLabel = is115 ? '115' : '阿里云盘';

  const mainAccount: CloudSyncAccountProfile = {
    accountId: defaultAccountId,
    accountName: is115 ? '极客家庭主账号 (138****6620)' : '小米家庭云盘 (186****0921)',
    quotaUsedText: is115 ? '3.82 TB' : '1.46 TB',
    quotaTotalText: is115 ? '15.00 TB' : '8.00 TB',
    completedPaths: [
      { side: 'NAS', path: '/nas/pool0/u10001/data/Photos' },
      { side: 'CLOUD', path: '/Backup/MiNAS_Photos' },
      { side: 'NAS', path: '/nas/pool0/u10001/data/FamilyVideo' },
      { side: 'CLOUD', path: '/Backup/MiNAS_Video' },
    ],
  };

  const secondaryAccount: CloudSyncAccountProfile = {
    accountId: secondaryAccountId,
    accountName: is115 ? '工作室冷备号 (159****3310)' : '工作室素材盘 (139****7742)',
    quotaUsedText: '420 GB',
    quotaTotalText: '5.00 TB',
    completedPaths: [
      { side: 'NAS', path: '/nas/pool0/u10001/data/WorkArchive' },
      { side: 'CLOUD', path: '/StudioBackup/Archive' },
    ],
  };

  return {
    providerId,
    phase: 'connected',
    savedAppId: is115 ? '115-open-884210' : 'aliyun-open-992031',
    appIdInput: is115 ? '115-open-884210' : 'aliyun-open-992031',
    isVerifyingAppId: false,
    appIdVerifyError: null,
    qrExpired: false,
    qrCodeToken: `${providerId}-qr-session-2026`,
    activeAccount: mainAccount,
    knownAccounts: {
      [defaultAccountId]: mainAccount,
      [secondaryAccountId]: secondaryAccount,
    },
    tasksByAccountId: {
      [defaultAccountId]: [
        {
          id: `${providerId}-task-1`,
          accountId: defaultAccountId,
          name: `${providerLabel}相册增量备份`,
          direction: 'upload',
          nasPath: '/nas/pool0/u10001/data/Photos',
          cloudPath: '/Backup/MiNAS_Photos',
          schedule: '6h',
          percent: 100,
          serverConfirmedCompleted: true,
          status: 'completed',
          lastRunText: '12 分钟前完成 · 校验通过',
        },
        {
          id: `${providerId}-task-2`,
          accountId: defaultAccountId,
          name: `${providerLabel}家庭视频归档`,
          direction: 'upload',
          nasPath: '/nas/pool0/u10001/data/FamilyVideo',
          cloudPath: '/Backup/MiNAS_Video',
          schedule: '24h',
          percent: 100,
          serverConfirmedCompleted: false,
          status: 'confirming',
          lastRunText: '分块上传已完成 · 等待远端合并确认',
        },
      ],
      [secondaryAccountId]: [],
    },
    exceptionType: null,
    logoutModalOpen: false,
    logoutWipeLocalData: false,
    logoutBusy: false,
    logoutFailure: null,
  };
}

export function openChangeAppIdFlow(state: CloudSyncState): CloudSyncState {
  return {
    ...state,
    phase: 'changing_app_id',
    appIdInput: state.savedAppId,
    isVerifyingAppId: false,
    appIdVerifyError: null,
    exceptionType: null,
  };
}

export function startVerifyAppId(state: CloudSyncState, rawInput: string): CloudSyncState {
  return {
    ...state,
    appIdInput: rawInput,
    isVerifyingAppId: true,
    appIdVerifyError: null,
  };
}

export function resolveVerifyAppIdFailure(
  state: CloudSyncState,
  reason: CloudSyncVerifyErrorReason,
): CloudSyncState {
  const message =
    reason === 'invalid_app_id'
      ? '此 App ID 不可用，请核对后重新输入'
      : '暂时无法验证，请重试';

  return {
    ...state,
    isVerifyingAppId: false,
    appIdVerifyError: message,
  };
}

export function resolveVerifyAppIdSuccess(
  state: CloudSyncState,
  verifiedAppId: string,
): CloudSyncState {
  const trimmed = verifiedAppId.trim();
  return {
    ...state,
    phase: 'qr_connecting',
    savedAppId: trimmed,
    appIdInput: trimmed,
    isVerifyingAppId: false,
    appIdVerifyError: null,
    qrExpired: false,
    qrCodeToken: `${state.providerId}-qr-${trimmed}`,
    activeAccount: null,
    exceptionType: null,
  };
}

export function connectCloudSyncAccount(
  state: CloudSyncState,
  accountId: string,
): CloudSyncState {
  const existing = state.knownAccounts[accountId];
  const account: CloudSyncAccountProfile = existing ?? {
    accountId,
    accountName: `新授权账号 (${accountId})`,
    quotaUsedText: '0 GB',
    quotaTotalText: '5.00 TB',
    completedPaths: [],
  };

  return {
    ...state,
    phase: 'connected',
    qrExpired: false,
    activeAccount: account,
    knownAccounts: {
      ...state.knownAccounts,
      [accountId]: account,
    },
    tasksByAccountId: {
      ...state.tasksByAccountId,
      [accountId]: state.tasksByAccountId[accountId] ?? [],
    },
    exceptionType: null,
  };
}

export function getActiveAccountTasks(state: CloudSyncState): CloudSyncTask[] {
  if (state.phase !== 'connected' || !state.activeAccount) {
    return [];
  }
  return state.tasksByAccountId[state.activeAccount.accountId] ?? [];
}

export function openCloudLogoutModal(state: CloudSyncState): CloudSyncState {
  return {
    ...state,
    logoutModalOpen: true,
    logoutWipeLocalData: false,
    logoutBusy: false,
    logoutFailure: null,
  };
}

export function closeCloudLogoutModal(state: CloudSyncState): CloudSyncState {
  if (state.logoutBusy) {
    return state;
  }
  return {
    ...state,
    logoutModalOpen: false,
    logoutWipeLocalData: false,
    logoutFailure: null,
  };
}

export function setCloudLogoutWipeOption(
  state: CloudSyncState,
  wipeLocalData: boolean,
): CloudSyncState {
  if (state.logoutBusy) {
    return state;
  }
  return {
    ...state,
    logoutWipeLocalData: wipeLocalData,
    logoutFailure: null,
  };
}

export function executeCloudLogoutSuccess(state: CloudSyncState): CloudSyncState {
  const activeId = state.activeAccount?.accountId;
  const nextTasksByAccount = { ...state.tasksByAccountId };

  if (activeId) {
    if (state.logoutWipeLocalData) {
      // Level 2: delete tasks, checkpoints, cache, and incomplete files for this account; keep App ID
      nextTasksByAccount[activeId] = [];
    } else {
      // Level 1: pause tasks and save checkpoint progress; keep App ID
      nextTasksByAccount[activeId] = (nextTasksByAccount[activeId] ?? []).map((task) =>
        task.serverConfirmedCompleted
          ? task
          : {
              ...task,
              status: 'paused',
              lastRunText: '已暂停并保存断点 · 重新登录可继续',
            },
      );
    }
  }

  return {
    ...state,
    phase: 'qr_connecting',
    activeAccount: null,
    tasksByAccountId: nextTasksByAccount,
    logoutModalOpen: false,
    logoutWipeLocalData: false,
    logoutBusy: false,
    logoutFailure: null,
    qrExpired: false,
  };
}

export interface CloudLogoutRecoveryPresentation {
  message: string;
  actionLabel: '↻ 刷新状态' | '继续清理' | '重试';
  actionType: 'refresh_status' | 'continue_cleanup' | 'retry_logout';
}

export interface CloudLogoutModalPresentation {
  title: string;
  checkboxLabel: string;
  bodyCopy: string;
  primaryButtonLabel: string;
  primaryButtonTone: 'default' | 'danger';
  showCompletedPaths: boolean;
  completedPathsHeader: string;
  formattedCompletedPaths: string[];
  recovery: CloudLogoutRecoveryPresentation | null;
}

export function getCloudLogoutModalPresentation(
  state: CloudSyncState,
): CloudLogoutModalPresentation {
  const providerMeta = CLOUD_SYNC_PROVIDERS[state.providerId];
  const accountName = state.activeAccount?.accountName ?? '当前账号';
  const completedPaths = state.activeAccount?.completedPaths ?? [];

  let recovery: CloudLogoutRecoveryPresentation | null = null;
  if (state.logoutFailure === 'timeout_unknown') {
    recovery = {
      message: '请求超时，未能确认账号是否已完成退出，请先刷新状态。',
      actionLabel: '↻ 刷新状态',
      actionType: 'refresh_status',
    };
  } else if (state.logoutFailure === 'cleanup_incomplete') {
    recovery = {
      message: '部分缓存或未完成分片尚未清理完毕，账号暂未退出。',
      actionLabel: '继续清理',
      actionType: 'continue_cleanup',
    };
  } else if (state.logoutFailure === 'pause_failed') {
    recovery = {
      message: '暂停任务或保存断点失败，账号仍保持已连接状态。',
      actionLabel: '重试',
      actionType: 'retry_logout',
    };
  }

  if (state.logoutWipeLocalData) {
    return {
      title: `退出此 NAS 上的${providerMeta.providerName}账号「${accountName}」？`,
      checkboxLabel: '同时删除此账号的任务、缓存和未完成文件',
      bodyCopy: '此账号的任务、断点、缓存和未完成文件将被删除，无法续传。已完成文件保留。',
      primaryButtonLabel: state.logoutBusy ? '⟳ 正在清理并退出…' : '清理并退出',
      primaryButtonTone: 'danger',
      showCompletedPaths: true,
      completedPathsHeader: '如需删除已同步完成的数据，请前往手动删除：',
      formattedCompletedPaths: completedPaths.map((item) =>
        item.side === 'NAS'
          ? `NAS · ${item.path}`
          : `${providerMeta.providerName} · ${item.path}`,
      ),
      recovery,
    };
  }

  return {
    title: `退出此 NAS 上的${providerMeta.providerName}账号「${accountName}」？`,
    checkboxLabel: '同时删除此账号的任务、缓存和未完成文件',
    bodyCopy: '任务将暂停并保存进度。重新登录此账号后可继续。',
    primaryButtonLabel: state.logoutBusy ? '⟳ 正在保存进度并退出…' : '退出账号',
    primaryButtonTone: 'default',
    showCompletedPaths: false,
    completedPathsHeader: '',
    formattedCompletedPaths: [],
    recovery,
  };
}

export interface CloudExceptionPresentation {
  badgeText: 'App ID 已失效' | '授权已失效' | '暂时无法连接';
  accountName: string | null;
  description: string;
  primaryButtonLabel: '更换 App ID' | '重新扫码' | '↻ 重试';
  primaryAction: 'change_app_id' | 'rescan_qr' | 'retry_connect';
}

export function getCloudExceptionPresentation(
  providerId: CloudSyncProviderId,
  exceptionType: CloudSyncExceptionType,
  accountName: string | null,
): CloudExceptionPresentation {
  const providerMeta = CLOUD_SYNC_PROVIDERS[providerId];

  if (exceptionType === 'app_id_invalid') {
    return {
      badgeText: 'App ID 已失效',
      accountName,
      description: `当前 ${providerMeta.providerName} App ID 已失效或被停用，请更换有效 App ID 后继续使用。`,
      primaryButtonLabel: '更换 App ID',
      primaryAction: 'change_app_id',
    };
  }

  if (exceptionType === 'auth_expired') {
    return {
      badgeText: '授权已失效',
      accountName: accountName ?? '当前账号',
      description: `账号「${accountName ?? '当前账号'}」的登录授权已过期，请重新扫码恢复同步任务。`,
      primaryButtonLabel: '重新扫码',
      primaryAction: 'rescan_qr',
    };
  }

  return {
    badgeText: '暂时无法连接',
    accountName: accountName ?? '当前账号',
    description: `当前无法连接${providerMeta.providerName}远端服务（账号：${accountName ?? '当前账号'}），请检查网络后重试。`,
    primaryButtonLabel: '↻ 重试',
    primaryAction: 'retry_connect',
  };
}

export type CloudLogoutRecoveryActionType =
  | 'refresh_status'
  | 'continue_cleanup'
  | 'retry_logout';

export type CloudLogoutReconciliationStatus =
  | 'confirmed_connected'
  | 'confirmed_logged_out'
  | 'unavailable';

export interface CloudLogoutRecoveryExecutionResult {
  state: CloudSyncState;
  notice: string;
  outcome:
    | 'reconciled_still_connected'
    | 'reconciled_logged_out'
    | 'reconciliation_unavailable'
    | 'cleanup_completed_demo'
    | 'logout_completed_demo'
    | 'blocked_backend_unconfirmed';
}

/**
 * Handles the 3 distinct recovery actions in the CloudSync logout modal (`refresh_status`,
 * `continue_cleanup`, `retry_logout`). Distinguishes 3 reconciliation outcomes for `refresh_status`:
 * `confirmed_connected`, `confirmed_logged_out`, and `unavailable` (when live backend status
 * cannot be verified, keeping `timeout_unknown` instead of falsely claiming reconciliation succeeded).
 */
export function executeCloudLogoutRecoveryAction(
  state: CloudSyncState,
  actionType: CloudLogoutRecoveryActionType,
  options: {
    executionMode: WorkbenchExecutionMode;
    reconciliationStatus?: CloudLogoutReconciliationStatus;
    serverConfirmedLoggedOut?: boolean;
  },
): CloudLogoutRecoveryExecutionResult {
  const providerMeta = CLOUD_SYNC_PROVIDERS[state.providerId];

  if (actionType === 'refresh_status') {
    const effectiveStatus: CloudLogoutReconciliationStatus =
      options.reconciliationStatus ??
      (options.serverConfirmedLoggedOut === true
        ? 'confirmed_logged_out'
        : options.executionMode === 'demo'
          ? 'confirmed_connected'
          : 'unavailable');

    if (effectiveStatus === 'confirmed_logged_out') {
      return {
        state: executeCloudLogoutSuccess(state),
        notice: `已向服务端刷新状态：确认${providerMeta.providerName}账号已完成退出。`,
        outcome: 'reconciled_logged_out',
      };
    }

    if (effectiveStatus === 'unavailable') {
      return {
        state: {
          ...state,
          logoutBusy: false,
          logoutFailure: 'timeout_unknown',
        },
        notice: `当前处于真实设备模式，${providerMeta.providerName}账号状态查询接口不可达，尚未核实服务端是否已完成退出；已保留当前未知状态与本地任务记录，请勿视为已完成对账。`,
        outcome: 'reconciliation_unavailable',
      };
    }

    // effectiveStatus === 'confirmed_connected'
    return {
      state: {
        ...state,
        phase: 'connected',
        logoutBusy: false,
        logoutFailure: null,
      },
      notice:
        options.executionMode === 'demo'
          ? `[演示模拟] 已刷新${providerMeta.providerName}账号状态：确认上次超时请求未生效，账号仍保持已连接，原同步任务与断点完整保留。`
          : `已向服务端完成状态对账：确认${providerMeta.providerName}账号仍保持已连接，本地任务与断点完整保留。`,
      outcome: 'reconciled_still_connected',
    };
  }

  if (actionType === 'continue_cleanup') {
    if (options.executionMode === 'live' && options.serverConfirmedLoggedOut !== true) {
      return {
        state: {
          ...state,
          logoutBusy: false,
          logoutFailure: 'cleanup_incomplete',
        },
        notice:
          '当前处于真实设备模式，后端清理接口尚未确认残留分片清理完成，已保持原账号状态供继续重试。',
        outcome: 'blocked_backend_unconfirmed',
      };
    }

    return {
      state: executeCloudLogoutSuccess({
        ...state,
        logoutWipeLocalData: true,
      }),
      notice: `[演示模拟] 已继续清理此账号的残留缓存与未完成分片，并退出${providerMeta.providerName}账号（非真实设备状态）。`,
      outcome: 'cleanup_completed_demo',
    };
  }

  // actionType === 'retry_logout' (from pause_failed)
  if (options.executionMode === 'live' && options.serverConfirmedLoggedOut !== true) {
    return {
      state: {
        ...state,
        logoutBusy: false,
        logoutFailure: 'pause_failed',
      },
      notice:
        '当前处于真实设备模式，后端暂停任务并保存断点接口尚未就绪，账号仍保持已连接状态。',
      outcome: 'blocked_backend_unconfirmed',
    };
  }

  return {
    state: executeCloudLogoutSuccess({
      ...state,
      logoutWipeLocalData: false,
    }),
    notice: `[演示模拟] 已重试暂停同步任务并保存断点进度，${providerMeta.providerName}账号已退出（非真实设备状态）。`,
    outcome: 'logout_completed_demo',
  };
}

// ============================================================================
// 8. Transient Modal / Sheet Layer Stack Pure Helpers (Point 6 Escape & Focus)
// ============================================================================

export function pushTransientModalLayer(
  stack: readonly string[],
  layerId: string,
): string[] {
  const filtered = stack.filter((id) => id !== layerId);
  return [...filtered, layerId];
}

export function removeTransientModalLayer(
  stack: readonly string[],
  layerId: string,
): string[] {
  return stack.filter((id) => id !== layerId);
}

export function isTopTransientModalLayer(
  stack: readonly string[],
  layerId: string,
): boolean {
  return stack.length > 0 && stack[stack.length - 1] === layerId;
}

export interface CreateSubfolderAttemptResult {
  allowed: boolean;
  nextPath: string | null;
  nextDirectories: string[];
  selectedPath: string;
  message: string | null;
}

export function resolveCreateSubfolderAttempt(options: {
  executionMode: WorkbenchExecutionMode;
  currentPath: string;
  customSubfolder: string;
  availableDirs: readonly string[];
}): CreateSubfolderAttemptResult {
  const rawSubfolder = options.customSubfolder;
  if (!rawSubfolder || !rawSubfolder.trim()) {
    return {
      allowed: false,
      nextPath: null,
      nextDirectories: [...options.availableDirs],
      selectedPath: options.currentPath,
      message: null,
    };
  }
  if (!options.currentPath || !options.currentPath.trim()) {
    return {
      allowed: false,
      nextPath: null,
      nextDirectories: [...options.availableDirs],
      selectedPath: options.currentPath,
      message: '请先选择父级目录后再新建子目录',
    };
  }
  if (
    rawSubfolder.includes('/') ||
    rawSubfolder.includes('\\') ||
    rawSubfolder === '.' ||
    rawSubfolder === '..' ||
    rawSubfolder.length > 120 ||
    /[\x00-\x1f\x7f]/.test(rawSubfolder)
  ) {
    return {
      allowed: false,
      nextPath: null,
      nextDirectories: [...options.availableDirs],
      selectedPath: options.currentPath,
      message: '子目录名称格式非法（禁止路径分隔符、.. 或控制字符）',
    };
  }
  const base = options.currentPath.replace(/\/+$/, '') || '';
  const nextPath = `${base}/${rawSubfolder}`;
  const feedback = formatWorkbenchMutationFeedback(
    options.executionMode,
    `新建子目录「${nextPath}」`,
    `已在沙箱目录列表中创建子目录：${nextPath}`,
  );
  if (!feedback.allowedInFrontend) {
    return {
      allowed: false,
      nextPath,
      nextDirectories: [...options.availableDirs],
      selectedPath: options.currentPath,
      message: feedback.message,
    };
  }
  const nextDirectories = options.availableDirs.includes(nextPath)
    ? [...options.availableDirs]
    : [...options.availableDirs, nextPath];
  return {
    allowed: true,
    nextPath,
    nextDirectories,
    selectedPath: nextPath,
    message: feedback.message,
  };
}

export interface DockerctlOverviewRequestTarget {
  basePath: string;
  url: string;
  headers: Record<string, string>;
}

export function resolveDockerctlOverviewRequestTarget(
  pathname: string,
  metaBasePath?: string | null,
  metaSessionToken?: string | null,
): DockerctlOverviewRequestTarget | null {
  const cleanMetaBase = (metaBasePath ?? '')
    .trim()
    .replace(/^\/[A-Za-z]:(?=\/|$)/, '')
    .replace(/\/+$/, '');
  let basePath = '';
  if (
    cleanMetaBase &&
    !/^__[A-Z0-9_]+__$/.test(cleanMetaBase) &&
    /^\/plugin\/[^/]+(?:\/pluginhub\/apps)?\/dockerctl$/i.test(cleanMetaBase)
  ) {
    basePath = cleanMetaBase;
  } else {
    const cleanPathname = (pathname ?? '').trim().replace(/^\/[A-Za-z]:(?=\/|$)/, '');
    const match = cleanPathname.match(
      /^(\/plugin\/[^/]+\/pluginhub\/apps\/dockerctl|\/plugin\/[^/]+\/dockerctl|\/dockerctl)(?:\/|$)/i,
    );
    if (match) {
      basePath = match[1];
    }
  }
  if (!basePath) {
    return null;
  }
  const headers: Record<string, string> = { Accept: 'application/json' };
  const cleanSession = (metaSessionToken ?? '').trim();
  if (cleanSession && !/^__[A-Z0-9_]+__$/.test(cleanSession)) {
    headers['X-Dockerctl-Session'] = cleanSession;
  }
  return {
    basePath,
    url: `${basePath}/api/overview`,
    headers,
  };
}

export function mergeDirectoryOptions(
  existing: readonly string[],
  incoming: readonly string[],
  options?: { replace?: boolean; preservePaths?: readonly (string | undefined | null)[] },
): string[] {
  const cleanIncoming = incoming.filter(
    (item): item is string => typeof item === 'string' && item.trim().length > 0,
  );
  const cleanPreserved = (options?.preservePaths ?? []).filter(
    (item): item is string => typeof item === 'string' && item.trim().length > 0,
  );
  if (options?.replace) {
    return Array.from(new Set([...cleanIncoming, ...cleanPreserved]));
  }
  const cleanExisting = existing.filter(
    (item): item is string => typeof item === 'string' && item.trim().length > 0,
  );
  return Array.from(new Set([...cleanExisting, ...cleanIncoming, ...cleanPreserved]));
}

export interface DownloadManagedEngineInfo {
  providerId: 'qbittorrent' | 'motrix';
  containerName: string;
  defaultImage: string;
  recommendedImages: string[];
  loopbackBind: string;
  port: number;
  memoryLimit: string;
  pidsLimit: string;
  readOnlyRootFs: boolean;
  configDir: string;
  dataMountLogical: string;
  exists: boolean;
  running: boolean;
  status: string;
  image: string;
  ownershipVerified: boolean;
  canStart: boolean;
  canStop: boolean;
  canUninstall: boolean;
  metadataPresent: boolean;
}

export interface DownloadDiskSpaceStatus {
  probePath: string;
  freeBytes: number;
  totalBytes: number;
  freeMiB: number;
  minRequiredMiB: number;
  sufficient: boolean;
  available: boolean;
  error?: string;
}

export interface DownloadBridgeNatPreflight {
  daemonIptablesFalse: boolean | null;
  ipForwardEnabled: boolean | null;
  docker0Cidr: string;
  masqueradeRuleActive: boolean;
  forwardPolicy: string;
  persistedEnabled: boolean;
  natNeeded: boolean;
  stateFilePath: string;
}

export interface DownloadManagedEngineSnapshot {
  providerId: 'qbittorrent' | 'motrix';
  dockerReady: boolean;
  dockerVersion: string;
  managedEngine: DownloadManagedEngineInfo;
  diskSpace: DownloadDiskSpaceStatus;
  bridgeNat: DownloadBridgeNatPreflight;
}

export function normalizeDownloadEngineStatusPayload(
  raw: unknown,
  fallbackProvider: 'qbittorrent' | 'motrix',
): DownloadManagedEngineSnapshot | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  const eng =
    obj.managedEngine && typeof obj.managedEngine === 'object'
      ? (obj.managedEngine as Record<string, unknown>)
      : null;
  if (!eng) {
    return null;
  }
  const disk =
    obj.diskSpace && typeof obj.diskSpace === 'object'
      ? (obj.diskSpace as Record<string, unknown>)
      : {};
  const nat =
    obj.bridgeNat && typeof obj.bridgeNat === 'object'
      ? (obj.bridgeNat as Record<string, unknown>)
      : {};
  const pid: 'qbittorrent' | 'motrix' =
    obj.providerId === 'motrix' || fallbackProvider === 'motrix' ? 'motrix' : 'qbittorrent';
  const defaultImage =
    pid === 'qbittorrent'
      ? 'lscr.io/linuxserver/qbittorrent:5.2.3_v2.0.14-ls474'
      : 'ghcr.io/agalwood/motrix-server:2.0.0-beta.40';
  const recImages = Array.isArray(eng.recommendedImages)
    ? eng.recommendedImages.map((x) => String(x)).filter(Boolean)
    : [defaultImage];
  return {
    providerId: pid,
    dockerReady: Boolean(obj.dockerReady),
    dockerVersion: String(obj.dockerVersion ?? ''),
    managedEngine: {
      providerId: pid,
      containerName: String(eng.containerName ?? `xiaomi-hub-${pid}`),
      defaultImage: String(eng.defaultImage ?? defaultImage),
      recommendedImages: recImages.length > 0 ? recImages : [defaultImage],
      loopbackBind: String(
        eng.loopbackBind ?? (pid === 'qbittorrent' ? '127.0.0.1:18088:18088' : '127.0.0.1:8080:8080'),
      ),
      port: Number(eng.port ?? (pid === 'qbittorrent' ? 18088 : 8080)),
      memoryLimit: String(eng.memoryLimit ?? (pid === 'qbittorrent' ? '512m' : '384m')),
      pidsLimit: String(eng.pidsLimit ?? (pid === 'qbittorrent' ? '256' : '192')),
      readOnlyRootFs: Boolean(eng.readOnlyRootFs),
      configDir: String(eng.configDir ?? `/data/plugin/${pid}/engine-config`),
      dataMountLogical: String(eng.dataMountLogical ?? '/nas/pool0/u10001/data'),
      exists: Boolean(eng.exists),
      running: Boolean(eng.running),
      status: String(eng.status ?? 'not_installed'),
      image: String(eng.image ?? ''),
      ownershipVerified: Boolean(eng.ownershipVerified),
      canStart: Boolean(eng.canStart),
      canStop: Boolean(eng.canStop),
      canUninstall: Boolean(eng.canUninstall),
      metadataPresent: Boolean(eng.metadataPresent),
    },
    diskSpace: {
      probePath: String(disk.probePath ?? '/data'),
      freeBytes: Number(disk.freeBytes ?? 0),
      totalBytes: Number(disk.totalBytes ?? 0),
      freeMiB: Number(disk.freeMiB ?? 0),
      minRequiredMiB: Number(disk.minRequiredMiB ?? 768),
      sufficient: Boolean(disk.sufficient),
      available: Boolean(disk.available),
      error: disk.error ? String(disk.error) : undefined,
    },
    bridgeNat: {
      daemonIptablesFalse:
        typeof nat.daemonIptablesFalse === 'boolean' ? nat.daemonIptablesFalse : null,
      ipForwardEnabled:
        typeof nat.ipForwardEnabled === 'boolean' ? nat.ipForwardEnabled : null,
      docker0Cidr: String(nat.docker0Cidr ?? ''),
      masqueradeRuleActive: Boolean(nat.masqueradeRuleActive),
      forwardPolicy: String(nat.forwardPolicy ?? 'unknown'),
      persistedEnabled: Boolean(nat.persistedEnabled),
      natNeeded: Boolean(nat.natNeeded),
      stateFilePath: String(nat.stateFilePath ?? '/data/plugin/xiaomi-docker-bridge-nat.json'),
    },
  };
}
