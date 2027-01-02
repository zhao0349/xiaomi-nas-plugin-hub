import { formatByteSize, type FormatByteSizeOptions } from './byteFormat';

export type StandaloneWorkbenchPluginId =
  | 'songloft'
  | 'nvr'
  | 'dockerctl'
  | 'pcbackup'
  | 'webdav'
  | 'qbittorrent'
  | 'motrix'
  | '115sync'
  | 'aliyundrivesync'
  | 'micloudbackup';

export const STANDALONE_WORKBENCH_PLUGIN_IDS: readonly StandaloneWorkbenchPluginId[] = [
  'songloft',
  'nvr',
  'dockerctl',
  'pcbackup',
  'webdav',
  'qbittorrent',
  'motrix',
  '115sync',
  'aliyundrivesync',
  'micloudbackup',
] as const;

export function formatBackendUnavailableMessage(actionLabel: string): string {
  return `无法执行「${actionLabel}」：NAS 后端服务当前不可达或尚未就绪，请稍后重试。`;
}

// ============================================================================
// 1. AdaptivePicker Pure Logic (Category II Wheel & Category III Dual-Line)
// ============================================================================

export interface AdaptivePickerOption<T extends string = string> {
  value: T;
  label: string;
  description?: string;
  badge?: string;
  disabled?: boolean;
}

export function stepWheelIndex(optionsCount: number, currentIndex: number, delta: number): number {
  if (optionsCount <= 0) {
    return 0;
  }
  return Math.max(0, Math.min(optionsCount - 1, currentIndex + delta));
}

/** Find a selectable row starting at an inclusive index in the requested direction. */
export function findEnabledPickerIndex(
  options: readonly { disabled?: boolean }[], start: number, direction: 1 | -1,
): number {
  for (let i = start; i >= 0 && i < options.length; i += direction) {
    if (!options[i].disabled) return i;
  }
  return -1;
}

export function prefersReducedMotion(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return false;
  }
  try {
    return window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  } catch {
    return false;
  }
}

export interface ScrollTargetPositionInput {
  elementTop: number;
  containerTop: number;
  currentScrollTop: number;
  stickyHeaderHeight: number;
  gapPx?: number;
}

export function computeScrollTargetTop(input: ScrollTargetPositionInput): number {
  const elementTop = Number.isFinite(input.elementTop) ? input.elementTop : 0;
  const containerTop = Number.isFinite(input.containerTop) ? input.containerTop : 0;
  const currentScrollTop = Number.isFinite(input.currentScrollTop) ? input.currentScrollTop : 0;
  const stickyHeaderHeight =
    Number.isFinite(input.stickyHeaderHeight) && input.stickyHeaderHeight > 0
      ? input.stickyHeaderHeight
      : 0;
  const gapPx =
    typeof input.gapPx === 'number' && Number.isFinite(input.gapPx) && input.gapPx >= 0
      ? input.gapPx
      : 14;
  return Math.max(
    0,
    Math.round(currentScrollTop + (elementTop - containerTop) - stickyHeaderHeight - gapPx),
  );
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

export interface DesktopPopoverRect {
  left: number;
  top: number;
  right: number;
  bottom: number;
  width: number;
  height: number;
}

export interface DesktopPopoverBounds {
  left: number;
  top: number;
  right: number;
  bottom: number;
}

export interface DesktopPopoverContainer {
  left: number;
  top: number;
  right: number;
  bottom: number;
  scaleX?: number;
  scaleY?: number;
}

export interface DesktopPopoverLayoutOptions {
  minWidth?: number;
  preferredMaxHeight?: number;
  flipThreshold?: number;
  edgeGap?: number;
  triggerGap?: number;
  container?: DesktopPopoverContainer;
}

export interface DesktopPopoverLayout {
  offscreen: boolean;
  flipUpward: boolean;
  left: number;
  top: number | null;
  bottom: number | null;
  width: number;
  maxHeight: number;
}

/**
 * Computes clamped coordinates and vertical flip direction for portaled desktop picker
 * popovers inside a scroll container, modal backdrop, or host viewport.
 */
export function computeDesktopPopoverLayout(
  trigger: DesktopPopoverRect,
  clipBounds: DesktopPopoverBounds,
  placementBounds: DesktopPopoverBounds,
  options: DesktopPopoverLayoutOptions = {},
): DesktopPopoverLayout {
  const minWidth = options.minWidth ?? 240;
  const preferredMaxHeight = options.preferredMaxHeight ?? 290;
  const flipThreshold = options.flipThreshold ?? 240;
  const edgeGap = options.edgeGap ?? 8;
  const triggerGap = options.triggerGap ?? 6;
  const container = options.container;
  const scaleX = container?.scaleX && container.scaleX > 0 ? container.scaleX : 1;
  const scaleY = container?.scaleY && container.scaleY > 0 ? container.scaleY : 1;
  const originLeft = container?.left ?? 0;
  const originTop = container?.top ?? 0;
  const originBottom = container?.bottom ?? placementBounds.bottom;

  const offscreen =
    clipBounds.right <= clipBounds.left ||
    clipBounds.bottom <= clipBounds.top ||
    trigger.bottom <= clipBounds.top ||
    trigger.top >= clipBounds.bottom ||
    trigger.right <= clipBounds.left ||
    trigger.left >= clipBounds.right;

  const usableLeft = placementBounds.left + edgeGap;
  const usableRight = placementBounds.right - edgeGap;
  const maxAvailableWidth = Math.max(0, usableRight - usableLeft);
  const desiredWidth = Math.min(Math.max(trigger.width, minWidth), maxAvailableWidth);

  let viewportLeft = trigger.left;
  if (viewportLeft + desiredWidth > usableRight) {
    // Align to the trigger's right edge when near the right boundary so end-aligned triggers stay flush.
    const rightAligned = trigger.right - desiredWidth;
    viewportLeft = rightAligned >= usableLeft ? rightAligned : usableRight - desiredWidth;
  }
  viewportLeft = Math.max(usableLeft, Math.min(viewportLeft, usableRight - desiredWidth));

  const below = (placementBounds.bottom - trigger.bottom) / scaleY - edgeGap;
  const above = (trigger.top - placementBounds.top) / scaleY - edgeGap;
  const flipUpward = below < Math.min(preferredMaxHeight, flipThreshold) && above > below;
  const maxHeight = Math.max(
    0,
    Math.min(preferredMaxHeight, flipUpward ? above : below),
  );

  return {
    offscreen,
    flipUpward,
    left: (viewportLeft - originLeft) / scaleX,
    top: flipUpward ? null : (trigger.bottom - originTop) / scaleY + triggerGap,
    bottom: flipUpward ? (originBottom - trigger.top) / scaleY + triggerGap : null,
    width: desiredWidth / scaleX,
    maxHeight,
  };
}

export interface FixedContainerCandidateLike {
  getAttribute?: (name: string) => string | null;
}

/**
 * Resolves the DOM element acting as the positioning containing block for a portaled
 * desktop picker popover: the enclosing `.hg-modal-backdrop` when inside a modal, or
 * `.hg-app-shell[data-host-channel="desktop_micro_app"]` (which uses `contain: layout paint`).
 * Returns null for standard viewport-fixed hosts (`lan_browser`, `mobile_app_webview`).
 */
export function resolveDesktopPopoverFixedContainer(
  modalBackdrop: HTMLElement | null,
  portalTarget: Element | DocumentFragment | null,
): HTMLElement | null;
export function resolveDesktopPopoverFixedContainer<T extends FixedContainerCandidateLike>(
  modalBackdrop: T | null,
  portalTarget: T | DocumentFragment | null,
): T | null;
export function resolveDesktopPopoverFixedContainer(
  modalBackdrop: FixedContainerCandidateLike | null,
  portalTarget: FixedContainerCandidateLike | DocumentFragment | null,
): FixedContainerCandidateLike | null {
  if (modalBackdrop) {
    return modalBackdrop;
  }
  if (
    portalTarget &&
    'getAttribute' in portalTarget &&
    typeof portalTarget.getAttribute === 'function' &&
    portalTarget.getAttribute('data-host-channel') === 'desktop_micro_app'
  ) {
    return portalTarget;
  }
  return null;
}

export interface FixedElementBoxLike {
  getBoundingClientRect: () => DesktopPopoverRect;
  offsetWidth: number;
  offsetHeight: number;
  clientLeft: number;
  clientTop: number;
  clientWidth: number;
  clientHeight: number;
}

/**
 * Measures the padding-box viewport bounds and scale of a fixed positioning container
 * so portaled popovers align cleanly inside scaled or contained desktop shells.
 */
export function measureDesktopPopoverContainerCoords(
  fixedContainer: FixedElementBoxLike,
): Required<DesktopPopoverContainer> {
  const cb = fixedContainer.getBoundingClientRect();
  const scaleX = cb.width / fixedContainer.offsetWidth || 1;
  const scaleY = cb.height / fixedContainer.offsetHeight || 1;
  const left = cb.left + fixedContainer.clientLeft * scaleX;
  const top = cb.top + fixedContainer.clientTop * scaleY;
  return {
    left,
    top,
    right: left + fixedContainer.clientWidth * scaleX,
    bottom: top + fixedContainer.clientHeight * scaleY,
    scaleX,
    scaleY,
  };
}

export interface NumberStepBounds {
  min?: number;
  max?: number;
  step?: number;
}

function clampNumber(value: number, { min, max }: NumberStepBounds): number {
  let next = value;
  if (min !== undefined && next < min) next = min;
  if (max !== undefined && next > max) next = max;
  return next;
}

/** Decimal places of a finite number, including exponent forms such as `1e-7`. */
function fractionDigits(value: number): number {
  const [mantissa, exponent = '0'] = String(Math.abs(value)).split('e');
  return Math.max(0, (mantissa.split('.')[1] ?? '').length - Number(exponent));
}

/** Applies one `- / +` press of HyperGlassNumberInput, keeping the result inside bounds and on the step's precision. */
export function stepNumberInputValue(value: string, direction: 1 | -1, bounds: NumberStepBounds): string {
  const step = bounds.step && bounds.step > 0 ? bounds.step : 1;
  const current = Number(value);
  if (value.trim() === '' || !Number.isFinite(current)) {
    return String(clampNumber(bounds.min ?? 0, bounds));
  }
  const decimals = Math.min(10, Math.max(fractionDigits(step), fractionDigits(current)));
  const next = Number((current + direction * step).toFixed(decimals));
  return String(clampNumber(next, bounds));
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
  provider?: WebdavProvider;
  name: string;
  url: string;
  username: string;
  hasPassword?: boolean;
  directories: string[];
}

export type WebdavProvider = 'webdav' | 'openlist' | 'onedrive' | 'drive' | 'pikpak' | 'huaweidrive';

export const WEBDAV_SCHEDULE_OPTIONS: readonly AdaptivePickerOption<WebdavSchedule>[] = [
  { value: 'manual', label: '仅手动' },
  { value: '15m', label: '每 15 分钟' },
  { value: '1h', label: '每 1 小时' },
  { value: '6h', label: '每 6 小时' },
  { value: '24h', label: '每 24 小时' },
] as const;

export const EMPTY_NAS_DIRECTORIES: readonly string[] = [] as const;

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
  connections: readonly WebdavConnection[] = [],
): WebdavTaskFormState {
  const firstConn = connections[0];
  return {
    name: '',
    direction: 'upload',
    connectionId: firstConn ? firstConn.id : '',
    nasPath: '',
    remotePath: '',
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

export function extractWebdavUrlOrigin(rawUrl: string): string | null {
  const trimmed = (rawUrl ?? '').trim();
  if (!trimmed) {
    return null;
  }
  try {
    const parsed = new URL(trimmed);
    const scheme = parsed.protocol.replace(/:$/, '').toLowerCase();
    if (scheme !== 'http' && scheme !== 'https') {
      return null;
    }
    const host = parsed.hostname.replace(/^\[|\]$/g, '').toLowerCase().replace(/\.+$/, '');
    if (!host) {
      return null;
    }
    let port = scheme === 'https' ? 443 : 80;
    if (parsed.port) {
      const portNum = Number(parsed.port);
      if (!Number.isInteger(portNum) || portNum < 1 || portNum > 65535) {
        return null;
      }
      port = portNum;
    }
    return `${scheme}://${host}:${port}`;
  } catch {
    return null;
  }
}

export interface WebdavEditPasswordPolicy {
  originChanged: boolean;
  usernameChanged: boolean;
  requiresPasswordReentry: boolean;
  canKeepExistingPassword: boolean;
  hintText: string;
}

export function resolveWebdavEditPasswordPolicy(
  original: { url: string; username: string; hasPassword?: boolean } | null,
  draft: { url: string; username: string },
): WebdavEditPasswordPolicy {
  if (!original) {
    return {
      originChanged: false,
      usernameChanged: false,
      requiresPasswordReentry: false,
      canKeepExistingPassword: false,
      hintText: '如需认证请填写访问密码或应用专用口令，匿名节点可留空。',
    };
  }
  const oldOrigin = extractWebdavUrlOrigin(original.url);
  const newOrigin = extractWebdavUrlOrigin(draft.url);
  const originChanged = Boolean(oldOrigin && newOrigin && oldOrigin !== newOrigin);
  const usernameChanged = (original.username ?? '').trim() !== (draft.username ?? '').trim();
  const hadSecret = Boolean(original.hasPassword);
  const newUser = (draft.username ?? '').trim();
  const requiresPasswordReentry = originChanged
    ? Boolean(hadSecret || newUser)
    : usernameChanged
      ? Boolean(hadSecret)
      : false;
  const canKeepExistingPassword = !originChanged && !usernameChanged && hadSecret;

  let hintText = '当前连接未保存密码，如需认证请填写新密码，留空保持无密码。';
  if (requiresPasswordReentry) {
    hintText = '变更服务地址或用户名后须重新输入密码（禁止跨站点或跨账号复用已保存凭据）。';
  } else if (canKeepExistingPassword) {
    hintText = '留空保持当前已保存密码不变，填写则更新密码。';
  } else if (originChanged) {
    hintText = '当前连接未保存密码且未填写用户名，留空将保持无密码连接。';
  }

  return {
    originChanged,
    usernameChanged,
    requiresPasswordReentry,
    canKeepExistingPassword,
    hintText,
  };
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
  state: 'running' | 'exited' | 'restarting' | 'paused';
  statusText: string;
  ports: string;
  cpuPercent: number;
  memoryText: string;
  cpuLimitCores?: number;
  memoryLimitBytes?: number;
  restartPolicy: DockerRestartPolicy;
  protectedSystem?: boolean;
  composeProject?: string;
  managedByHub?: boolean;
  upgradeSupported?: boolean;
  upgradeDisabledReason?: string;
}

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

export interface DockerPendingContainerUpgradeItem {
  transactionId: string;
  containerName: string;
  originalImage: string;
  targetImage: string;
  backupContainerName: string;
  originalContainerId: string;
  newContainerId: string;
  wasRunning: boolean;
  stage: string;
  updatedAtMs: number;
  inspectUnknown?: boolean;
  backupExists: boolean;
  newContainerExists: boolean;
  newContainerState: string;
  canRollback: boolean;
  canFinalize: boolean;
  lastError: string;
}

export interface DockerContainerUpgradeConfirmPayload {
  containerId: string;
  containerName: string;
  targetImage: string;
  message: string;
  warning: string;
  volumeWarning: string;
  findings: DockerHostPrivilegeFinding[];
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

export type DockerHostPrivilegeChallengeKind = 'request' | 'revoke';

export const HOST_PRIVILEGE_REQUEST_COUNTDOWN_SEC = 3;
export const HOST_PRIVILEGE_REVOKE_COUNTDOWN_SEC = 1;
export const HOST_PRIVILEGE_PENDING_CALIBRATION_INTERVAL_MS = 30_000;
export const HOST_PRIVILEGE_PENDING_FOCUS_COOLDOWN_MS = 3_000;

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
  enabledVia: 'ssh_approve' | null;
  updatedAtMs: number;
  sshApproveCommand: string;
  sshRequestCommand: string;
  sshRevokeCommand: string;
}

export interface DockerHostPrivilegeChallenge {
  kind: DockerHostPrivilegeChallengeKind;
  challengeId: string;
  nonce: string;
  issuedAtMs: number;
  expiresAtMs: number;
  ttlSec: number;
  minDelaySec: number;
}

export interface DockerHostPrivilegeChallengeTriplet {
  challengeId: string;
  nonce: string;
  issuedAtMs: number;
}

export interface DockerHostPrivilegeFinding {
  category: string;
  title: string;
  summary: string;
  items: string[];
  highRisk: boolean;
}

export interface DockerHostPrivilegeConfirmPayload {
  actionKind:
    | 'compose_up'
    | 'compose_pull'
    | 'compose_engine_install'
    | 'container_create'
    | 'container_recreate';
  message: string;
  warning: string;
  findings: DockerHostPrivilegeFinding[];
  stackName?: string;
  containerName?: string;
  sourceMode?: 'official' | 'custom';
  url?: string;
  requestedSha256?: string;
  actualSha256?: string;
  digestTrustSource?: DockerComposeDigestTrustSource;
}

export function needsNewComposeDigestConfirmation(
  challenge: DockerHostPrivilegeConfirmPayload, confirmedSha: string | undefined,
): boolean {
  return challenge.actionKind === 'compose_engine_install' && challenge.sourceMode === 'custom' &&
    challenge.digestTrustSource === 'host_privileged_recorded_sha256' &&
    Boolean(confirmedSha && challenge.actualSha256 && confirmedSha !== challenge.actualSha256);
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

export interface DockerOverviewSnapshot {
  containers: DockerContainerItem[];
  images: DockerImageItem[];
  volumes: DockerVolumeItem[];
  networks: DockerNetworkItem[];
  composeStacks: DockerComposeStackItem[];
  unconfirmedComposeDeployments: DockerUnconfirmedComposeDeploymentItem[];
  pendingContainerUpgrades: DockerPendingContainerUpgradeItem[];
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
    enabledVia: state === 'ENABLED' && viaRaw === 'ssh_approve' ? 'ssh_approve' : null,
    updatedAtMs: Number.isFinite(updatedAtMs) ? updatedAtMs : 0,
    sshApproveCommand:
      typeof obj.sshApproveCommand === 'string' && obj.sshApproveCommand.trim()
        ? obj.sshApproveCommand
        : 'python3 /data/plugin/dockerctl/current/server.py host-privilege approve --code <CODE>',
    sshRequestCommand:
      typeof obj.sshRequestCommand === 'string' && obj.sshRequestCommand.trim()
        ? obj.sshRequestCommand
        : 'python3 /data/plugin/dockerctl/current/server.py host-privilege request',
    sshRevokeCommand:
      typeof obj.sshRevokeCommand === 'string' && obj.sshRevokeCommand.trim()
        ? obj.sshRevokeCommand
        : 'python3 /data/plugin/dockerctl/current/server.py host-privilege revoke',
  };
}

export function normalizeDockerHostPrivilegeChallenge(
  raw: unknown,
  expectedKind: DockerHostPrivilegeChallengeKind,
): DockerHostPrivilegeChallenge | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  const kindRaw = typeof obj.kind === 'string' ? obj.kind.trim() : '';
  if (kindRaw !== expectedKind) {
    return null;
  }
  const challengeId = typeof obj.challengeId === 'string' ? obj.challengeId.trim() : '';
  const nonce = typeof obj.nonce === 'string' ? obj.nonce.trim() : '';
  const issuedAtMs =
    typeof obj.issuedAtMs === 'number' && Number.isFinite(obj.issuedAtMs) ? obj.issuedAtMs : null;
  const expiresAtMs =
    typeof obj.expiresAtMs === 'number' && Number.isFinite(obj.expiresAtMs) ? obj.expiresAtMs : null;
  const ttlSec =
    typeof obj.ttlSec === 'number' && Number.isFinite(obj.ttlSec) ? obj.ttlSec : null;
  const minDelaySec =
    typeof obj.minDelaySec === 'number' && Number.isFinite(obj.minDelaySec)
      ? obj.minDelaySec
      : null;

  if (
    !challengeId ||
    !nonce ||
    issuedAtMs === null ||
    expiresAtMs === null ||
    expiresAtMs < issuedAtMs ||
    ttlSec === null ||
    ttlSec <= 0 ||
    minDelaySec === null ||
    minDelaySec < 0
  ) {
    return null;
  }

  return {
    kind: expectedKind,
    challengeId,
    nonce,
    issuedAtMs,
    expiresAtMs,
    ttlSec,
    minDelaySec,
  };
}

export function buildHostPrivilegeChallengeTriplet(
  challenge: DockerHostPrivilegeChallenge,
): DockerHostPrivilegeChallengeTriplet {
  return {
    challengeId: challenge.challengeId,
    nonce: challenge.nonce,
    issuedAtMs: challenge.issuedAtMs,
  };
}

export function isHostPrivilegeStateConflict(errorCode: string | null | undefined): boolean {
  return (
    errorCode === 'HOST_PRIVILEGE_ALREADY_PENDING' ||
    errorCode === 'HOST_PRIVILEGE_ALREADY_ENABLED' ||
    errorCode === 'HOST_PRIVILEGE_NOT_ENABLED' ||
    errorCode === 'HOST_PRIVILEGE_ENABLED_REQUIRES_REVOKE'
  );
}

export function isHostPrivilegeChallengeInvalidatedError(
  errorCode: string | null | undefined,
): boolean {
  return (
    errorCode === 'HOST_PRIVILEGE_CHALLENGE_INVALID' ||
    errorCode === 'HOST_PRIVILEGE_CHALLENGE_EXPIRED' ||
    isHostPrivilegeStateConflict(errorCode)
  );
}

export function computeChallengeRemainingSec(nowMs: number, targetMs: number): number {
  if (!Number.isFinite(nowMs) || !Number.isFinite(targetMs) || targetMs <= nowMs) {
    return 0;
  }
  return Math.max(0, Math.ceil((targetMs - nowMs) / 1000));
}

export function computeHostPrivilegePendingDeadlineMs(
  status: Pick<DockerHostPrivilegeStatus, 'state' | 'pendingRemainingSec'> | null | undefined,
  receivedAtMs: number,
): number | null {
  if (
    !status ||
    status.state !== 'PENDING' ||
    !Number.isFinite(receivedAtMs) ||
    !Number.isFinite(status.pendingRemainingSec) ||
    status.pendingRemainingSec <= 0
  ) {
    return null;
  }
  return receivedAtMs + Math.floor(status.pendingRemainingSec) * 1000;
}

export function computeHostPrivilegePendingRemainingSec(
  nowMs: number,
  deadlineMs: number | null,
): number {
  if (deadlineMs === null) {
    return 0;
  }
  return computeChallengeRemainingSec(nowMs, deadlineMs);
}

export function canSubmitHostPrivilegeRequest(params: {
  hasChallenge: boolean;
  invalidated: boolean;
  expired: boolean;
  countdownRemainingSec: number;
  checkboxChecked: boolean;
  confirmAcked: boolean;
  confirmSending: boolean;
  submitting: boolean;
}): boolean {
  return (
    params.hasChallenge &&
    !params.invalidated &&
    !params.expired &&
    params.countdownRemainingSec === 0 &&
    params.checkboxChecked &&
    params.confirmAcked &&
    !params.confirmSending &&
    !params.submitting
  );
}

export function canSubmitHostPrivilegeRevoke(params: {
  hasChallenge: boolean;
  invalidated: boolean;
  expired: boolean;
  countdownRemainingSec: number;
  submitting: boolean;
}): boolean {
  return (
    params.hasChallenge &&
    !params.invalidated &&
    !params.expired &&
    params.countdownRemainingSec === 0 &&
    !params.submitting
  );
}

function normalizeDockerFindingsList(rawFindings: unknown): DockerHostPrivilegeFinding[] {
  if (!Array.isArray(rawFindings)) {
    return [];
  }
  return rawFindings
    .filter((item): item is Record<string, unknown> => Boolean(item && typeof item === 'object'))
    .map((item) => ({
      category: String(item.category ?? 'host_privilege'),
      title: String(item.title ?? '宿主级高权限能力'),
      summary: String(item.summary ?? ''),
      items: Array.isArray(item.items) ? item.items.map((x) => String(x)) : [],
      highRisk: Boolean(item.highRisk),
    }));
}

export function parseHostPrivilegeConfirmPayload(
  raw: unknown,
  fallbackActionKind: DockerHostPrivilegeConfirmPayload['actionKind'],
): DockerHostPrivilegeConfirmPayload | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  if (obj.errorCode !== 'HOST_PRIVILEGE_CONFIRM_REQUIRED') {
    return null;
  }
  const actionKind: DockerHostPrivilegeConfirmPayload['actionKind'] =
    obj.actionKind === 'compose_engine_install' ||
    obj.actionKind === 'compose_up' ||
    obj.actionKind === 'compose_pull' ||
    obj.actionKind === 'container_create' ||
    obj.actionKind === 'container_recreate'
      ? obj.actionKind
      : fallbackActionKind;
  const findings = normalizeDockerFindingsList(obj.findings);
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
    containerName: typeof obj.containerName === 'string' ? obj.containerName : undefined,
    sourceMode: obj.sourceMode === 'official' || obj.sourceMode === 'custom' ? obj.sourceMode : undefined,
    url: typeof obj.url === 'string' ? obj.url : undefined,
    requestedSha256: typeof obj.requestedSha256 === 'string' ? obj.requestedSha256 : undefined,
    actualSha256: typeof obj.actualSha256 === 'string' ? obj.actualSha256 : undefined,
    digestTrustSource: trustSource ?? undefined,
  };
}

export function parseContainerUpgradeConfirmPayload(
  raw: unknown,
): DockerContainerUpgradeConfirmPayload | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  if (obj.errorCode !== 'UPGRADE_HIGH_RISK_CONFIRM_REQUIRED') {
    return null;
  }
  return {
    containerId: typeof obj.containerId === 'string' ? obj.containerId : '',
    containerName: typeof obj.containerName === 'string' ? obj.containerName : '',
    targetImage: typeof obj.targetImage === 'string' ? obj.targetImage : '',
    message:
      typeof obj.error === 'string' && obj.error.trim()
        ? obj.error
        : '检测到该容器启用了宿主级高权限能力，请核对风险并确认后继续升级。',
    warning:
      typeof obj.warning === 'string' && obj.warning.trim()
        ? obj.warning
        : '原地升级将沿用现有容器配置，不会修改已授予的高权限能力或敏感宿主机挂载。',
    volumeWarning:
      typeof obj.volumeWarning === 'string' && obj.volumeWarning.trim()
        ? obj.volumeWarning
        : '回滚仅恢复原容器与旧镜像，不会回滚新容器在启动期间对挂载卷写入的数据变更。',
    findings: normalizeDockerFindingsList(obj.findings),
  };
}

export function normalizeDockerPendingContainerUpgrades(
  raw: unknown,
): DockerPendingContainerUpgradeItem[] {
  if (!Array.isArray(raw)) {
    return [];
  }
  const out: DockerPendingContainerUpgradeItem[] = [];
  for (const item of raw) {
    if (!item || typeof item !== 'object') {
      continue;
    }
    const row = item as Record<string, unknown>;
    const transactionId = String(row.transactionId ?? '').trim();
    const containerName = String(row.containerName ?? '').trim();
    if (!transactionId || !containerName) {
      continue;
    }
    const updatedAtMs = Number(row.updatedAtMs ?? 0);
    out.push({
      transactionId,
      containerName,
      originalImage: String(row.originalImage ?? ''),
      targetImage: String(row.targetImage ?? ''),
      backupContainerName: String(row.backupContainerName ?? ''),
      originalContainerId: String(row.originalContainerId ?? ''),
      newContainerId: String(row.newContainerId ?? ''),
      wasRunning: Boolean(row.wasRunning),
      stage: String(row.stage ?? 'unknown'),
      updatedAtMs: Number.isFinite(updatedAtMs) ? updatedAtMs : 0,
      inspectUnknown: Boolean(row.inspectUnknown),
      backupExists: Boolean(row.backupExists),
      newContainerExists: Boolean(row.newContainerExists),
      newContainerState: String(row.newContainerState || 'unknown'),
      canRollback: Boolean(row.canRollback),
      canFinalize: Boolean(row.canFinalize),
      lastError: String(row.lastError ?? ''),
    });
  }
  return out;
}

export function resolveDockerContainerUpgradeEligibility(
  container: Pick<
    DockerContainerItem,
    'name' | 'protectedSystem' | 'composeProject' | 'managedByHub' | 'upgradeSupported' | 'upgradeDisabledReason'
  >,
): { supported: boolean; reason: string } {
  if (container.protectedSystem || isProtectedDockerContainer(container.name)) {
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

function normalizeDockerComposeStackItem(raw: Record<string, unknown>): DockerComposeStackItem {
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
      rawState === 'running' || rawState === 'restarting' || rawState === 'paused' ? rawState : 'exited';
    const rawPolicy = raw.restartPolicy;
    const restartPolicy: DockerRestartPolicy =
      rawPolicy === 'no' ||
      rawPolicy === 'always' ||
      rawPolicy === 'unless-stopped' ||
      rawPolicy === 'on-failure'
        ? rawPolicy
        : 'no';
    const rawCpu = Number(raw.cpuPercent ?? raw.cpu_percent ?? 0);
    const rawCpuLimit = Number(raw.cpuLimitCores ?? 0);
    const rawMemLimit = Number(raw.memoryLimitBytes ?? 0);
    const protectedSystem = Boolean(raw.protectedSystem) || isProtectedDockerContainer(name);
    const composeProject = typeof raw.composeProject === 'string' ? raw.composeProject.trim() : '';
    const managedByHub = Boolean(raw.managedByHub);
    const eligibility = resolveDockerContainerUpgradeEligibility({
      name,
      protectedSystem,
      composeProject,
      managedByHub,
      upgradeSupported: raw.upgradeSupported === undefined ? undefined : Boolean(raw.upgradeSupported),
      upgradeDisabledReason:
        typeof raw.upgradeDisabledReason === 'string' ? raw.upgradeDisabledReason : undefined,
    });
    return {
      id: String(raw.id ?? `c-${idx}`),
      name,
      image: String(raw.image ?? 'unknown:latest'),
      state,
      statusText: String(raw.statusText ?? raw.status ?? (state === 'running' ? '运行中' : '已停止')),
      ports: String(raw.ports ?? '-'),
      cpuPercent: Number.isFinite(rawCpu) ? rawCpu : 0,
      memoryText: String(raw.memoryText ?? raw.memory ?? '0 B'),
      cpuLimitCores: Number.isFinite(rawCpuLimit) && rawCpuLimit > 0 ? rawCpuLimit : 0,
      memoryLimitBytes: Number.isFinite(rawMemLimit) && rawMemLimit > 0 ? Math.floor(rawMemLimit) : 0,
      restartPolicy,
      protectedSystem,
      composeProject,
      managedByHub,
      upgradeSupported: eligibility.supported,
      upgradeDisabledReason: eligibility.reason,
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
        .map((raw) => normalizeDockerComposeStackItem(raw))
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
  const volumes = normalizeDockerVolumesPayload(obj.volumes);
  const networks = normalizeDockerNetworksPayload(obj.networks);
  const pendingContainerUpgrades = normalizeDockerPendingContainerUpgrades(
    obj.pendingContainerUpgrades,
  );
  const composeEngine = normalizeDockerComposeEnginePayload(obj.composeEngine);
  const hostPrivilege = normalizeDockerHostPrivilegePayload(obj.hostPrivilege);
  return {
    containers,
    images,
    volumes,
    networks,
    composeStacks,
    unconfirmedComposeDeployments,
    pendingContainerUpgrades,
    composeEngine,
    hostPrivilege,
  };
}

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
  liveSnapshotLoaded: boolean,
): DockerContainersEmptyStatePresentation {
  if (liveSnapshotLoaded) {
    return {
      state: 'verified_empty',
      testId: 'docker-live-verified-empty-containers',
      message: '已连接 Docker 守护进程 · 当前暂无容器实例（0 个容器）。',
    };
  }
  return {
    state: 'unverified_snapshot',
    testId: 'docker-live-empty-state',
    message: '尚未获取到 Docker 守护进程容器快照，请刷新重试或检查 Docker 服务状态。',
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
// 5. PC Backup Workbench Pure Logic (pcbackup, TLS-pinned Windows Companion)
// ============================================================================

export const PC_BACKUP_NON_DESTRUCTIVE_RECOVERY_NOTE =
  '单向非破坏增量备份：Windows 本机删文件、磁盘离线或撤销授权均不会删除 NAS 上已提交的历史备份。开启历史版本后，可在下方任务卡片中直接点击「浏览与恢复」查看历史版本与已删除文件并下载或恢复到 NAS 目录，也可通过小米 NAS 客户端或局域网 SMB 访问。';

export type PcBackupRetentionMode = 'off' | 'count' | 'days';

export interface PcBackupRetentionPolicy {
  mode: PcBackupRetentionMode;
  maxVersions: number;
  retentionDays: number;
}

export const DEFAULT_PCBACKUP_RETENTION_POLICY: PcBackupRetentionPolicy = {
  mode: 'off',
  maxVersions: 10,
  retentionDays: 30,
};

export const PCBACKUP_RETENTION_MODE_OPTIONS: readonly AdaptivePickerOption<PcBackupRetentionMode>[] = [
  { value: 'off', label: '关闭历史版本', description: '默认关闭；仅保留最新镜像，不额外归档修改前版本（停用时不会清理已有历史）' },
  { value: 'count', label: '按版本数量保留', description: '每个文件保留最近 N 个历史版本' },
  { value: 'days', label: '按保留天数保留', description: '自动保留最近 N 天内的所有历史版本' },
];

export function formatPcBackupRetentionLabel(policy?: PcBackupRetentionPolicy | null): string {
  if (!policy || policy.mode === 'off') {
    return '未开启历史版本';
  }
  if (policy.mode === 'count') {
    return `保留最近 ${Math.max(1, Math.round(policy.maxVersions || 10))} 个历史版本`;
  }
  return `保留 ${Math.max(1, Math.round(policy.retentionDays || 30))} 天内历史版本`;
}

export interface PcBackupBrowseEntry {
  name: string;
  relPath: string;
  kind: 'dir' | 'file';
  deleted: boolean;
  size: number;
  mtime: number;
  versionCount: number;
  latestVersionId?: string | null;
}

export interface PcBackupFileVersionItem {
  versionId: string;
  generation: number;
  archivedAt: number;
  size: number;
  sha256: string;
  reason: 'modified' | 'deleted' | 'pre_restore' | string;
  available: boolean;
}

export interface PcBackupFileVersionsResponse {
  ok?: boolean;
  jobId: string;
  relPath: string;
  current: {
    exists: boolean;
    size: number;
    mtime: number;
    sha256: string;
  };
  versions: PcBackupFileVersionItem[];
}

export interface PcBackupAuthorizedSource {
  sourceId: string;
  displayName: string;
  displayPath: string;
  available: boolean;
  revoked: boolean;
  updatedAt?: number;
}

export interface PcBackupDeviceItem {
  deviceId: string;
  deviceName: string;
  clientVersion: string;
  protocolVersion: number;
  createdAt: number;
  lastSeenAt: number;
  online: boolean;
  revoked: boolean;
  revokedAt?: number | null;
  authorizedSources: PcBackupAuthorizedSource[];
}

export interface PcBackupPendingCommand {
  id: string;
  type: 'trigger' | 'full_verify';
  requestedAt: number;
  status: 'dispatched' | 'running' | 'completed' | 'rejected';
}

export interface PcBackupReportIssue {
  path: string;
  kind: 'filtered' | 'skipped' | 'failed';
  reason: string;
}

export interface PcBackupReportSummary {
  backedUp: number;
  unchanged: number;
  filtered: number;
  skipped: number;
  failed: number;
  issues: PcBackupReportIssue[];
}

export interface PcBackupCompanionReleaseInfo {
  available: boolean;
  version: string;
  protocolVersion: number;
  arch: string;
  packaging: string;
  authenticodeSigned: boolean;
  signatureType: string;
  downloadUrl: string | null;
  sha256: string | null;
  filename: string | null;
}

export type PcBackupJobPhase =
  | 'queued'
  | 'scanning'
  | 'planning'
  | 'resuming'
  | 'transferring'
  | 'retrying'
  | 'confirming'
  | 'completed'
  | 'completed_with_warnings'
  | 'paused'
  | 'failed';

export interface PcBackupJobItem {
  id: string;
  deviceId?: string | null;
  sourceId?: string | null;
  sourceName?: string;
  pcName: string;
  sourcePath: string;
  nasTargetPath: string;
  schedule?: WebdavSchedule;
  scheduleLabel: string;
  retentionPolicy?: PcBackupRetentionPolicy | null;
  retentionLabel?: string;
  versionArchiveBytes?: number;
  versionArchiveBytesText?: string;
  versionArchiveCount?: number;
  addedFiles: number;
  modifiedFiles: number;
  unchangedFiles: number;
  transferredBytesText: string;
  percent: number;
  serverConfirmedCompleted: boolean;
  status: TaskProgressStatus;
  phase?: PcBackupJobPhase | string;
  localPaused?: boolean;
  pendingCommand?: PcBackupPendingCommand | null;
  reportSummary?: PcBackupReportSummary | null;
  runId?: string | null;
  deviceRevoked?: boolean;
  lastSyncAt: string;
}

export function getSelectableDevices(
  devices: readonly PcBackupDeviceItem[],
): PcBackupDeviceItem[] {
  return devices.filter((dev) => !dev.revoked);
}

export function getSelectableSourcesForDevice(
  device: PcBackupDeviceItem | null | undefined,
): PcBackupAuthorizedSource[] {
  if (!device || device.revoked || !Array.isArray(device.authorizedSources)) {
    return [];
  }
  return device.authorizedSources.filter((src) => !src.revoked);
}

function extractPcBackupCoreDeviceId(deviceId: string): string {
  const trimmed = deviceId.trim();
  const stripped = trimmed.replace(/^pc[-_]+/i, '');
  return stripped.length > 0 ? stripped : trimmed;
}

/**
 * Build a stable display-label map keyed by `deviceId`.
 * - Unique device names remain concise (`deviceName`).
 * - Duplicate device names receive a stable short identifier derived from
 *   `deviceId` (`deviceName (#xxxx)`), expanding suffix length only if needed
 *   to avoid collisions within the duplicate-name group.
 */
export function buildPcBackupDeviceDisplayLabels(
  devices: readonly Pick<PcBackupDeviceItem, 'deviceId' | 'deviceName'>[],
): Map<string, string> {
  const labels = new Map<string, string>();
  const groups = new Map<string, Array<Pick<PcBackupDeviceItem, 'deviceId' | 'deviceName'>>>();

  for (const dev of devices) {
    const key = dev.deviceName.trim();
    const list = groups.get(key);
    if (list) {
      list.push(dev);
    } else {
      groups.set(key, [dev]);
    }
  }

  for (const group of groups.values()) {
    if (group.length <= 1) {
      const only = group[0];
      if (only) {
        labels.set(only.deviceId, only.deviceName);
      }
      continue;
    }

    const cores = group.map((dev) => extractPcBackupCoreDeviceId(dev.deviceId));
    const maxCoreLen = cores.reduce((max, core) => Math.max(max, core.length), 0);
    let chosenTags: string[] | null = null;

    for (let len = 4; len <= Math.max(4, maxCoreLen); len += 2) {
      const candidateTags = cores.map((core) => core.slice(-len));
      if (new Set(candidateTags).size === group.length) {
        chosenTags = candidateTags;
        break;
      }
      if (len >= maxCoreLen) {
        break;
      }
    }

    if (!chosenTags) {
      chosenTags = group.map((dev) => dev.deviceId.trim());
    }

    group.forEach((dev, index) => {
      const tag = chosenTags[index] || dev.deviceId.trim();
      const baseName = dev.deviceName.trim() || dev.deviceName;
      labels.set(dev.deviceId, tag ? `${baseName} (#${tag})` : dev.deviceName);
    });
  }

  return labels;
}

export interface PcBackupJobPresentation {
  badgeLabel: string;
  badgeTone: 'primary' | 'success' | 'warning' | 'danger' | 'neutral';
  progress: TaskProgressPresentation;
}

export function resolvePcBackupJobPresentation(job: PcBackupJobItem): PcBackupJobPresentation {
  const phase = String(job.phase || job.status || 'queued');
  const progress = resolveTaskProgressPresentation(
    job.percent,
    job.serverConfirmedCompleted,
    phase === 'failed' ? 'error' : job.status,
  );

  if (job.deviceRevoked) {
    return {
      badgeLabel: '设备已吊销',
      badgeTone: 'danger',
      progress,
    };
  }
  if (job.localPaused) {
    return {
      badgeLabel: 'Windows 本机已暂停',
      badgeTone: 'warning',
      progress: {
        ...progress,
        tone: 'warning',
        statusText: `本机暂停 · ${progress.percent}%`,
      },
    };
  }
  if (job.status === 'paused' || phase === 'paused') {
    return {
      badgeLabel: 'NAS 端已暂停',
      badgeTone: 'warning',
      progress,
    };
  }
  if (job.status === 'error' || phase === 'failed') {
    return {
      badgeLabel: '同步异常',
      badgeTone: 'danger',
      progress: {
        ...progress,
        tone: 'danger',
      },
    };
  }
  if (phase === 'completed_with_warnings') {
    return {
      badgeLabel: '本轮结束，有文件未备份',
      badgeTone: 'warning',
      progress: { ...progress, tone: 'warning', statusText: '请查看跳过或失败的文件', isIndeterminateConfirm: false },
    };
  }
  if (job.serverConfirmedCompleted) {
    return {
      badgeLabel: '已完成',
      badgeTone: 'success',
      progress,
    };
  }
  const activePhaseLabels: Record<string, string> = {
    queued: '等待调度',
    scanning: '正在扫描本机目录',
    planning: '正在比对增量清单',
    resuming: '正在断点续传',
    transferring: '正在分块上传',
    retrying: '网络重连中',
    confirming: '正在校验并提交落盘',
  };
  return {
    badgeLabel: activePhaseLabels[phase] ?? '准备就绪',
    badgeTone: phase === 'queued' ? 'neutral' : 'primary',
    progress,
  };
}

export function buildDefaultLanHttpsNasUrl(
  locationHref?: string | null,
  lanTlsPort = 18443,
): string {
  const port = Number.isFinite(lanTlsPort) && lanTlsPort >= 1 && lanTlsPort <= 65535
    ? Math.trunc(lanTlsPort)
    : 18443;
  if (locationHref) {
    try {
      const parsed = new URL(locationHref);
      const rawHost = parsed.hostname.trim();
      if (rawHost && parsed.protocol !== 'file:') {
        const hostPart = rawHost.includes(':') && !rawHost.startsWith('[') ? `[${rawHost}]` : rawHost;
        return port === 443 ? `https://${hostPart}` : `https://${hostPart}:${port}`;
      }
    } catch {
      // ignore invalid locationHref
    }
  }
  return `https://nas.local:${port}`;
}

export function formatRemainingPairingSeconds(expiresAtSec: number, nowSec: number): string {
  const diff = Math.max(0, Math.floor(expiresAtSec - nowSec));
  const mins = Math.floor(diff / 60);
  const secs = diff % 60;
  return `${mins} 分 ${String(secs).padStart(2, '0')} 秒`;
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
  errorMessage?: string;
  percent: number;
  serverConfirmedCompleted: boolean;
  status: TaskProgressStatus | 'queued';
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
  errorReason: string | null;
  activityText: string;
  primaryToggleAction: 'pause' | 'resume' | null;
  primaryToggleLabel: '暂停' | '继续' | '重试' | null;
  sourceUri: string | null;
  canCopyLink: boolean;
}

const COMPACT_BYTE_FORMAT_OPTIONS: FormatByteSizeOptions = {
  units: ['B', 'KiB', 'MiB', 'GiB', 'TiB'],
  invalidFallback: '0 B',
  negativeHandling: 'clamp',
  roundInput: true,
  decimals: 1,
};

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
    task.status === 'queued' ? 'transferring' : task.status,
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
  } else if (task.status === 'queued') {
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
      downloadedText = formatByteSize(rawDlBytes, COMPACT_BYTE_FORMAT_OPTIONS);
    } else if (rawTotalBytes !== undefined && rawTotalBytes > 0 && progress.percent > 0) {
      downloadedText = formatByteSize(
        Math.round((progress.percent / 100) * rawTotalBytes),
        COMPACT_BYTE_FORMAT_OPTIONS,
      );
    } else {
      downloadedText = '0 B';
    }
  }
  const resolvedTotalText =
    totalText === '待解析' && rawTotalBytes !== undefined && rawTotalBytes > 0
      ? formatByteSize(rawTotalBytes, COMPACT_BYTE_FORMAT_OPTIONS)
      : totalText;

  const sizeProgressText = `${downloadedText} / ${resolvedTotalText}`;

  let errorReason: string | null = null;
  if (task.status === 'error') {
    const explicitErr = (task.errorMessage ?? '').trim();
    const fallbackEta = (task.etaText ?? '').trim();
    if (explicitErr) {
      errorReason = explicitErr;
    } else if (fallbackEta && !isRedundantActivitySegment(fallbackEta)) {
      errorReason = normalizeActivitySegment(fallbackEta);
    } else {
      errorReason = '下载引擎异常';
    }
  }

  const rawParts = [task.etaText ?? '', task.peersText ?? '']
    .flatMap((chunk) => chunk.split('·'))
    .map((s) => s.trim())
    .filter((s) => !isRedundantActivitySegment(s))
    .map((s) => normalizeActivitySegment(s))
    .filter((s) => !errorReason || s !== errorReason);
  const uniqueParts: string[] = [];
  for (const part of rawParts) {
    if (!uniqueParts.includes(part)) {
      uniqueParts.push(part);
    }
  }

  let primaryToggleAction: 'pause' | 'resume' | null = null;
  let primaryToggleLabel: '暂停' | '继续' | '重试' | null = null;
  if (task.serverConfirmedCompleted !== true) {
    if (task.status === 'error') {
      primaryToggleAction = 'resume';
      primaryToggleLabel = '重试';
    } else if (task.category === 'stopped' || task.status === 'paused') {
      primaryToggleAction = 'resume';
      primaryToggleLabel = '继续';
    } else {
      primaryToggleAction = 'pause';
      primaryToggleLabel = '暂停';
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
    errorReason,
    activityText: uniqueParts.join(' · '),
    primaryToggleAction,
    primaryToggleLabel,
    sourceUri,
    canCopyLink: Boolean(sourceUri),
  };
}

export const DOWNLOAD_TASK_POLL_INTERVAL_MS = 2800;

export function hasActiveDownloadTasks(tasks: readonly Pick<DownloadTaskItem, 'status'>[]): boolean {
  return tasks.some(
    (task) => task.status === 'transferring' || task.status === 'confirming' || task.status === 'queued',
  );
}

export const MAX_DOWNLOAD_BATCH_ITEMS = 50;
export const DOWNLOAD_URI_SUBMIT_CHUNK_SIZE = 3;
export const DOWNLOAD_TORRENT_SUBMIT_CHUNK_SIZE = 2;

export type DownloadTaskSortBy = 'default' | 'name' | 'progress' | 'size' | 'status';
export type DownloadTaskSortDirection = 'asc' | 'desc';
export type DownloadSpeedMode = 'default' | 'alternative' | 'unknown';
export type DownloadScheduledSpeedMode = 'default' | 'alternative';
export type DownloadSpeedScheduleSyncStatus = 'synced' | 'pending' | 'error';

export interface DownloadSpeedLimits {
  downloadLimitMib: number;
  uploadLimitMib: number;
}

export interface DownloadSpeedScheduleWindow {
  day: number;
  startHour: number;
  endHour: number;
}

export interface DownloadSpeedSchedule {
  enabled: boolean;
  altDownloadLimitMib: number;
  altUploadLimitMib: number;
  windows: DownloadSpeedScheduleWindow[];
}

export interface DownloadSpeedStatusSnapshot {
  downloadLimitMib: number;
  uploadLimitMib: number;
  speedSchedule: DownloadSpeedSchedule;
  activeSpeedMode: DownloadSpeedMode;
  effectiveSpeedLimits: DownloadSpeedLimits | null;
  scheduledSpeedMode: DownloadScheduledSpeedMode;
  scheduledSpeedLimits: DownloadSpeedLimits;
  speedScheduleSyncStatus: DownloadSpeedScheduleSyncStatus;
  speedScheduleError: string | null;
}

export interface DownloadSpeedStatusPayloadLike {
  speedLimits?: {
    downloadLimitMib?: number;
    uploadLimitMib?: number;
  };
  speedSchedule?: unknown;
  activeSpeedMode?: unknown;
  effectiveSpeedLimits?: {
    downloadLimitMib?: number;
    uploadLimitMib?: number;
  } | null;
  scheduledSpeedMode?: unknown;
  scheduledSpeedLimits?: {
    downloadLimitMib?: number;
    uploadLimitMib?: number;
  };
  speedScheduleSyncStatus?: unknown;
  speedScheduleError?: unknown;
}

export function createInitialDownloadSpeedStatus(
  defaultDownloadMib: number,
  defaultUploadMib: number,
): DownloadSpeedStatusSnapshot {
  const defaultLimits = {
    downloadLimitMib: defaultDownloadMib,
    uploadLimitMib: defaultUploadMib,
  };
  return {
    downloadLimitMib: defaultDownloadMib,
    uploadLimitMib: defaultUploadMib,
    speedSchedule: normalizeDownloadSpeedSchedule(null, defaultDownloadMib, defaultUploadMib),
    activeSpeedMode: 'default',
    effectiveSpeedLimits: { ...defaultLimits },
    scheduledSpeedMode: 'default',
    scheduledSpeedLimits: { ...defaultLimits },
    speedScheduleSyncStatus: 'synced',
    speedScheduleError: null,
  };
}

export function mergeDownloadSpeedStatusSnapshot(
  prev: DownloadSpeedStatusSnapshot,
  payload: DownloadSpeedStatusPayloadLike | null | undefined,
): DownloadSpeedStatusSnapshot {
  if (!payload || typeof payload !== 'object') {
    return prev;
  }
  const downloadLimitMib =
    typeof payload.speedLimits?.downloadLimitMib === 'number' && Number.isFinite(payload.speedLimits.downloadLimitMib)
      ? payload.speedLimits.downloadLimitMib
      : prev.downloadLimitMib;
  const uploadLimitMib =
    typeof payload.speedLimits?.uploadLimitMib === 'number' && Number.isFinite(payload.speedLimits.uploadLimitMib)
      ? payload.speedLimits.uploadLimitMib
      : prev.uploadLimitMib;
  const speedSchedule =
    payload.speedSchedule !== undefined
      ? normalizeDownloadSpeedSchedule(payload.speedSchedule, downloadLimitMib, uploadLimitMib)
      : prev.speedSchedule;
  const activeSpeedMode: DownloadSpeedMode =
    payload.activeSpeedMode === 'alternative' ||
    payload.activeSpeedMode === 'default' ||
    payload.activeSpeedMode === 'unknown'
      ? payload.activeSpeedMode
      : prev.activeSpeedMode;
  const fallbackEffective: DownloadSpeedLimits =
    activeSpeedMode === 'alternative' && speedSchedule.enabled
      ? {
          downloadLimitMib: speedSchedule.altDownloadLimitMib,
          uploadLimitMib: speedSchedule.altUploadLimitMib,
        }
      : { downloadLimitMib, uploadLimitMib };
  let effectiveSpeedLimits: DownloadSpeedLimits | null;
  if (payload.effectiveSpeedLimits === null || activeSpeedMode === 'unknown') {
    effectiveSpeedLimits = null;
  } else if (
    payload.effectiveSpeedLimits &&
    typeof payload.effectiveSpeedLimits === 'object'
  ) {
    effectiveSpeedLimits = {
      downloadLimitMib:
        typeof payload.effectiveSpeedLimits.downloadLimitMib === 'number' &&
        Number.isFinite(payload.effectiveSpeedLimits.downloadLimitMib)
          ? payload.effectiveSpeedLimits.downloadLimitMib
          : fallbackEffective.downloadLimitMib,
      uploadLimitMib:
        typeof payload.effectiveSpeedLimits.uploadLimitMib === 'number' &&
        Number.isFinite(payload.effectiveSpeedLimits.uploadLimitMib)
          ? payload.effectiveSpeedLimits.uploadLimitMib
          : fallbackEffective.uploadLimitMib,
    };
  } else if (
    payload.effectiveSpeedLimits === undefined &&
    prev.effectiveSpeedLimits === null &&
    payload.activeSpeedMode === undefined
  ) {
    effectiveSpeedLimits = null;
  } else {
    effectiveSpeedLimits = fallbackEffective;
  }
  const scheduledSpeedMode: DownloadScheduledSpeedMode =
    payload.scheduledSpeedMode === 'alternative' || payload.scheduledSpeedMode === 'default'
      ? payload.scheduledSpeedMode
      : activeSpeedMode === 'alternative'
        ? 'alternative'
        : 'default';
  const fallbackScheduled: DownloadSpeedLimits =
    effectiveSpeedLimits ??
    (scheduledSpeedMode === 'alternative' && speedSchedule.enabled
      ? {
          downloadLimitMib: speedSchedule.altDownloadLimitMib,
          uploadLimitMib: speedSchedule.altUploadLimitMib,
        }
      : { downloadLimitMib, uploadLimitMib });
  const scheduledSpeedLimits: DownloadSpeedLimits = {
    downloadLimitMib:
      typeof payload.scheduledSpeedLimits?.downloadLimitMib === 'number' &&
      Number.isFinite(payload.scheduledSpeedLimits.downloadLimitMib)
        ? payload.scheduledSpeedLimits.downloadLimitMib
        : fallbackScheduled.downloadLimitMib,
    uploadLimitMib:
      typeof payload.scheduledSpeedLimits?.uploadLimitMib === 'number' &&
      Number.isFinite(payload.scheduledSpeedLimits.uploadLimitMib)
        ? payload.scheduledSpeedLimits.uploadLimitMib
        : fallbackScheduled.uploadLimitMib,
  };
  const speedScheduleSyncStatus: DownloadSpeedScheduleSyncStatus =
    payload.speedScheduleSyncStatus === 'synced' ||
    payload.speedScheduleSyncStatus === 'pending' ||
    payload.speedScheduleSyncStatus === 'error'
      ? payload.speedScheduleSyncStatus
      : 'synced';
  const speedScheduleError =
    typeof payload.speedScheduleError === 'string' && payload.speedScheduleError.trim().length > 0
      ? payload.speedScheduleError.trim()
      : null;

  return {
    downloadLimitMib,
    uploadLimitMib,
    speedSchedule,
    activeSpeedMode,
    effectiveSpeedLimits,
    scheduledSpeedMode,
    scheduledSpeedLimits,
    speedScheduleSyncStatus,
    speedScheduleError,
  };
}

export function chunkDownloadBatch<T>(items: readonly T[], chunkSize: number): T[][] {
  const safeSize = Math.max(1, Math.trunc(Number.isFinite(chunkSize) ? chunkSize : 1));
  const chunks: T[][] = [];
  for (let i = 0; i < items.length; i += safeSize) {
    chunks.push(items.slice(i, i + safeSize));
  }
  return chunks;
}

export interface DownloadTransportResponseLike<T = unknown> {
  ok: boolean;
  status: number;
  data: T | null;
  error: string | null;
  timedOut?: boolean;
  networkError?: boolean;
}

export function isDownloadTransportUncertain(res: DownloadTransportResponseLike<unknown>): boolean {
  return !res.ok && (Boolean(res.timedOut) || Boolean(res.networkError) || res.status === 0 || res.status >= 502);
}

export interface DownloadBulkActionChunkPayload {
  ok?: boolean;
  succeededCount?: number;
  failedCount?: number;
  tasks?: DownloadTaskItem[];
}

export interface ExecuteBulkDownloadActionOptions {
  taskIds: readonly string[];
  chunkSize?: number;
  sendBatch: (
    chunkIds: string[],
  ) => Promise<DownloadTransportResponseLike<DownloadBulkActionChunkPayload>>;
  onChunkConfirmed?: (tasks: DownloadTaskItem[]) => void;
}

export interface ExecuteBulkDownloadActionResult {
  updatedTasks: DownloadTaskItem[];
  succeededCount: number;
  failedCount: number;
  unconfirmedCount: number;
  unsubmittedCount: number;
  firstError: string | null;
}

export async function executeBulkDownloadActionBatches(
  options: ExecuteBulkDownloadActionOptions,
): Promise<ExecuteBulkDownloadActionResult> {
  const chunks = chunkDownloadBatch(options.taskIds, options.chunkSize ?? MAX_DOWNLOAD_BATCH_ITEMS);
  const updatedTasks: DownloadTaskItem[] = [];
  let succeededCount = 0;
  let failedCount = 0;
  let unconfirmedCount = 0;
  let unsubmittedCount = 0;
  let firstError: string | null = null;

  for (let chunkIdx = 0; chunkIdx < chunks.length; chunkIdx += 1) {
    const chunk = chunks[chunkIdx];
    const res = await options.sendBatch(chunk);
    if (res.ok && res.data && res.data.ok === true) {
      const tasks = Array.isArray(res.data.tasks) ? res.data.tasks : [];
      if (tasks.length > 0) {
        updatedTasks.push(...tasks);
        options.onChunkConfirmed?.(tasks);
      }
      const chunkOk = typeof res.data.succeededCount === 'number' ? res.data.succeededCount : tasks.length;
      const chunkFail =
        typeof res.data.failedCount === 'number'
          ? res.data.failedCount
          : Math.max(0, chunk.length - chunkOk);
      succeededCount += chunkOk;
      failedCount += chunkFail;
      continue;
    }
    if (isDownloadTransportUncertain(res)) {
      unconfirmedCount += chunk.length;
      for (let restIdx = chunkIdx + 1; restIdx < chunks.length; restIdx += 1) {
        unsubmittedCount += chunks[restIdx].length;
      }
      if (!firstError) {
        firstError = res.error ?? '网络中断或请求超时，部分任务操作状态待核实';
      }
      break;
    }
    failedCount += chunk.length;
    if (!firstError) {
      firstError = res.error ?? '批量操作失败';
    }
  }

  return {
    updatedTasks,
    succeededCount,
    failedCount,
    unconfirmedCount,
    unsubmittedCount,
    firstError,
  };
}

export interface DownloadBatchItemResultLike {
  index?: number;
  sourceUri?: string;
  filename?: string;
  ok?: boolean;
  task?: DownloadTaskItem;
  error?: string;
  errorCode?: string;
}

export interface DownloadBatchCreatePayloadLike {
  ok?: boolean;
  createdCount?: number;
  failedCount?: number;
  tasks?: DownloadTaskItem[];
  results?: DownloadBatchItemResultLike[];
  error?: string;
}

export interface DownloadTorrentSubmissionItem<TFile = unknown> {
  id: string;
  name: string;
  file: TFile;
}

export interface ExecuteBatchDownloadSubmissionOptions<TFile = unknown> {
  uris: readonly string[];
  torrents: readonly DownloadTorrentSubmissionItem<TFile>[];
  uriChunkSize?: number;
  torrentChunkSize?: number;
  readTorrent: (item: DownloadTorrentSubmissionItem<TFile>) => Promise<string>;
  sendUriBatch: (
    chunkUris: string[],
  ) => Promise<DownloadTransportResponseLike<DownloadBatchCreatePayloadLike>>;
  sendTorrentBatch: (
    chunkTorrents: Array<{ filename: string; contentBase64: string }>,
  ) => Promise<DownloadTransportResponseLike<DownloadBatchCreatePayloadLike>>;
  onConfirmedTasks?: (tasks: DownloadTaskItem[]) => void;
  onRemainingState?: (state: { retryUris: string[]; retryTorrentIds: string[] }) => void;
}

export interface ExecuteBatchDownloadSubmissionResult {
  createdTasks: DownloadTaskItem[];
  retryUris: string[];
  unconfirmedUris: string[];
  retryTorrentIds: string[];
  unconfirmedTorrentIds: string[];
  unconfirmedLabels: string[];
  failedCount: number;
  unconfirmedCount: number;
  errorMessages: string[];
}

export async function executeBatchDownloadSubmission<TFile = unknown>(
  options: ExecuteBatchDownloadSubmissionOptions<TFile>,
): Promise<ExecuteBatchDownloadSubmissionResult> {
  const createdTasks: DownloadTaskItem[] = [];
  const confirmedUriIndices = new Set<number>();
  const unconfirmedUriIndices = new Set<number>();
  const confirmedTorrentIds = new Set<string>();
  const unconfirmedTorrentIds = new Set<string>();
  const unconfirmedLabels: string[] = [];
  const errorMessages: string[] = [];
  let failedCount = 0;
  let transportInterrupted = false;

  const computeRemaining = () => ({
    retryUris: options.uris.filter(
      (_, idx) => !confirmedUriIndices.has(idx) && !unconfirmedUriIndices.has(idx),
    ),
    retryTorrentIds: options.torrents
      .filter((item) => !confirmedTorrentIds.has(item.id) && !unconfirmedTorrentIds.has(item.id))
      .map((item) => item.id),
  });

  const emitRemaining = () => {
    options.onRemainingState?.(computeRemaining());
  };

  if (options.uris.length > 0) {
    const indexedUris = options.uris.map((uri, idx) => ({ idx, uri }));
    const uriChunks = chunkDownloadBatch(
      indexedUris,
      options.uriChunkSize ?? DOWNLOAD_URI_SUBMIT_CHUNK_SIZE,
    );
    for (const chunk of uriChunks) {
      const batchRes = await options.sendUriBatch(chunk.map((entry) => entry.uri));
      if (batchRes.ok && batchRes.data && batchRes.data.ok === true) {
        const chunkTasks = Array.isArray(batchRes.data.tasks) ? batchRes.data.tasks : [];
        if (chunkTasks.length > 0) {
          createdTasks.push(...chunkTasks);
          options.onConfirmedTasks?.(chunkTasks);
        }
        const results = Array.isArray(batchRes.data.results) ? batchRes.data.results : null;
        if (results && results.length > 0) {
          const handledIndices = new Set<number>();
          for (const item of results) {
            if (!item || typeof item.index !== 'number' || !chunk[item.index]) continue;
            handledIndices.add(item.index);
            if (item.ok === true) {
              confirmedUriIndices.add(chunk[item.index].idx);
            } else if (item.ok === false) {
              failedCount += 1;
              if (item.error) errorMessages.push(item.error);
            }
          }
          for (let i = 0; i < chunk.length; i += 1) {
            if (!handledIndices.has(i)) {
              failedCount += 1;
            }
          }
        } else {
          for (const entry of chunk) {
            confirmedUriIndices.add(entry.idx);
          }
        }
        emitRemaining();
        continue;
      }
      if (isDownloadTransportUncertain(batchRes)) {
        for (const entry of chunk) {
          unconfirmedUriIndices.add(entry.idx);
          unconfirmedLabels.push(entry.uri);
        }
        errorMessages.push(batchRes.error ?? '网络中断或请求超时，部分下载链接状态待核实');
        transportInterrupted = true;
        emitRemaining();
        break;
      }
      failedCount += chunk.length;
      errorMessages.push(batchRes.error ?? '批量添加下载链接失败。');
    }
  }

  if (!transportInterrupted && options.torrents.length > 0) {
    const readableTorrents: Array<{ id: string; filename: string; contentBase64: string }> = [];
    for (const item of options.torrents) {
      try {
        const contentBase64 = await options.readTorrent(item);
        readableTorrents.push({ id: item.id, filename: item.name, contentBase64 });
      } catch (err) {
        failedCount += 1;
        const reason = err instanceof Error && err.message ? err.message : '无法读取本地文件';
        errorMessages.push(`读取种子文件「${item.name}」失败：${reason}`);
      }
    }

    const torrentChunks = chunkDownloadBatch(
      readableTorrents,
      options.torrentChunkSize ?? DOWNLOAD_TORRENT_SUBMIT_CHUNK_SIZE,
    );
    for (const chunk of torrentChunks) {
      const torrentRes = await options.sendTorrentBatch(
        chunk.map((entry) => ({
          filename: entry.filename,
          contentBase64: entry.contentBase64,
        })),
      );
      if (torrentRes.ok && torrentRes.data && torrentRes.data.ok === true) {
        const chunkTasks = Array.isArray(torrentRes.data.tasks) ? torrentRes.data.tasks : [];
        if (chunkTasks.length > 0) {
          createdTasks.push(...chunkTasks);
          options.onConfirmedTasks?.(chunkTasks);
        }
        const results = Array.isArray(torrentRes.data.results) ? torrentRes.data.results : null;
        if (results && results.length > 0) {
          const handledIndices = new Set<number>();
          for (const item of results) {
            if (!item || typeof item.index !== 'number' || !chunk[item.index]) continue;
            handledIndices.add(item.index);
            if (item.ok === true) {
              confirmedTorrentIds.add(chunk[item.index].id);
            } else if (item.ok === false) {
              failedCount += 1;
              if (item.error) errorMessages.push(item.error);
            }
          }
          for (let i = 0; i < chunk.length; i += 1) {
            if (!handledIndices.has(i)) {
              failedCount += 1;
            }
          }
        } else {
          for (const entry of chunk) {
            confirmedTorrentIds.add(entry.id);
          }
        }
        emitRemaining();
        continue;
      }
      if (isDownloadTransportUncertain(torrentRes)) {
        for (const entry of chunk) {
          unconfirmedTorrentIds.add(entry.id);
          unconfirmedLabels.push(entry.filename);
        }
        errorMessages.push(torrentRes.error ?? '网络中断或请求超时，部分种子上传状态待核实');
        transportInterrupted = true;
        emitRemaining();
        break;
      }
      failedCount += chunk.length;
      errorMessages.push(torrentRes.error ?? '上传 .torrent 种子文件失败。');
    }
  }

  const finalRemaining = computeRemaining();
  return {
    createdTasks,
    retryUris: finalRemaining.retryUris,
    unconfirmedUris: options.uris.filter((_, idx) => unconfirmedUriIndices.has(idx)),
    retryTorrentIds: finalRemaining.retryTorrentIds,
    unconfirmedTorrentIds: options.torrents
      .filter((item) => unconfirmedTorrentIds.has(item.id))
      .map((item) => item.id),
    unconfirmedLabels,
    failedCount,
    unconfirmedCount: unconfirmedLabels.length,
    errorMessages,
  };
}

export interface UnconfirmedDownloadSubmitItem {
  kind: 'uri' | 'torrent';
  label: string;
  sourceUri?: string;
  savePath: string;
  existingTaskIds: readonly string[];
}

function normalizeDownloadPathForMatch(path: string | undefined): string {
  const trimmed = typeof path === 'string' ? path.trim() : '';
  if (!trimmed) return '';
  return trimmed.replace(/\/+$/, '') || '/';
}

export function mergeUnconfirmedDownloadItems(
  existing: readonly UnconfirmedDownloadSubmitItem[],
  incoming: readonly UnconfirmedDownloadSubmitItem[],
): UnconfirmedDownloadSubmitItem[] {
  if (incoming.length === 0) {
    return [...existing];
  }
  return [...existing, ...incoming];
}

export function recordConfirmedTaskIdsOnUnconfirmedItems(
  pendingItems: readonly UnconfirmedDownloadSubmitItem[],
  confirmedTaskIds: readonly string[],
): UnconfirmedDownloadSubmitItem[] {
  if (pendingItems.length === 0 || confirmedTaskIds.length === 0) {
    return [...pendingItems];
  }
  return pendingItems.map((item) => {
    const merged = new Set(item.existingTaskIds);
    for (const id of confirmedTaskIds) {
      if (id) merged.add(id);
    }
    return {
      ...item,
      existingTaskIds: [...merged],
    };
  });
}

export function reconcileUnconfirmedDownloadItemsAfterRefresh(
  pendingItems: readonly UnconfirmedDownloadSubmitItem[],
  refreshOk: boolean,
  refreshedTasks: readonly Pick<DownloadTaskItem, 'id' | 'sourceUri' | 'savePath'>[],
): UnconfirmedDownloadSubmitItem[] {
  if (!refreshOk || pendingItems.length === 0) {
    return [...pendingItems];
  }
  const consumedTaskIds = new Set<string>();
  const remaining: UnconfirmedDownloadSubmitItem[] = [];
  for (const item of pendingItems) {
    if (item.kind !== 'uri') {
      remaining.push(item);
      continue;
    }
    const itemUri = (item.sourceUri ?? item.label).trim();
    const expectedSavePath = normalizeDownloadPathForMatch(item.savePath);
    if (!itemUri || !expectedSavePath) {
      remaining.push(item);
      continue;
    }
    const excludedIds = new Set(item.existingTaskIds);
    const matchedTask = refreshedTasks.find((task) => {
      if (typeof task.id !== 'string' || !task.id.trim()) return false;
      if (consumedTaskIds.has(task.id) || excludedIds.has(task.id)) return false;
      if (typeof task.sourceUri !== 'string' || task.sourceUri.trim() !== itemUri) return false;
      return normalizeDownloadPathForMatch(task.savePath) === expectedSavePath;
    });
    if (matchedTask) {
      consumedTaskIds.add(matchedTask.id);
    } else {
      remaining.push(item);
    }
  }
  return recordConfirmedTaskIdsOnUnconfirmedItems(remaining, [...consumedTaskIds]);
}

export function computeSettledDownloadUris(
  prevRetryUris: readonly string[],
  nextRetryUris: readonly string[],
): string[] {
  const remainingCounts = new Map<string, number>();
  for (const uri of nextRetryUris) {
    remainingCounts.set(uri, (remainingCounts.get(uri) ?? 0) + 1);
  }
  const settled: string[] = [];
  for (const uri of prevRetryUris) {
    const count = remainingCounts.get(uri) ?? 0;
    if (count > 0) {
      remainingCounts.set(uri, count - 1);
    } else {
      settled.push(uri);
    }
  }
  return settled;
}

export function removeSettledDownloadUrisFromInput(
  currentInput: string,
  settledUris: readonly string[],
): string {
  if (settledUris.length === 0) {
    return currentInput;
  }
  const toRemove = new Map<string, number>();
  for (const uri of settledUris) {
    const trimmed = uri.trim();
    if (!trimmed) continue;
    toRemove.set(trimmed, (toRemove.get(trimmed) ?? 0) + 1);
  }
  const keptLines: string[] = [];
  for (const rawLine of currentInput.split(/\r?\n/)) {
    const trimmed = rawLine.trim();
    if (!trimmed) continue;
    const count = toRemove.get(trimmed) ?? 0;
    if (count > 0) {
      toRemove.set(trimmed, count - 1);
      continue;
    }
    keptLines.push(trimmed);
  }
  return keptLines.join('\n');
}

export const DOWNLOAD_SORT_OPTIONS: readonly AdaptivePickerOption<DownloadTaskSortBy>[] = [
  { value: 'default', label: '默认排序' },
  { value: 'name', label: '按名称' },
  { value: 'progress', label: '按进度' },
  { value: 'size', label: '按大小' },
  { value: 'status', label: '按状态' },
] as const;

export function filterDownloadTasks(
  tasks: readonly DownloadTaskItem[],
  filter: DownloadTaskFilter,
): DownloadTaskItem[] {
  if (filter === 'all') {
    return [...tasks];
  }
  return tasks.filter((task) => task.category === filter);
}

export function parseBatchDownloadUris(rawText: string): string[] {
  return String(rawText ?? '')
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line.length > 0);
}

export function parseDownloadSizeBytes(
  task: Pick<DownloadTaskItem, 'totalBytes' | 'sizeText'>,
): number {
  if (typeof task.totalBytes === 'number' && Number.isFinite(task.totalBytes) && task.totalBytes > 0) {
    return task.totalBytes;
  }
  const raw = String(task.sizeText ?? '').trim();
  const match = /^([0-9]+(?:\.[0-9]+)?)\s*(B|KiB|KB|MiB|MB|GiB|GB|TiB|TB)$/i.exec(raw);
  if (!match) {
    return 0;
  }
  const val = Number(match[1]);
  if (!Number.isFinite(val) || val < 0) {
    return 0;
  }
  const unit = match[2].toLowerCase();
  const mult: Record<string, number> = {
    b: 1,
    kb: 1000,
    kib: 1024,
    mb: 1000 ** 2,
    mib: 1024 ** 2,
    gb: 1000 ** 3,
    gib: 1024 ** 3,
    tb: 1000 ** 4,
    tib: 1024 ** 4,
  };
  return Math.round(val * (mult[unit] ?? 1));
}

export function searchDownloadTasks(
  tasks: readonly DownloadTaskItem[],
  query: string,
): DownloadTaskItem[] {
  const needle = String(query ?? '').trim().toLowerCase();
  if (!needle) {
    return [...tasks];
  }
  return tasks.filter((task) => {
    const name = String(task.name ?? '').toLowerCase();
    const uri = String(task.sourceUri ?? '').toLowerCase();
    const savePath = String(task.savePath ?? '').toLowerCase();
    return name.includes(needle) || uri.includes(needle) || savePath.includes(needle);
  });
}

const DOWNLOAD_STATUS_SORT_RANK: Record<string, number> = {
  transferring: 0,
  confirming: 1,
  queued: 2,
  paused: 3,
  error: 4,
  completed: 5,
};

export function sortDownloadTasks(
  tasks: readonly DownloadTaskItem[],
  sortBy: DownloadTaskSortBy,
  direction: DownloadTaskSortDirection = 'asc',
): DownloadTaskItem[] {
  if (sortBy === 'default') {
    return direction === 'desc' ? [...tasks].reverse() : [...tasks];
  }
  const factor = direction === 'desc' ? -1 : 1;
  return tasks
    .map((task, idx) => ({ task, idx }))
    .sort((a, b) => {
      let cmp = 0;
      if (sortBy === 'name') {
        cmp = String(a.task.name ?? '').localeCompare(String(b.task.name ?? ''), 'zh-CN', {
          numeric: true,
          sensitivity: 'base',
        });
      } else if (sortBy === 'progress') {
        const pa = a.task.serverConfirmedCompleted ? 100 : Math.max(0, Math.min(100, Number(a.task.percent) || 0));
        const pb = b.task.serverConfirmedCompleted ? 100 : Math.max(0, Math.min(100, Number(b.task.percent) || 0));
        cmp = pa - pb;
      } else if (sortBy === 'size') {
        cmp = parseDownloadSizeBytes(a.task) - parseDownloadSizeBytes(b.task);
      } else if (sortBy === 'status') {
        const ra = a.task.serverConfirmedCompleted ? 5 : (DOWNLOAD_STATUS_SORT_RANK[a.task.status] ?? 99);
        const rb = b.task.serverConfirmedCompleted ? 5 : (DOWNLOAD_STATUS_SORT_RANK[b.task.status] ?? 99);
        cmp = ra - rb;
      }
      if (cmp !== 0) {
        return cmp * factor;
      }
      return a.idx - b.idx;
    })
    .map((entry) => entry.task);
}

export function filterAndSortDownloadTasks(
  tasks: readonly DownloadTaskItem[],
  options: {
    filter: DownloadTaskFilter;
    searchQuery?: string;
    sortBy?: DownloadTaskSortBy;
    sortDirection?: DownloadTaskSortDirection;
  },
): DownloadTaskItem[] {
  const byCategory = filterDownloadTasks(tasks, options.filter);
  const bySearch = searchDownloadTasks(byCategory, options.searchQuery ?? '');
  return sortDownloadTasks(bySearch, options.sortBy ?? 'default', options.sortDirection ?? 'asc');
}

export function normalizeDownloadSpeedSchedule(
  raw: unknown,
  fallbackDownloadMib: number,
  fallbackUploadMib: number,
): DownloadSpeedSchedule {
  const defaultAltDl = Math.max(5, Math.min(500, Math.floor(fallbackDownloadMib / 2)));
  const defaultAltUl = Math.max(1, Math.min(200, Math.max(1, Math.floor(fallbackUploadMib / 2))));
  if (!raw || typeof raw !== 'object') {
    return {
      enabled: false,
      altDownloadLimitMib: defaultAltDl,
      altUploadLimitMib: defaultAltUl,
      windows: [],
    };
  }
  const obj = raw as Record<string, unknown>;
  const rawAltDl = typeof obj.altDownloadLimitMib === 'number' && Number.isFinite(obj.altDownloadLimitMib)
    ? Math.round(obj.altDownloadLimitMib)
    : defaultAltDl;
  const rawAltUl = typeof obj.altUploadLimitMib === 'number' && Number.isFinite(obj.altUploadLimitMib)
    ? Math.round(obj.altUploadLimitMib)
    : defaultAltUl;
  const windows: DownloadSpeedScheduleWindow[] = [];
  if (Array.isArray(obj.windows)) {
    for (const item of obj.windows) {
      if (!item || typeof item !== 'object') continue;
      const w = item as Record<string, unknown>;
      const day = typeof w.day === 'number' ? Math.trunc(w.day) : -1;
      const startHour = typeof w.startHour === 'number' ? Math.trunc(w.startHour) : -1;
      const endHour = typeof w.endHour === 'number' ? Math.trunc(w.endHour) : -1;
      if (day >= 0 && day <= 6 && startHour >= 0 && startHour <= 23 && endHour >= 1 && endHour <= 24 && startHour < endHour) {
        windows.push({ day, startHour, endHour });
      }
    }
  }
  return {
    enabled: Boolean(obj.enabled),
    altDownloadLimitMib: Math.max(5, Math.min(500, rawAltDl)),
    altUploadLimitMib: Math.max(1, Math.min(200, rawAltUl)),
    windows,
  };
}

export function scheduleWindowsToHourGrid(
  windows: readonly DownloadSpeedScheduleWindow[],
): boolean[][] {
  const grid = Array.from({ length: 7 }, () => Array<boolean>(24).fill(false));
  for (const w of windows) {
    if (w.day < 0 || w.day > 6) continue;
    const start = Math.max(0, Math.min(23, Math.trunc(w.startHour)));
    const end = Math.max(start, Math.min(24, Math.trunc(w.endHour)));
    for (let h = start; h < end; h += 1) {
      grid[w.day][h] = true;
    }
  }
  return grid;
}

export function hourGridToScheduleWindows(
  grid: readonly (readonly boolean[])[],
): DownloadSpeedScheduleWindow[] {
  const windows: DownloadSpeedScheduleWindow[] = [];
  for (let day = 0; day < 7; day += 1) {
    const row = grid[day] ?? [];
    let start: number | null = null;
    for (let h = 0; h <= 24; h += 1) {
      const active = h < 24 && Boolean(row[h]);
      if (active && start === null) {
        start = h;
      } else if (!active && start !== null) {
        windows.push({ day, startHour: start, endHour: h });
        start = null;
      }
    }
  }
  return windows;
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

export type CloudSyncDirection = 'upload' | 'download' | 'bidirectional';
export type CloudSyncConflictPolicy = 'conflict_copy' | 'prefer_local' | 'prefer_remote';
export type CloudSyncHistoryStatus = 'transferred' | 'skipped' | 'conflicted' | 'failed';

export interface CloudSyncTaskFilters {
  excludeGlobs: string[];
  excludeExtensions: string[];
  maxFileSizeBytes: number;
}

export interface CloudSyncHistoryEntry {
  id: string;
  timestamp: number;
  path: string;
  direction: CloudSyncDirection;
  status: CloudSyncHistoryStatus;
  bytes: number;
  reason?: string;
}

export interface CloudSyncTaskHistoryResponse {
  ok: boolean;
  taskId: string;
  entries: CloudSyncHistoryEntry[];
  page: number;
  pageSize: number;
  total: number;
  totalPages: number;
  hasMore: boolean;
  error?: string;
}

export function formatCloudSyncHistoryTimestamp(timestampSec: number): string {
  if (typeof timestampSec !== 'number' || !Number.isFinite(timestampSec) || timestampSec <= 0) {
    return '—';
  }
  const parsed = new Date(timestampSec * 1000);
  if (Number.isNaN(parsed.getTime())) {
    return '—';
  }
  return parsed.toLocaleString('zh-CN', { hour12: false });
}

export function normalizeCloudSyncTaskHistoryPayload(
  raw: unknown,
  fallbackPage = 1,
): CloudSyncTaskHistoryResponse | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  if (obj.ok !== true) {
    return null;
  }
  const rawEntries = Array.isArray(obj.entries) ? obj.entries : [];
  const entries: CloudSyncHistoryEntry[] = [];
  for (const item of rawEntries) {
    if (!item || typeof item !== 'object') continue;
    const rec = item as Record<string, unknown>;
    const rawDir = String(rec.direction ?? 'upload');
    const direction: CloudSyncDirection =
      rawDir === 'download' || rawDir === 'bidirectional' ? rawDir : 'upload';
    const rawStatus = String(rec.status ?? 'transferred');
    const status: CloudSyncHistoryStatus =
      rawStatus === 'skipped' || rawStatus === 'conflicted' || rawStatus === 'failed'
        ? rawStatus
        : 'transferred';
    const ts = typeof rec.timestamp === 'number' && Number.isFinite(rec.timestamp) ? rec.timestamp : 0;
    const bytes = typeof rec.bytes === 'number' && Number.isFinite(rec.bytes) && rec.bytes >= 0 ? rec.bytes : 0;
    const entry: CloudSyncHistoryEntry = {
      id: typeof rec.id === 'string' ? rec.id : '',
      timestamp: ts,
      path: typeof rec.path === 'string' ? rec.path : '',
      direction,
      status,
      bytes,
    };
    if (typeof rec.reason === 'string' && rec.reason) {
      entry.reason = rec.reason;
    }
    entries.push(entry);
  }
  const pageSize =
    typeof obj.pageSize === 'number' && Number.isFinite(obj.pageSize) && obj.pageSize >= 1
      ? Math.floor(obj.pageSize)
      : 20;
  const page =
    typeof obj.page === 'number' && Number.isFinite(obj.page) && obj.page >= 1
      ? Math.floor(obj.page)
      : Math.max(1, Math.floor(fallbackPage));
  const total =
    typeof obj.total === 'number' && Number.isFinite(obj.total) && obj.total >= 0
      ? Math.floor(obj.total)
      : entries.length;
  const totalPages =
    typeof obj.totalPages === 'number' && Number.isFinite(obj.totalPages) && obj.totalPages >= 1
      ? Math.floor(obj.totalPages)
      : Math.max(1, Math.ceil(total / pageSize));
  const hasMore =
    typeof obj.hasMore === 'boolean' ? obj.hasMore : page < totalPages;
  return {
    ok: true,
    taskId: typeof obj.taskId === 'string' ? obj.taskId : '',
    entries,
    page,
    pageSize,
    total,
    totalPages,
    hasMore,
  };
}

export const CLOUD_SYNC_CONFLICT_POLICY_OPTIONS: readonly AdaptivePickerOption<CloudSyncConflictPolicy>[] = [
  {
    value: 'conflict_copy',
    label: '保留双方版本（最新覆盖，旧版生成冲突副本）',
    description: '两边均修改时自动保留最新版本，另一侧另存为带时间戳的冲突副本',
  },
  {
    value: 'prefer_local',
    label: '本地优先（云端版本另存冲突副本）',
    description: 'NAS 版本保留原路径，云端冲突版本另存为冲突副本',
  },
  {
    value: 'prefer_remote',
    label: '云端优先（本地版本另存冲突副本）',
    description: '云端版本保留原路径，本地冲突版本另存为冲突副本',
  },
] as const;

export function parseCloudSyncRuleList(raw: string): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const part of raw.split(/[\r\n,，]+/)) {
    const trimmed = part.trim();
    if (!trimmed || seen.has(trimmed)) continue;
    seen.add(trimmed);
    out.push(trimmed);
  }
  return out;
}

export function normalizeCloudSyncExtensions(raw: string): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const item of parseCloudSyncRuleList(raw)) {
    const cleaned = item.replace(/^\*+/, '').toLowerCase();
    const withDot = cleaned.startsWith('.') ? cleaned : `.${cleaned}`;
    if (withDot.length < 2 || seen.has(withDot)) continue;
    seen.add(withDot);
    out.push(withDot);
  }
  return out;
}

export function formatCloudSyncBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) {
    return '0 B';
  }
  if (bytes < 1024) {
    return `${Math.round(bytes)} B`;
  }
  if (bytes < 1024 * 1024) {
    return `${(bytes / 1024).toFixed(1)} KB`;
  }
  if (bytes < 1024 * 1024 * 1024) {
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export function formatCloudSyncTaskRuleSummary(task: CloudSyncTask): string[] {
  const chips: string[] = [];
  if (task.direction === 'bidirectional') {
    const policyLabel =
      task.conflictPolicy === 'prefer_local'
        ? '双向 · 本地优先'
        : task.conflictPolicy === 'prefer_remote'
          ? '双向 · 云端优先'
          : '双向 · 保留冲突副本';
    chips.push(policyLabel);
  }
  const filters = task.filters;
  if (filters) {
    const ruleCount = (filters.excludeGlobs?.length ?? 0) + (filters.excludeExtensions?.length ?? 0);
    if (ruleCount > 0) {
      chips.push(`排除 ${ruleCount} 项`);
    }
    if (typeof filters.maxFileSizeBytes === 'number' && filters.maxFileSizeBytes > 0) {
      chips.push(`单文件 ≤ ${formatCloudSyncBytes(filters.maxFileSizeBytes)}`);
    }
  }
  const up = typeof task.uploadLimitKbps === 'number' && task.uploadLimitKbps > 0 ? task.uploadLimitKbps : 0;
  const down = typeof task.downloadLimitKbps === 'number' && task.downloadLimitKbps > 0 ? task.downloadLimitKbps : 0;
  if (up > 0 && down > 0) {
    chips.push(`限速 ↑${up} / ↓${down} KB/s`);
  } else if (up > 0) {
    chips.push(`上传限速 ${up} KB/s`);
  } else if (down > 0) {
    chips.push(`下载限速 ${down} KB/s`);
  }
  return chips;
}

export interface CloudSyncTask {
  id: string;
  accountId: string;
  name: string;
  direction: CloudSyncDirection;
  nasPath: string;
  cloudPath: string;
  schedule: WebdavSchedule;
  percent: number;
  serverConfirmedCompleted: boolean;
  status: TaskProgressStatus;
  lastRunText: string;
  filters?: CloudSyncTaskFilters;
  uploadLimitKbps?: number;
  downloadLimitKbps?: number;
  conflictPolicy?: CloudSyncConflictPolicy;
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
): CloudSyncState {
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
    | 'cleanup_completed'
    | 'logout_completed'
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
    reconciliationStatus?: CloudLogoutReconciliationStatus;
    serverConfirmedLoggedOut?: boolean;
  } = {},
): CloudLogoutRecoveryExecutionResult {
  const providerMeta = CLOUD_SYNC_PROVIDERS[state.providerId];

  if (actionType === 'refresh_status') {
    const effectiveStatus: CloudLogoutReconciliationStatus =
      options.reconciliationStatus ??
      (options.serverConfirmedLoggedOut === true ? 'confirmed_logged_out' : 'unavailable');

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
        notice: `${providerMeta.providerName}账号状态查询接口不可达，尚未核实服务端是否已完成退出；已保留当前状态与本地任务记录，请稍后重试。`,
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
      notice: `已向服务端完成状态对账：确认${providerMeta.providerName}账号仍保持已连接，本地任务与断点完整保留。`,
      outcome: 'reconciled_still_connected',
    };
  }

  if (actionType === 'continue_cleanup') {
    if (options.serverConfirmedLoggedOut !== true) {
      return {
        state: {
          ...state,
          logoutBusy: false,
          logoutFailure: 'cleanup_incomplete',
        },
        notice: '后端清理接口尚未确认残留分片清理完成，已保持原账号状态供继续重试。',
        outcome: 'blocked_backend_unconfirmed',
      };
    }

    return {
      state: executeCloudLogoutSuccess({
        ...state,
        logoutWipeLocalData: true,
      }),
      notice: `已清理此账号的残留缓存与未完成分片，并完成${providerMeta.providerName}账号退出。`,
      outcome: 'cleanup_completed',
    };
  }

  // actionType === 'retry_logout' (from pause_failed)
  if (options.serverConfirmedLoggedOut !== true) {
    return {
      state: {
        ...state,
        logoutBusy: false,
        logoutFailure: 'pause_failed',
      },
      notice: '后端暂停任务并保存断点接口尚未就绪，账号仍保持已连接状态。',
      outcome: 'blocked_backend_unconfirmed',
    };
  }

  return {
    state: executeCloudLogoutSuccess({
      ...state,
      logoutWipeLocalData: false,
    }),
    notice: `已暂停同步任务并保存断点进度，${providerMeta.providerName}账号已完成退出。`,
    outcome: 'logout_completed',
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

export const MAX_SUBFOLDER_NAME_CHARS = 120;
export const MAX_SUBFOLDER_NAME_UTF8_BYTES = 255;

const RESERVED_INTERNAL_DIR_NAMES = new Set([
  '.xiaomi-pcbackup-staging',
  '.xiaomi-plugin-hub-staging',
]);

const WINDOWS_RESERVED_DEVICE_NAMES = new Set([
  'CON',
  'PRN',
  'AUX',
  'NUL',
  ...Array.from({ length: 10 }, (_, idx) => `COM${idx}`),
  ...Array.from({ length: 10 }, (_, idx) => `LPT${idx}`),
  'COM¹',
  'COM²',
  'COM³',
  'LPT¹',
  'LPT²',
  'LPT³',
]);

const WINDOWS_FORBIDDEN_NAME_CHARS_RE = /[<>:"|?*]/;
const FORBIDDEN_CONTROL_OR_INVISIBLE_NAME_RE =
  // eslint-disable-next-line no-control-regex -- reject ASCII control and invisible characters in names
  /[\x00-\x1f\x7f-\x9f\u00ad\u061c\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]/;
const SUBFOLDER_UTF8_ENCODER = new TextEncoder();

export interface CreateSubfolderValidationResult {
  valid: boolean;
  nextPath: string | null;
  error: string | null;
  isLiveError: boolean;
  code?: 'INVALID_SUBFOLDER_NAME' | 'RESERVED_INTERNAL_DIR_DENIED' | 'SUBFOLDER_CASE_CONFLICT';
}

export function validateCreateSubfolderInput(
  currentPath: string,
  customSubfolder: string,
  existingSiblings?: readonly string[],
): CreateSubfolderValidationResult {
  if (customSubfolder === '') {
    return { valid: false, nextPath: null, error: null, isLiveError: false };
  }
  if (!customSubfolder.trim()) {
    return {
      valid: false,
      nextPath: null,
      error: '子目录名称不能为空或仅包含空白字符',
      isLiveError: true,
      code: 'INVALID_SUBFOLDER_NAME',
    };
  }
  if (!currentPath || !currentPath.trim()) {
    return {
      valid: false,
      nextPath: null,
      error: '请先选择父级目录后再新建子目录',
      isLiveError: false,
      code: 'INVALID_SUBFOLDER_NAME',
    };
  }
  if (RESERVED_INTERNAL_DIR_NAMES.has(customSubfolder)) {
    return {
      valid: false,
      nextPath: null,
      error: '禁止创建受保护的插件内部暂存目录',
      isLiveError: true,
      code: 'RESERVED_INTERNAL_DIR_DENIED',
    };
  }
  if (customSubfolder.includes('/') || customSubfolder.includes('\\')) {
    return {
      valid: false,
      nextPath: null,
      error: '子目录名称不能包含路径分隔符（/ 或 \\）',
      isLiveError: true,
      code: 'INVALID_SUBFOLDER_NAME',
    };
  }
  if (FORBIDDEN_CONTROL_OR_INVISIBLE_NAME_RE.test(customSubfolder)) {
    return {
      valid: false,
      nextPath: null,
      error: '子目录名称不能包含控制字符或不可见特殊字符',
      isLiveError: true,
      code: 'INVALID_SUBFOLDER_NAME',
    };
  }
  if (WINDOWS_FORBIDDEN_NAME_CHARS_RE.test(customSubfolder)) {
    return {
      valid: false,
      nextPath: null,
      error: '子目录名称不能包含 Windows 非法字符（< > : " | ? *）',
      isLiveError: true,
      code: 'INVALID_SUBFOLDER_NAME',
    };
  }
  if (customSubfolder === '.' || customSubfolder === '..') {
    return {
      valid: false,
      nextPath: null,
      error: '子目录名称不能为 . 或 ..',
      isLiveError: true,
      code: 'INVALID_SUBFOLDER_NAME',
    };
  }
  if (customSubfolder.startsWith('.')) {
    return {
      valid: false,
      nextPath: null,
      error: '子目录名称不能以点号（.）开头创建隐藏目录',
      isLiveError: true,
      code: 'INVALID_SUBFOLDER_NAME',
    };
  }
  if (/^\s/.test(customSubfolder)) {
    return {
      valid: false,
      nextPath: null,
      error: '子目录名称不能以空格开头',
      isLiveError: true,
      code: 'INVALID_SUBFOLDER_NAME',
    };
  }
  if (
    Array.from(customSubfolder).length > MAX_SUBFOLDER_NAME_CHARS ||
    SUBFOLDER_UTF8_ENCODER.encode(customSubfolder).length > MAX_SUBFOLDER_NAME_UTF8_BYTES
  ) {
    return {
      valid: false,
      nextPath: null,
      error: '子目录名称过长（最多 120 个字符且 UTF-8 不超过 255 字节）',
      isLiveError: true,
      code: 'INVALID_SUBFOLDER_NAME',
    };
  }
  const dotIdx = customSubfolder.indexOf('.');
  const rawStem = dotIdx === -1 ? customSubfolder : customSubfolder.slice(0, dotIdx);
  if (WINDOWS_RESERVED_DEVICE_NAMES.has(rawStem.trimEnd().toUpperCase())) {
    return {
      valid: false,
      nextPath: null,
      error: '子目录名称不能使用 Windows 系统保留设备名（如 CON、PRN、AUX、NUL、COM1–COM9、LPT1–LPT9）',
      isLiveError: dotIdx !== -1,
      code: 'INVALID_SUBFOLDER_NAME',
    };
  }
  if (/[\s.]$/.test(customSubfolder)) {
    return {
      valid: false,
      nextPath: null,
      error: '子目录名称不能以空格或点号（.）结尾',
      isLiveError: false,
      code: 'INVALID_SUBFOLDER_NAME',
    };
  }
  if (
    existingSiblings &&
    existingSiblings.length > 0 &&
    !existingSiblings.includes(customSubfolder)
  ) {
    const lowered = customSubfolder.toLowerCase();
    const conflict = existingSiblings.find((sib) => sib.toLowerCase() === lowered);
    if (conflict !== undefined) {
      return {
        valid: false,
        nextPath: null,
        error: `当前目录下已存在仅大小写不同的同名子目录「${conflict}」，为兼容 Windows/SMB 已拒绝创建`,
        isLiveError: false,
        code: 'SUBFOLDER_CASE_CONFLICT',
      };
    }
  }
  const base = currentPath.replace(/\/+$/, '') || '';
  return {
    valid: true,
    nextPath: `${base}/${customSubfolder}`,
    error: null,
    isLiveError: false,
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

export interface DownloadIdleIoHardeningStatus {
  profileVersion: string;
  applied: boolean;
  needsRedeploy: boolean;
  configSynced: boolean;
  containerHardened: boolean;
  summary: string;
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
  idleIoHardening: DownloadIdleIoHardeningStatus;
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
  const rawIdle =
    eng.idleIoHardening && typeof eng.idleIoHardening === 'object'
      ? (eng.idleIoHardening as Record<string, unknown>)
      : {};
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
      idleIoHardening: {
        profileVersion: String(rawIdle.profileVersion ?? 'v1'),
        applied: Boolean(rawIdle.applied),
        needsRedeploy: Boolean(rawIdle.needsRedeploy),
        configSynced: Boolean(rawIdle.configSynced),
        containerHardened: Boolean(rawIdle.containerHardened),
        summary: String(rawIdle.summary ?? ''),
      },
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

export interface DownloadDeleteModalModel {
  isCompleted: boolean;
  title: string;
  description: string;
  checkboxLabel: string;
  checkboxHint: string;
  defaultDeleteWithFiles: boolean;
  confirmLabel: string;
}

export function resolveDownloadDeleteModalModel(
  task: Pick<DownloadTaskItem, 'name' | 'status' | 'serverConfirmedCompleted'>,
): DownloadDeleteModalModel {
  const isCompleted = Boolean(task.serverConfirmedCompleted) || task.status === 'completed';
  if (!isCompleted) {
    return {
      isCompleted: false,
      title: '删除下载任务',
      description: `将从下载引擎和任务队列移除「${task.name}」。`,
      checkboxLabel: '同时删除未完成的临时文件',
      checkboxHint: '仅清理当前任务产生的未完成文件与临时分片，不会影响原有文件或其他活动任务。',
      defaultDeleteWithFiles: true,
      confirmLabel: '确认删除',
    };
  }
  return {
    isCompleted: true,
    title: '删除下载记录',
    description: `将从任务列表移除「${task.name}」。`,
    checkboxLabel: '同时删除已下载的文件',
    checkboxHint: '勾选后将一并删除本次任务校验记录中的已下载文件，不会影响原有文件或其他活动任务。',
    defaultDeleteWithFiles: false,
    confirmLabel: '确认删除',
  };
}

export function formatDownloadDeleteNotice(
  task: Pick<DownloadTaskItem, 'name' | 'status' | 'serverConfirmedCompleted'>,
  options: {
    deleteWithFiles: boolean;
    deferredEngineCancel?: boolean;
    deferredFileCleanup?: boolean;
    fileCleanupSkipped?: boolean;
    unverifiedFilesKept?: number;
  },
): string {
  const isCompleted = Boolean(task.serverConfirmedCompleted) || task.status === 'completed';
  if (!options.deleteWithFiles) {
    return isCompleted
      ? `已从任务列表移除「${task.name}」（保留已下载文件）。`
      : `已从下载队列移除「${task.name}」（保留未完成的临时文件）。`;
  }
  if (options.fileCleanupSkipped) {
    return `已从任务列表移除「${task.name}」。本次未清理文件。`;
  }
  if (options.deferredFileCleanup || options.deferredEngineCancel) {
    const files = isCompleted ? '已下载文件' : '临时文件';
    return `已从任务列表移除「${task.name}」。后台将尝试清理可确认属于该任务的${files}。`;
  }
  if (options.unverifiedFilesKept && options.unverifiedFilesKept > 0) {
    return `已移除「${task.name}」。有 ${options.unverifiedFilesKept} 个文件无法核实，已保留。`;
  }
  return isCompleted
    ? `已移除「${task.name}」并删除已下载文件。`
    : `已移除「${task.name}」并清理未完成的临时文件。`;
}

export interface DownloadOrphanTaskItem {
  engineTaskId: string;
  name: string;
  status: string;
  type: string;
  totalBytes: number;
  downloadedBytes: number;
  downloadSpeed: number;
  infoHash: string;
}

export function normalizeDownloadOrphanTasks(raw: unknown): DownloadOrphanTaskItem[] {
  if (!Array.isArray(raw)) {
    return [];
  }
  const items: DownloadOrphanTaskItem[] = [];
  for (const row of raw) {
    if (!row || typeof row !== 'object') {
      continue;
    }
    const r = row as Record<string, unknown>;
    const engineTaskId = typeof r.engineTaskId === 'string' ? r.engineTaskId.trim() : '';
    if (!engineTaskId) {
      continue;
    }
    const rawName = typeof r.name === 'string' ? r.name.trim() : '';
    items.push({
      engineTaskId,
      name: rawName || engineTaskId,
      status: typeof r.status === 'string' && r.status.trim() ? r.status.trim() : 'unknown',
      type: typeof r.type === 'string' ? r.type.trim() : '',
      totalBytes: Number.isFinite(Number(r.totalBytes)) ? Math.max(0, Number(r.totalBytes)) : 0,
      downloadedBytes: Number.isFinite(Number(r.downloadedBytes))
        ? Math.max(0, Number(r.downloadedBytes))
        : 0,
      downloadSpeed: Number.isFinite(Number(r.downloadSpeed))
        ? Math.max(0, Number(r.downloadSpeed))
        : 0,
      infoHash: typeof r.infoHash === 'string' ? r.infoHash.trim().toLowerCase() : '',
    });
  }
  return items;
}

export function formatDownloadOrphanSummary(orphans: readonly DownloadOrphanTaskItem[]): string {
  const names = orphans.slice(0, 2).map((item) => `「${item.name}」`);
  if (orphans.length > 2) {
    return `${names.join('、')} 等 ${orphans.length} 项`;
  }
  return names.join('、');
}

export function formatDownloadOrphanClearNotice(result: {
  clearedCount?: number;
  cleanedFilesCount?: number;
  tempCleanupSkipped?: boolean;
}): string {
  const clearedCount = Math.max(0, Number(result.clearedCount ?? 0) || 0);
  const cleanedFilesCount = Math.max(0, Number(result.cleanedFilesCount ?? 0) || 0);
  if (clearedCount <= 0) {
    return '未在下载引擎中检测到残留任务。';
  }
  if (result.tempCleanupSkipped) {
    return `已从下载引擎清除 ${clearedCount} 个残留任务；因当前存储池未就绪或存在解析中的活动任务，已保留磁盘临时文件。`;
  }
  if (cleanedFilesCount > 0) {
    return `已从下载引擎清除 ${clearedCount} 个残留任务，并清理 ${cleanedFilesCount} 个未完成临时文件。`;
  }
  return `已从下载引擎清除 ${clearedCount} 个残留任务。`;
}

export function isDownloadEngineHealthy(
  snapshot: DownloadManagedEngineSnapshot | null,
  hasActiveOp: boolean = false,
): boolean {
  if (!snapshot || hasActiveOp) {
    return false;
  }
  return (
    snapshot.managedEngine.running &&
    snapshot.diskSpace.sufficient &&
    !snapshot.managedEngine.idleIoHardening.needsRedeploy &&
    snapshot.managedEngine.status !== 'external_conflict'
  );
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
