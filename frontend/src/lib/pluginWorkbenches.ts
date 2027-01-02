import type {
  DockerComposeEngineStatus,
  DockerContainerItem,
  DockerHostPrivilegeStatus,
  DockerUnconfirmedComposeDeploymentItem,
} from '../workbenches/docker/model';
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

interface ScrollTargetPositionInput {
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

interface MobilePickerDraftState<T extends string = string> {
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

interface DesktopPopoverRect {
  left: number;
  top: number;
  right: number;
  bottom: number;
  width: number;
  height: number;
}

interface DesktopPopoverBounds {
  left: number;
  top: number;
  right: number;
  bottom: number;
}

interface DesktopPopoverContainer {
  left: number;
  top: number;
  right: number;
  bottom: number;
  scaleX?: number;
  scaleY?: number;
}

interface DesktopPopoverLayoutOptions {
  minWidth?: number;
  preferredMaxHeight?: number;
  flipThreshold?: number;
  edgeGap?: number;
  triggerGap?: number;
  container?: DesktopPopoverContainer;
}

interface DesktopPopoverLayout {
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

interface FixedContainerCandidateLike {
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

interface FixedElementBoxLike {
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

interface NumberStepBounds {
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

interface CreateSubfolderValidationResult {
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

export const EMPTY_NAS_DIRECTORIES: readonly string[] = [] as const;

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

type DockerHostPrivilegeChallengeKind = 'request' | 'revoke';

export const HOST_PRIVILEGE_REQUEST_COUNTDOWN_SEC = 3;
export const HOST_PRIVILEGE_REVOKE_COUNTDOWN_SEC = 1;
export const HOST_PRIVILEGE_PENDING_CALIBRATION_INTERVAL_MS = 30_000;
export const HOST_PRIVILEGE_PENDING_FOCUS_COOLDOWN_MS = 3_000;

export interface DockerHostPrivilegeChallenge {
  kind: DockerHostPrivilegeChallengeKind;
  challengeId: string;
  nonce: string;
  issuedAtMs: number;
  expiresAtMs: number;
  ttlSec: number;
  minDelaySec: number;
}

interface DockerHostPrivilegeChallengeTriplet {
  challengeId: string;
  nonce: string;
  issuedAtMs: number;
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
