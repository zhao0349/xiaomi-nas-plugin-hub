import { copyTextToClipboard } from '../lib/clipboard';
import {
  addComposeDraftEnvRow,
  applyComposeEnvRevealUpdate,
  buildComposeEnvPayload,
  createComposeDraftFromDetail,
  createComposeSubmittedDraftSnapshot,
  createEmptyComposeDraft,
  isComposeDraftDirty,
  reconcileComposeDraftAfterDeploy,
  removeComposeDraftEnvRow,
  resolveComposeStackLifecycleControls,
  updateComposeDraftEnvRow,
  updateComposeDraftStackName,
  updateComposeDraftYaml,
  type ComposeDraftState,
  type ComposeSubmittedDraftSnapshot,
  type PendingComposeSwitchAction,
} from '../lib/composeDraftState';
import { triggerBrowserBlobDownload } from '../lib/nasDownload';
import { mergeOperationDetails, mergeOverviewOperations } from '../lib/dockerOperationState';
import {
  scheduleFocusFirstInvalidField,
  useFormValidation,
} from '../lib/useFormValidation';
import {
  normalizeComposeStackName,
  resolveComposeStackName,
  validateComposeStackName,
  validateComposeYaml,
  validateDockerImageRef,
} from '../utils/formValidators';
import React, { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { AdaptivePicker } from '../components/AdaptivePicker';
import { ConfirmActionModal, useConfirmAction } from '../components/ConfirmActionModal';
import { HyperGlassCheckbox } from '../components/HyperGlassCheckbox';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import { HyperGlassModal } from '../components/HyperGlassModal';
import { HyperGlassNumberInput } from '../components/HyperGlassNumberInput';
import { HyperGlassTextarea } from '../components/HyperGlassTextarea';
import { useNotificationCenter } from '../components/NotificationCenterProvider';
import {
  SegmentedControl,
  segmentedPanelId,
  segmentedTabId,
  type SegmentedOption,
} from '../components/SegmentedControl';
import { StatusPill } from '../components/StatusPill';
import {
  WorkbenchErrorState,
  type WorkbenchLoadStatus,
} from '../components/WorkbenchErrorState';
import {
  OPERATION_POLL_INTERVAL_MS,
  extractActiveOperationFromPayload,
  findConflictingOperation,
  isOperationActive,
  mergeOperationSnapshot,
  normalizeOperationList,
  normalizeOperationSnapshot,
  type OperationSnapshot,
} from '../lib/operationState';
import {
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../lib/workbenchClient';
import {
  DOCKER_IMAGE_SORT_OPTIONS,
  DOCKER_RESTART_POLICY_OPTIONS,
  HOST_PRIVILEGE_PENDING_CALIBRATION_INTERVAL_MS,
  HOST_PRIVILEGE_PENDING_FOCUS_COOLDOWN_MS,
  HOST_PRIVILEGE_REVOKE_COUNTDOWN_SEC,
  HOST_PRIVILEGE_REQUEST_COUNTDOWN_SEC,
  buildDockerComposeStackRows,
  buildDockerNetworkRemovePayload,
  buildHostPrivilegeChallengeTriplet,
  canSubmitHostPrivilegeRequest,
  canSubmitHostPrivilegeRevoke,
  computeChallengeRemainingSec,
  computeHostPrivilegePendingDeadlineMs,
  computeHostPrivilegePendingRemainingSec,
  computeScrollTargetTop,
  type DockerContainerItem,
  type DockerImageItem,
  type DockerImageSortOrder,
  type DockerNetworkItem,
  type DockerRestartPolicy,
  type DockerVolumeItem,
  filterSelectedContainerIds,
  formatBackendUnavailableMessage,
  formatComposeStackUpdatedAt,
  isDockerComposeEngineHealthy,
  isHostPrivilegeChallengeInvalidatedError,
  isHostPrivilegeStateConflict,
  isProtectedDockerContainer,
  normalizeDockerComposeEnginePayload,
  normalizeDockerComposeStackDetail,
  normalizeDockerHostPrivilegeChallenge,
  normalizeDockerHostPrivilegePayload,
  normalizeDockerNetworksPayload,
  normalizeDockerOverviewPayload,
  normalizeDockerPendingContainerUpgrades,
  normalizeDockerVolumesPayload,
  parseContainerUpgradeConfirmPayload,
  parseHostPrivilegeConfirmPayload,
  prefersReducedMotion,
  resolveDockerComposeEnginePresentation,
  resolveDockerContainerUpgradeEligibility,
  resolveDockerContainersEmptyState,
  shouldConfirmComposeStackNameSwitch,
  sortDockerImages,
  validateDockerNetworkCreateInput,
  validateDockerVolumeCreateName,
  type DockerComposeDigestTrustSource,
  type DockerComposeEngineStatus,
  type DockerComposeStackItem,
  type DockerContainerConfigSpec,
  type DockerContainerUpgradeConfirmPayload,
  type DockerContainerWizardMode,
  type DockerHostPrivilegeChallenge,
  needsNewComposeDigestConfirmation,
  type DockerHostPrivilegeConfirmPayload,
  type DockerHostPrivilegeStatus,
  type DockerPendingContainerUpgradeItem,
  type DockerUnconfirmedComposeDeploymentItem,
  DOCKER_MAX_MEMORY_LIMIT_MIB,
  createDockerWizardFileImportController,
  formatDockerCpuLimit,
  formatDockerMemoryLimit,
  normalizeDockerContainerConfigSpec,
  validateDockerResourceLimitInput,
  validateDockerWizardBasicStep,
} from '../lib/pluginWorkbenches';

const RECOVERY_STATE_LABELS: Record<string, string> = {
  running: '运行中', created: '已创建未启动', exited: '已停止', paused: '已暂停',
  restarting: '正在重启', dead: '已失效', removing: '正在移除',
};

function unexpectedRecoveryState(tx: DockerPendingContainerUpgradeItem): boolean {
  return tx.backupExists && !(tx.wasRunning ? tx.newContainerState === 'running'
    : ['created', 'exited'].includes(tx.newContainerState));
}

interface HostPrivChallengeModalState {
  open: boolean;
  loading: boolean;
  challenge: DockerHostPrivilegeChallenge | null;
  countdownEndMs: number;
  expireAtMs: number;
  countdownRemainingSec: number;
  expired: boolean;
  invalidated: boolean;
  submitting: boolean;
  error: string | null;
}

interface HostPrivRequestModalState extends HostPrivChallengeModalState {
  checkboxChecked: boolean;
  confirmSending: boolean;
  confirmAcked: boolean;
}

interface HostPrivRevokeModalState extends HostPrivChallengeModalState {
  triggerElementId?: string;
}

type HostPrivSyncReason = 'manual' | 'silent' | 'expiry' | 'conflict';
type HostPrivSyncUiMode = 'idle' | 'manual' | 'expiry';

function createClosedChallengeModalBase(): HostPrivChallengeModalState {
  return {
    open: false,
    loading: false,
    challenge: null,
    countdownEndMs: 0,
    expireAtMs: 0,
    countdownRemainingSec: 0,
    expired: false,
    invalidated: false,
    submitting: false,
    error: null,
  };
}

function createClosedRequestModalState(): HostPrivRequestModalState {
  return {
    ...createClosedChallengeModalBase(),
    checkboxChecked: false,
    confirmSending: false,
    confirmAcked: false,
  };
}

function createClosedRevokeModalState(): HostPrivRevokeModalState {
  return {
    ...createClosedChallengeModalBase(),
    triggerElementId: undefined,
  };
}

export type DockerLogTailOption = '100' | '200' | '500';
export const DEFAULT_DOCKER_LOG_TAIL: DockerLogTailOption = '200';
export const DOCKER_LOG_TAIL_OPTIONS: ReadonlyArray<SegmentedOption> = [
  { id: '100', label: '100 行', testId: 'docker-logs-tail-100' },
  { id: '200', label: '200 行', testId: 'docker-logs-tail-200' },
  { id: '500', label: '500 行', testId: 'docker-logs-tail-500' },
];

export const DOCKER_LOG_MAX_LINES = 2000;
export const DOCKER_LOG_POLL_INTERVAL_MS = 2000;
export const DOCKER_LOG_MAX_CONSECUTIVE_ERRORS = 3;

export function buildDockerLogsApiPath(
  containerId: string,
  options: {
    tail: DockerLogTailOption;
    timestamps?: boolean;
    since?: string | null;
  },
): string {
  const params = new URLSearchParams();
  params.set('id', containerId);
  params.set('tail', options.tail);
  if (options.timestamps) {
    params.set('timestamps', '1');
  }
  const cleanedSince = options.since?.trim();
  if (cleanedSince) {
    params.set('since', cleanedSince);
  }
  return `/api/containers/logs?${params.toString()}`;
}

export function splitDockerLogLines(text: string): string[] {
  if (!text || !text.trim()) {
    return [];
  }
  return text.replace(/\r\n/g, '\n').replace(/\r/g, '\n').split('\n');
}

export interface DockerLogTimestamp {
  raw: string;
  epochSec: number;
  nanos: number;
}

export interface ParsedDockerLogLine {
  raw: string;
  timestamp: DockerLogTimestamp | null;
  message: string;
}

const DOCKER_LOG_TIMESTAMP_RE =
  /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})(?: (.*))?$/;

export function parseDockerLogLine(raw: string): ParsedDockerLogLine {
  const match = DOCKER_LOG_TIMESTAMP_RE.exec(raw);
  if (!match) {
    return { raw, timestamp: null, message: raw };
  }
  const epochMs = Date.parse(`${match[1]}${match[3]}`);
  if (!Number.isFinite(epochMs)) {
    return { raw, timestamp: null, message: raw };
  }
  const frac = match[2] ?? '';
  const timestampRaw = `${match[1]}${frac ? `.${frac}` : ''}${match[3]}`;
  return {
    raw,
    timestamp: {
      raw: timestampRaw,
      epochSec: Math.floor(epochMs / 1000),
      nanos: frac ? Number.parseInt(frac.padEnd(9, '0'), 10) : 0,
    },
    message: match[4] ?? '',
  };
}

function compareDockerLogTimestamps(a: DockerLogTimestamp, b: DockerLogTimestamp): number {
  if (a.epochSec !== b.epochSec) {
    return a.epochSec - b.epochSec;
  }
  return a.nanos - b.nanos;
}

export function formatDockerLogLineForDisplay(raw: string, showTimestamps: boolean): string {
  if (showTimestamps) {
    return raw;
  }
  return parseDockerLogLine(raw).message;
}

export function formatDockerLogLines(
  lines: readonly string[],
  showTimestamps: boolean,
): string[] {
  if (showTimestamps) {
    return [...lines];
  }
  return lines.map((line) => formatDockerLogLineForDisplay(line, false));
}

export interface DockerLogAppendOptions {
  maxLines?: number;
  tailLimit?: number;
}

export interface DockerLogAppendResult {
  lines: string[];
  appendedCount: number;
  mayHaveMissedLines: boolean;
}

export function appendDockerLogLinesDetailed(
  existing: readonly string[],
  incomingText: string,
  options: DockerLogAppendOptions = {},
): DockerLogAppendResult {
  const cap = Math.max(1, Math.floor(options.maxLines ?? DOCKER_LOG_MAX_LINES));
  const tailLimit =
    typeof options.tailLimit === 'number' && Number.isFinite(options.tailLimit) && options.tailLimit > 0
      ? Math.floor(options.tailLimit)
      : null;
  const incoming = splitDockerLogLines(incomingText);
  if (incoming.length === 0) {
    return {
      lines: existing.length > cap ? existing.slice(existing.length - cap) : [...existing],
      appendedCount: 0,
      mayHaveMissedLines: false,
    };
  }
  if (existing.length === 0) {
    const sliced = incoming.length > cap ? incoming.slice(incoming.length - cap) : [...incoming];
    return {
      lines: sliced,
      appendedCount: incoming.length,
      mayHaveMissedLines: tailLimit !== null && incoming.length >= tailLimit,
    };
  }

  const parsedExisting = existing.map(parseDockerLogLine);
  const parsedIncoming = incoming.map(parseDockerLogLine);
  let maxExistingTs: DockerLogTimestamp | null = null;
  for (const entry of parsedExisting) {
    if (
      entry.timestamp !== null &&
      (maxExistingTs === null || compareDockerLogTimestamps(entry.timestamp, maxExistingTs) > 0)
    ) {
      maxExistingTs = entry.timestamp;
    }
  }
  const firstIncomingTs = parsedIncoming.find((entry) => entry.timestamp !== null)?.timestamp ?? null;

  if (maxExistingTs !== null && firstIncomingTs !== null) {
    const boundaryCounts = new Map<string, number>();
    for (const entry of parsedExisting) {
      if (
        entry.timestamp !== null &&
        compareDockerLogTimestamps(entry.timestamp, maxExistingTs) === 0
      ) {
        boundaryCounts.set(entry.message, (boundaryCounts.get(entry.message) ?? 0) + 1);
      }
    }

    const toAppend: string[] = [];
    let lastDecisionKept = true;
    for (const entry of parsedIncoming) {
      if (entry.timestamp === null) {
        if (lastDecisionKept) {
          toAppend.push(entry.raw);
        }
        continue;
      }
      const cmp = compareDockerLogTimestamps(entry.timestamp, maxExistingTs);
      if (cmp < 0) {
        lastDecisionKept = false;
        continue;
      }
      if (cmp === 0) {
        const remaining = boundaryCounts.get(entry.message) ?? 0;
        if (remaining > 0) {
          boundaryCounts.set(entry.message, remaining - 1);
          lastDecisionKept = false;
          continue;
        }
      }
      toAppend.push(entry.raw);
      lastDecisionKept = true;
    }

    const mayHaveMissedLines =
      tailLimit !== null &&
      incoming.length >= tailLimit &&
      compareDockerLogTimestamps(firstIncomingTs, maxExistingTs) >= 0;
    const merged = [...existing, ...toAppend];
    return {
      lines: merged.length > cap ? merged.slice(merged.length - cap) : merged,
      appendedCount: toAppend.length,
      mayHaveMissedLines,
    };
  }

  let overlap = 0;
  const maxCheck = Math.min(existing.length, incoming.length);
  for (let k = maxCheck; k >= 1; k -= 1) {
    let matched = true;
    for (let i = 0; i < k; i += 1) {
      if (existing[existing.length - k + i] !== incoming[i]) {
        matched = false;
        break;
      }
    }
    if (matched) {
      overlap = k;
      break;
    }
  }
  const toAppend = overlap > 0 ? incoming.slice(overlap) : incoming;
  const mayHaveMissedLines =
    tailLimit !== null && incoming.length >= tailLimit && overlap === 0;
  const merged = [...existing, ...toAppend];
  return {
    lines: merged.length > cap ? merged.slice(merged.length - cap) : merged,
    appendedCount: toAppend.length,
    mayHaveMissedLines,
  };
}

export function appendDockerLogLines(
  existing: readonly string[],
  incomingText: string,
  maxLines: number = DOCKER_LOG_MAX_LINES,
): string[] {
  return appendDockerLogLinesDetailed(existing, incomingText, { maxLines }).lines;
}

export interface DockerLogsSessionState {
  lines: string[];
  error: string | null;
  truncated: boolean;
  possibleGap: boolean;
}

export const EMPTY_DOCKER_LOGS_SESSION_STATE: DockerLogsSessionState = {
  lines: [],
  error: null,
  truncated: false,
  possibleGap: false,
};

export function applyDockerLogsPollSuccess(
  prev: DockerLogsSessionState,
  payload: {
    logs?: string;
    truncated?: boolean;
  },
  options: DockerLogAppendOptions = {},
): DockerLogsSessionState {
  const rawLogs = typeof payload.logs === 'string' ? payload.logs : '';
  const truncated = prev.truncated || Boolean(payload.truncated);
  if (!rawLogs.trim()) {
    return {
      lines: prev.lines,
      error: null,
      truncated,
      possibleGap: prev.possibleGap,
    };
  }
  const merged = appendDockerLogLinesDetailed(prev.lines, rawLogs, options);
  return {
    lines: merged.lines,
    error: null,
    truncated,
    possibleGap: prev.possibleGap || merged.mayHaveMissedLines,
  };
}

export function canExportDockerLogs(state: {
  loading: boolean;
  error: string | null;
  filteredLineCount: number;
}): boolean {
  return !state.loading && state.error === null && state.filteredLineCount > 0;
}

export interface DockerLogFilterResult {
  lines: string[];
  matchCount: number;
  totalCount: number;
  hasQuery: boolean;
}

export function filterDockerLogLines(
  lines: readonly string[],
  query: string,
): DockerLogFilterResult {
  const normalized = query.trim().toLowerCase();
  if (!normalized) {
    return {
      lines: [...lines],
      matchCount: lines.length,
      totalCount: lines.length,
      hasQuery: false,
    };
  }
  const matched = lines.filter((line) => line.toLowerCase().includes(normalized));
  return {
    lines: matched,
    matchCount: matched.length,
    totalCount: lines.length,
    hasQuery: true,
  };
}

export function formatDockerLogFilename(
  containerName: string,
  date: Date = new Date(),
): string {
  const raw = String(containerName ?? '')
    .trim()
    .replace(/^\/+/, '')
    .replace(/[^a-zA-Z0-9._-]+/g, '-')
    .replace(/-{2,}/g, '-')
    .replace(/^[._-]+|[._-]+$/g, '')
    .slice(0, 64);
  const safeName = raw || 'container';
  const pad2 = (n: number) => String(n).padStart(2, '0');
  const validDate = Number.isNaN(date.getTime()) ? new Date(0) : date;
  const stamp = [
    validDate.getUTCFullYear(),
    pad2(validDate.getUTCMonth() + 1),
    pad2(validDate.getUTCDate()),
  ].join('') + '-' + [
    pad2(validDate.getUTCHours()),
    pad2(validDate.getUTCMinutes()),
    pad2(validDate.getUTCSeconds()),
  ].join('');
  return `${safeName}-${stamp}.log`;
}

export type DockerTabRefreshScope = 'overview' | 'images' | 'topology';

export function resolveDockerTabRefreshScope(
  activeTab: 'containers' | 'images' | 'compose' | 'volumes',
  liveSnapshotLoaded: boolean,
): DockerTabRefreshScope {
  if (!liveSnapshotLoaded) {
    return 'overview';
  }
  if (activeTab === 'images') {
    return 'images';
  }
  if (activeTab === 'volumes') {
    return 'topology';
  }
  return 'overview';
}

export function resolveDockerContainerRemoveEligibility(
  container: Pick<DockerContainerItem, 'name' | 'state' | 'protectedSystem' | 'managedByHub'>,
): { allowed: boolean; reason: string } {
  if (container.protectedSystem || isProtectedDockerContainer(container.name)) {
    return {
      allowed: false,
      reason: '系统核心容器 miot_central 受保护，禁止删除',
    };
  }
  if (container.state !== 'exited') {
    return {
      allowed: false,
      reason: '容器正在运行，请先停止后再删除',
    };
  }
  return { allowed: true, reason: '' };
}

export function normalizeDockerContainersList(raw: unknown): DockerContainerItem[] | null {
  if (!Array.isArray(raw)) {
    return null;
  }
  return normalizeDockerOverviewPayload({ containers: raw })?.containers ?? null;
}

export function normalizeDockerImagesList(raw: unknown): DockerImageItem[] | null {
  if (!Array.isArray(raw)) {
    return null;
  }
  return normalizeDockerOverviewPayload({ containers: [], images: raw })?.images ?? null;
}

export interface DockerLiveSnapshotSeed {
  containers: DockerContainerItem[];
  images?: DockerImageItem[];
  volumes?: DockerVolumeItem[];
  networks?: DockerNetworkItem[];
  composeStacks?: DockerComposeStackItem[];
  unconfirmedComposeDeployments?: DockerUnconfirmedComposeDeploymentItem[];
  pendingContainerUpgrades?: DockerPendingContainerUpgradeItem[];
  composeEngine?: DockerComposeEngineStatus | null;
  hostPrivilege?: DockerHostPrivilegeStatus | null;
}

export interface DockerWorkbenchProps {
  initialLiveSnapshot?: DockerLiveSnapshotSeed | null;
}

export const DockerWorkbench: React.FC<DockerWorkbenchProps> = ({
  initialLiveSnapshot = null,
}) => {
  const confirmAction = useConfirmAction();
  const [activeTab, setActiveTab] = useState<'containers' | 'images' | 'compose' | 'volumes'>(
    'containers',
  );
  const [containers, setContainers] = useState<DockerContainerItem[]>(() =>
    initialLiveSnapshot ? initialLiveSnapshot.containers : [],
  );
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [imageSort, setImageSort] = useState<DockerImageSortOrder>('pulled_desc');
  const [images, setImages] = useState<DockerImageItem[]>(
    () => initialLiveSnapshot?.images ?? [],
  );
  const [volumes, setVolumes] = useState<DockerVolumeItem[]>(
    () => initialLiveSnapshot?.volumes ?? [],
  );
  const [networks, setNetworks] = useState<DockerNetworkItem[]>(
    () => initialLiveSnapshot?.networks ?? [],
  );
  const [createVolumeModalOpen, setCreateVolumeModalOpen] = useState(false);
  const [newVolumeName, setNewVolumeName] = useState('');
  const [volumeModalError, setVolumeModalError] = useState<string | null>(null);
  const volumeFormRef = useRef<HTMLDivElement | null>(null);
  const volumeErrorId = useId();
  const volumeHintId = useId();
  const volumeValidation = useFormValidation<'name'>();
  const [createNetworkModalOpen, setCreateNetworkModalOpen] = useState(false);
  const [newNetworkName, setNewNetworkName] = useState('');
  const [newNetworkSubnet, setNewNetworkSubnet] = useState('');
  const [newNetworkGateway, setNewNetworkGateway] = useState('');
  const [newNetworkInternal, setNewNetworkInternal] = useState(false);
  const networkFormRef = useRef<HTMLDivElement | null>(null);
  const networkErrorId = useId();
  const networkNameHintId = useId();
  const networkGatewayHintId = useId();
  const networkValidation = useFormValidation<'name' | 'subnet' | 'gateway'>();
  const { reset: resetNetworkValidation } = networkValidation;
  const [removeTopologyTarget, setRemoveTopologyTarget] = useState<
    | { kind: 'volume'; volume: DockerVolumeItem }
    | { kind: 'network'; network: DockerNetworkItem }
    | null
  >(null);
  const [removeTopologyError, setRemoveTopologyError] = useState<string | null>(null);
  const [removeContainerTarget, setRemoveContainerTarget] = useState<DockerContainerItem | null>(null);
  const [removeContainerError, setRemoveContainerError] = useState<string | null>(null);
  const [protectedRestartTarget, setProtectedRestartTarget] = useState<DockerContainerItem | null>(null);
  const [protectedRestartChecked, setProtectedRestartChecked] = useState(false);
  const [protectedRestartError, setProtectedRestartError] = useState<string | null>(null);
  const [composeStacks, setComposeStacks] = useState<DockerComposeStackItem[]>(
    () => initialLiveSnapshot?.composeStacks ?? [],
  );
  const [composeDraft, setComposeDraft] = useState<ComposeDraftState>(() =>
    createEmptyComposeDraft(),
  );
  const [composeStackLoading, setComposeStackLoading] = useState(false);
  const [pendingComposeSwitch, setPendingComposeSwitch] =
    useState<PendingComposeSwitchAction | null>(null);
  const [composeDownTarget, setComposeDownTarget] = useState<DockerComposeStackItem | null>(null);
  const [composeDownRemoveConfig, setComposeDownRemoveConfig] = useState(false);
  const composeEnvRowSeqRef = useRef(0);
  const composeLoadSeqRef = useRef(0);
  const selectedComposeStack = composeDraft.selectedStack;
  const composeStackName = composeDraft.stackName;
  const composeYaml = composeDraft.yaml;
  const composeEnvRows = composeDraft.envRows;
  const composeEnvRevealed = composeDraft.envRevealed;
  const composeStackHasSourceYaml = composeDraft.hasSourceYaml;
  const composeStackPendingCandidate = composeDraft.pendingCandidate;
  const composeDraftDirty = useMemo(() => isComposeDraftDirty(composeDraft), [composeDraft]);
  const [unconfirmedComposeDeployments, setUnconfirmedComposeDeployments] = useState<
    DockerUnconfirmedComposeDeploymentItem[]
  >(() => initialLiveSnapshot?.unconfirmedComposeDeployments ?? []);
  const [pendingContainerUpgrades, setPendingContainerUpgrades] = useState<
    DockerPendingContainerUpgradeItem[]
  >(() => initialLiveSnapshot?.pendingContainerUpgrades ?? []);
  const [upgradeTarget, setUpgradeTarget] = useState<DockerContainerItem | null>(null);
  const [upgradeImageInput, setUpgradeImageInput] = useState('');
  const [upgradeForceRecreate, setUpgradeForceRecreate] = useState(false);
  const [upgradeModalError, setUpgradeModalError] = useState<string | null>(null);
  const [upgradeHighRiskConfirm, setUpgradeHighRiskConfirm] =
    useState<DockerContainerUpgradeConfirmPayload | null>(null);
  const [upgradeHighRiskChecked, setUpgradeHighRiskChecked] = useState(false);
  const [composeEngine, setComposeEngine] = useState<DockerComposeEngineStatus | null>(
    () => initialLiveSnapshot?.composeEngine ?? null,
  );
  const [hostPrivilege, setHostPrivilege] = useState<DockerHostPrivilegeStatus | null>(
    () => initialLiveSnapshot?.hostPrivilege ?? null,
  );
  const hostPrivilegeRef = useRef<DockerHostPrivilegeStatus | null>(hostPrivilege);
  hostPrivilegeRef.current = hostPrivilege;
  const [hostPrivPendingDeadlineMs, setHostPrivPendingDeadlineMs] = useState<number | null>(() =>
    computeHostPrivilegePendingDeadlineMs(initialLiveSnapshot?.hostPrivilege, Date.now()),
  );
  const [hostPrivPendingRemainingSec, setHostPrivPendingRemainingSec] = useState<number>(() => {
    const nowMs = Date.now();
    return computeHostPrivilegePendingRemainingSec(
      nowMs,
      computeHostPrivilegePendingDeadlineMs(initialLiveSnapshot?.hostPrivilege, nowMs),
    );
  });
  const [hostPrivSyncUiMode, setHostPrivSyncUiMode] = useState<HostPrivSyncUiMode>('idle');
  const hostPrivInFlightSeqsRef = useRef<Set<number>>(new Set());
  const hostPrivFetchSeqRef = useRef(0);
  const hostPrivLastSyncAtRef = useRef<number>(Date.now());
  const hostPrivExpiredSyncCodeRef = useRef<string | null>(null);
  const applyHostPrivilegeSnapshot = useCallback(
    (nextHp: DockerHostPrivilegeStatus | null, receivedAtMs = Date.now()) => {
      hostPrivLastSyncAtRef.current = receivedAtMs;
      hostPrivilegeRef.current = nextHp;
      setHostPrivilege(nextHp);
      if (nextHp && nextHp.state === 'PENDING') {
        if (
          hostPrivExpiredSyncCodeRef.current &&
          hostPrivExpiredSyncCodeRef.current !== nextHp.pendingCode
        ) {
          hostPrivExpiredSyncCodeRef.current = null;
        }
        const deadlineMs = computeHostPrivilegePendingDeadlineMs(nextHp, receivedAtMs);
        setHostPrivPendingDeadlineMs(deadlineMs);
        setHostPrivPendingRemainingSec(
          computeHostPrivilegePendingRemainingSec(receivedAtMs, deadlineMs),
        );
      } else {
        hostPrivExpiredSyncCodeRef.current = null;
        setHostPrivPendingDeadlineMs(null);
        setHostPrivPendingRemainingSec(0);
      }
    },
    [],
  );
  useEffect(() => () => {
    hostPrivFetchSeqRef.current += 1;
  }, []);
  const [hostPrivPanelOpen, setHostPrivPanelOpen] = useState(false);
  const hostPrivBannerRef = useRef<HTMLDivElement | null>(null);
  const lastHandledRevealSeqRef = useRef(0);
  const [hostPrivRevealSeq, setHostPrivRevealSeq] = useState(0);
  const [hostPrivBannerHighlighted, setHostPrivBannerHighlighted] = useState(false);
  const [hostPrivRequestModal, setHostPrivRequestModal] = useState<HostPrivRequestModalState>(() =>
    createClosedRequestModalState(),
  );
  const [hostPrivRevokeModal, setHostPrivRevokeModal] = useState<HostPrivRevokeModalState>(() =>
    createClosedRevokeModalState(),
  );
  const hpRequestSeqRef = useRef(0);
  const hpRevokeSeqRef = useRef(0);
  const requestConfirmSentRef = useRef(false);
  const [hostPrivConfirm, setHostPrivConfirm] = useState<{
    payload: DockerHostPrivilegeConfirmPayload;
    stackName?: string;
    yaml?: string;
    envPayload?: Array<{ key: string; value: string; keepExisting?: boolean }>;
    submittedDraft?: ComposeSubmittedDraftSnapshot;
    customUrl?: string;
    customSha256?: string;
    onConfirmContainer?: () => Promise<void>;
  } | null>(null);
  const [limitEditorContainerId, setLimitEditorContainerId] = useState<string | null>(null);
  const [limitCpuInput, setLimitCpuInput] = useState('');
  const [limitMemMibInput, setLimitMemMibInput] = useState('');
  const [limitEditorError, setLimitEditorError] = useState<string | null>(null);
  const [limitEditorSaving, setLimitEditorSaving] = useState(false);

  const [wizardOpen, setWizardOpen] = useState(false);
  const [wizardMode, setWizardMode] = useState<DockerContainerWizardMode>('create');
  const [wizardStep, setWizardStep] = useState<'basic' | 'network' | 'storage'>('basic');
  const [wizardTargetId, setWizardTargetId] = useState('');
  const [wizardName, setWizardName] = useState('');
  const [wizardImage, setWizardImage] = useState('');
  const [wizardRestartPolicy, setWizardRestartPolicy] = useState<DockerRestartPolicy>('unless-stopped');
  const [wizardStartImmediately, setWizardStartImmediately] = useState(true);
  const [wizardCpuInput, setWizardCpuInput] = useState('');
  const [wizardMemMibInput, setWizardMemMibInput] = useState('');
  const [wizardNetwork, setWizardNetwork] = useState('bridge');
  const [wizardPorts, setWizardPorts] = useState<
    Array<{ id: string; hostIp: string; hostPort: string; containerPort: string; protocol: 'tcp' | 'udp' }>
  >([]);
  const [wizardMounts, setWizardMounts] = useState<
    Array<{ id: string; type: 'bind' | 'volume'; source: string; target: string; readOnly: boolean }>
  >([]);
  const [wizardEnv, setWizardEnv] = useState<Array<{ id: string; key: string; value: string }>>([]);
  const [wizardPrivileged, setWizardPrivileged] = useState(false);
  const [wizardDevicesText, setWizardDevicesText] = useState('');
  const [wizardImportOpen, setWizardImportOpen] = useState(false);
  const [wizardImportJsonText, setWizardImportJsonText] = useState('');
  const [wizardError, setWizardError] = useState<string | null>(null);
  const [wizardBusy, setWizardBusy] = useState(false);
  const wizardFileInputRef = useRef<HTMLInputElement | null>(null);
  const wizardImportControllerRef = useRef(createDockerWizardFileImportController());
  const wizardRowSeqRef = useRef(0);
  const nextWizardRowId = (prefix: string) => `${prefix}-${++wizardRowSeqRef.current}`;

  useEffect(() => {
    const controller = wizardImportControllerRef.current;
    return () => {
      controller.invalidateSession();
    };
  }, []);
  const [composeCustomOpen, setComposeCustomOpen] = useState(false);
  const [composeEnginePanelExpanded, setComposeEnginePanelExpanded] = useState(false);
  const [containerStackFilter, setContainerStackFilter] = useState<string | null>(null);
  const [pendingStackNameFill, setPendingStackNameFill] = useState<string | null>(null);
  const [composeCustomUrl, setComposeCustomUrl] = useState('');
  const [composeCustomSha256, setComposeCustomSha256] = useState('');
  const [liveSnapshotLoaded, setLiveSnapshotLoaded] = useState<boolean>(
    () => initialLiveSnapshot !== null,
  );
  const [loadStatus, setLoadStatus] = useState<WorkbenchLoadStatus>(() =>
    initialLiveSnapshot !== null ? 'ready' : 'loading',
  );
  const [overviewError, setOverviewError] = useState<string | null>(null);
  const [pullInput, setPullInput] = useState('');
  const [pullImageError, setPullImageError] = useState<string | null>(null);
  const [composeStackError, setComposeStackError] = useState<string | null>(null);
  const [composeYamlError, setComposeYamlError] = useState<string | null>(null);
  const [logContainer, setLogContainer] = useState<DockerContainerItem | null>(null);
  const [logTail, setLogTail] = useState<DockerLogTailOption>(DEFAULT_DOCKER_LOG_TAIL);
  const [logRefreshNonce, setLogRefreshNonce] = useState<number>(0);
  const [liveLogsState, setLiveLogsState] = useState<DockerLogsSessionState>(
    EMPTY_DOCKER_LOGS_SESSION_STATE,
  );
  const [liveLogsLoading, setLiveLogsLoading] = useState<boolean>(false);
  const [logTimestamps, setLogTimestamps] = useState<boolean>(false);
  const [logFollow, setLogFollow] = useState<boolean>(false);
  const [logQuery, setLogQuery] = useState<string>('');
  const liveLogsLines = liveLogsState.lines;
  const liveLogsError = liveLogsState.error;
  const logTruncated = liveLogsState.truncated;
  const logPossibleGap = liveLogsState.possibleGap;
  const logSinceRef = useRef<string | null>(null);
  const logPollTimerRef = useRef<number | null>(null);
  const logControllerRef = useRef<AbortController | null>(null);
  const logFollowControllerRef = useRef<AbortController | null>(null);
  const logOutputRef = useRef<HTMLPreElement | null>(null);
  const logPinnedToBottomRef = useRef<boolean>(true);
  const logConsecutiveErrorsRef = useRef<number>(0);
  const logInitialLoadingRef = useRef<boolean>(false);
  const { refresh: refreshNotifications, summary: notifSummary, toast } = useNotificationCenter();
  const notifActiveCountRef = useRef<number>(notifSummary.activeCount);
  notifActiveCountRef.current = notifSummary.activeCount;
  const followUpNotifTimerRef = useRef<number | null>(null);
  const scheduleNotificationRefresh = useCallback(() => {
    void refreshNotifications();
    if (typeof window !== 'undefined') {
      if (followUpNotifTimerRef.current !== null) {
        window.clearTimeout(followUpNotifTimerRef.current);
      }
      followUpNotifTimerRef.current = window.setTimeout(() => {
        followUpNotifTimerRef.current = null;
        void refreshNotifications();
      }, 300);
    }
  }, [refreshNotifications]);
  useEffect(() => () => {
    if (followUpNotifTimerRef.current !== null && typeof window !== 'undefined') {
      window.clearTimeout(followUpNotifTimerRef.current);
      followUpNotifTimerRef.current = null;
    }
  }, []);
  const setStatusNotice = useCallback(
    (msg: string | null) => {
      if (msg) {
        toast(msg);
      }
    },
    [toast],
  );
  const [mutationBusy, setMutationBusy] = useState<boolean>(false);
  const [refreshingOverview, setRefreshingOverview] = useState<boolean>(false);
  const [refreshingComposeEngine, setRefreshingComposeEngine] = useState<boolean>(false);
  const mountedRef = useRef<boolean>(true);
  const overviewControllerRef = useRef<AbortController | null>(null);
  const imagesControllerRef = useRef<AbortController | null>(null);
  const topologyControllerRef = useRef<AbortController | null>(null);
  const composeEngineControllerRef = useRef<AbortController | null>(null);
  const toolbarRefreshSeqRef = useRef(0);
  const overviewSeqRef = useRef(0);
  const imagesSeqRef = useRef(0);
  const topologySeqRef = useRef(0);
  const composeEngineSeqRef = useRef(0);
  const containersRevisionRef = useRef(0);
  const imagesRevisionRef = useRef(0);
  const topologyRevision = useRef(0);
  const composeEngineRevisionRef = useRef(0);
  const hostPrivilegeRevisionRef = useRef(0);
  const imageSortRef = useRef<DockerImageSortOrder>(imageSort);
  imageSortRef.current = imageSort;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      overviewControllerRef.current?.abort();
      overviewControllerRef.current = null;
      imagesControllerRef.current?.abort();
      imagesControllerRef.current = null;
      topologyControllerRef.current?.abort();
      topologyControllerRef.current = null;
      composeEngineControllerRef.current?.abort();
      composeEngineControllerRef.current = null;
      if (logPollTimerRef.current !== null && typeof window !== 'undefined') {
        window.clearTimeout(logPollTimerRef.current);
        logPollTimerRef.current = null;
      }
      logControllerRef.current?.abort();
      logControllerRef.current = null;
      logFollowControllerRef.current?.abort();
      logFollowControllerRef.current = null;
    };
  }, []);
  const [operations, setOperations] = useState<OperationSnapshot[]>([]);
  const sessionOpIdsRef = useRef<Set<string>>(new Set());
  const trackedOpIdsRef = useRef(new Set<string>());
  const [hasTrackedOperations, setHasTrackedOperations] = useState(false);
  const pendingOpContextRef = useRef<
    Map<
      string,
      {
        kind: 'compose_up' | 'compose_pull' | 'compose_down' | 'compose_engine_install';
        stackName?: string;
        yaml?: string;
        envPayload?: Array<{ key: string; value: string; keepExisting?: boolean }>;
        submittedDraft?: ComposeSubmittedDraftSnapshot;
        customUrl?: string;
        customSha256?: string;
        confirmedSha256?: string;
        confirmHostPrivilege?: boolean;
      }
    >
  >(new Map());

  const resetLogsSessionState = useCallback(() => {
    if (logPollTimerRef.current !== null && typeof window !== 'undefined') {
      window.clearTimeout(logPollTimerRef.current);
      logPollTimerRef.current = null;
    }
    logControllerRef.current?.abort();
    logControllerRef.current = null;
    logFollowControllerRef.current?.abort();
    logFollowControllerRef.current = null;
    logSinceRef.current = null;
    logConsecutiveErrorsRef.current = 0;
    logPinnedToBottomRef.current = true;
    logInitialLoadingRef.current = false;
    setLogFollow(false);
    setLogQuery('');
    setLiveLogsState(EMPTY_DOCKER_LOGS_SESSION_STATE);
    setLiveLogsLoading(false);
  }, []);

  const handleOpenLogsModal = useCallback(
    (container: DockerContainerItem) => {
      resetLogsSessionState();
      setLogContainer(container);
    },
    [resetLogsSessionState],
  );

  const handleCloseLogsModal = useCallback(() => {
    resetLogsSessionState();
    setLogContainer(null);
  }, [resetLogsSessionState]);

  const handleCloseHostPrivConfirmModal = () => {
    setHostPrivConfirm(null);
  };

  const handleCloseUpgradeModal = () => {
    if (mutationBusy) {
      return;
    }
    setUpgradeTarget(null);
    setUpgradeModalError(null);
    setUpgradeHighRiskConfirm(null);
    setUpgradeHighRiskChecked(false);
  };

  useEffect(() => {
    setContainers(initialLiveSnapshot ? initialLiveSnapshot.containers : []);
    setImages(initialLiveSnapshot?.images ?? []);
    setVolumes(initialLiveSnapshot?.volumes ?? []);
    setNetworks(initialLiveSnapshot?.networks ?? []);
    setCreateVolumeModalOpen(false);
    setNewVolumeName('');
    setVolumeModalError(null);
    setCreateNetworkModalOpen(false);
    setNewNetworkName('');
    setNewNetworkSubnet('');
    setNewNetworkGateway('');
    setNewNetworkInternal(false);
    resetNetworkValidation();
    setRemoveTopologyTarget(null);
    setRemoveTopologyError(null);
    setRemoveContainerTarget(null);
    setRemoveContainerError(null);
    setProtectedRestartTarget(null);
    setProtectedRestartChecked(false);
    setProtectedRestartError(null);
    setComposeStacks(initialLiveSnapshot?.composeStacks ?? []);
    setUnconfirmedComposeDeployments(initialLiveSnapshot?.unconfirmedComposeDeployments ?? []);
    setPendingContainerUpgrades(initialLiveSnapshot?.pendingContainerUpgrades ?? []);
    setUpgradeTarget(null);
    setUpgradeImageInput('');
    setUpgradeForceRecreate(false);
    setUpgradeModalError(null);
    setUpgradeHighRiskConfirm(null);
    setUpgradeHighRiskChecked(false);
    setComposeEngine(initialLiveSnapshot?.composeEngine ?? null);
    applyHostPrivilegeSnapshot(initialLiveSnapshot?.hostPrivilege ?? null);
    hostPrivFetchSeqRef.current += 1;
    hostPrivInFlightSeqsRef.current.clear();
    setHostPrivSyncUiMode('idle');
    setHostPrivPanelOpen(false);
    lastHandledRevealSeqRef.current = 0;
    setHostPrivRevealSeq(0);
    setHostPrivBannerHighlighted(false);
    setHostPrivConfirm(null);
    setComposeCustomOpen(false);
    setComposeEnginePanelExpanded(false);
    setContainerStackFilter(null);
    setPendingStackNameFill(null);
    setComposeCustomUrl('');
    setComposeCustomSha256('');
    setLiveSnapshotLoaded(initialLiveSnapshot !== null);
    setLoadStatus(initialLiveSnapshot !== null ? 'ready' : 'loading');
    setOverviewError(null);
    setSelectedIds([]);
    setPullInput('');
    composeLoadSeqRef.current += 1;
    setComposeDraft(createEmptyComposeDraft());
    setPendingComposeSwitch(null);
    overviewControllerRef.current?.abort();
    overviewControllerRef.current = null;
    imagesControllerRef.current?.abort();
    imagesControllerRef.current = null;
    topologyControllerRef.current?.abort();
    topologyControllerRef.current = null;
    composeEngineControllerRef.current?.abort();
    composeEngineControllerRef.current = null;
    resetLogsSessionState();
    setLogContainer(null);
    setLogTail(DEFAULT_DOCKER_LOG_TAIL);
    setLogTimestamps(false);
    setLogRefreshNonce(0);
    setStatusNotice(null);
    setMutationBusy(false);
    setRefreshingOverview(false);
    setRefreshingComposeEngine(false);
    toolbarRefreshSeqRef.current += 1;
    overviewSeqRef.current += 1;
    imagesSeqRef.current += 1;
    topologySeqRef.current += 1;
    composeEngineSeqRef.current += 1;
    containersRevisionRef.current += 1;
    imagesRevisionRef.current += 1;
    topologyRevision.current += 1;
    composeEngineRevisionRef.current += 1;
    hostPrivilegeRevisionRef.current += 1;
    setOperations([]);
    sessionOpIdsRef.current.clear();
    trackedOpIdsRef.current.clear();
    setHasTrackedOperations(false);
    pendingOpContextRef.current.clear();
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing DockerWorkbench reset effect deps; defer semantic review to dedicated follow-up.
  }, [applyHostPrivilegeSnapshot, initialLiveSnapshot]);

  const trackActiveOperation = useCallback((op: OperationSnapshot) => {
    if (isOperationActive(op) && !sessionOpIdsRef.current.has(op.operationId)) {
      sessionOpIdsRef.current.add(op.operationId);
      trackedOpIdsRef.current.add(op.operationId);
      setHasTrackedOperations(true);
    }
  }, []);

  const syncRemoveTopologyTarget = useCallback(
    (
      nextVolumes: DockerVolumeItem[] | null,
      nextNetworks: DockerNetworkItem[] | null,
    ) => {
      setRemoveTopologyTarget((target) => {
        if (!target) {
          return null;
        }
        if (target.kind === 'volume') {
          if (nextVolumes === null) {
            return target;
          }
          const volume = nextVolumes.find((v) => v.name === target.volume.name);
          return volume ? { kind: 'volume', volume } : null;
        }
        if (nextNetworks === null) {
          return target;
        }
        const network = nextNetworks.find((n) =>
          target.network.id ? n.id === target.network.id : n.name === target.network.name,
        );
        return network ? { kind: 'network', network } : null;
      });
    },
    [],
  );

  const fetchLiveOverview = useCallback(
    async (opts?: {
      signal?: AbortSignal;
      clearNoticeOnSuccess?: boolean;
    }) => {
      if (typeof window === 'undefined') {
        return false;
      }
      const ctx = resolveWorkbenchRuntimeContext('dockerctl');
      if (!ctx) {
        return false;
      }
      overviewControllerRef.current?.abort();
      const controller = new AbortController();
      overviewControllerRef.current = controller;
      const onExternalAbort = () => {
        controller.abort();
      };
      if (opts?.signal) {
        if (opts.signal.aborted) {
          controller.abort();
        } else {
          opts.signal.addEventListener('abort', onExternalAbort, { once: true });
        }
      }
      const seq = ++overviewSeqRef.current;
      const toolbarSeq = ++toolbarRefreshSeqRef.current;
      const containersRev = containersRevisionRef.current;
      const imagesRev = imagesRevisionRef.current;
      const topoRev = topologyRevision.current;
      const composeEngineRev = composeEngineRevisionRef.current;
      const hpRev = hostPrivilegeRevisionRef.current;
      setRefreshingOverview(true);
      try {
        const res = await workbenchApiGet<Record<string, unknown>>(
          ctx,
          '/api/overview',
          { timeoutMs: 8000, signal: controller.signal },
        );
        if (controller.signal.aborted || seq !== overviewSeqRef.current || !mountedRef.current) {
          return false;
        }
        if (!res.ok || !res.data || res.data.ok !== true) {
          const errMsg = res.timedOut
            ? '读取 Docker 实时状态超时，当前保持原状态等待重试'
            : res.error || `读取 Docker 实时状态失败 (${res.status || '异常'})`;
          setOverviewError(errMsg);
          setLoadStatus('error');
          setStatusNotice(errMsg);
          return false;
        }
        const normalized = normalizeDockerOverviewPayload(res.data);
        if (!normalized) {
          const errMsg = '读取 Docker 实时状态返回格式异常';
          setOverviewError(errMsg);
          setLoadStatus('error');
          setStatusNotice(errMsg);
          return false;
        }
        setOverviewError(null);
        setLoadStatus('ready');
        setLiveSnapshotLoaded(true);
        if (containersRev === containersRevisionRef.current) {
          containersRevisionRef.current += 1;
          setContainers(normalized.containers);
        }
        if (imagesRev === imagesRevisionRef.current) {
          imagesRevisionRef.current += 1;
          setImages(normalized.images);
        }
        if (topoRev === topologyRevision.current) {
          topologyRevision.current += 1;
          setVolumes(normalized.volumes);
          setNetworks(normalized.networks);
          syncRemoveTopologyTarget(normalized.volumes, normalized.networks);
        }
        setComposeStacks(normalized.composeStacks);
        setUnconfirmedComposeDeployments(normalized.unconfirmedComposeDeployments);
        setPendingContainerUpgrades(normalized.pendingContainerUpgrades);
        if (composeEngineRev === composeEngineRevisionRef.current) {
          composeEngineRevisionRef.current += 1;
          setComposeEngine(normalized.composeEngine);
        }
        if (hpRev === hostPrivilegeRevisionRef.current) {
          hostPrivilegeRevisionRef.current += 1;
          applyHostPrivilegeSnapshot(normalized.hostPrivilege);
        }
        if (Array.isArray(res.data.operations)) {
          const nextOps = normalizeOperationList(res.data.operations);
          for (const op of nextOps) {
            trackActiveOperation(op);
          }
          setOperations((prev) => mergeOverviewOperations(nextOps, prev, sessionOpIdsRef.current));
        }
        if (opts?.clearNoticeOnSuccess !== false) {
          setStatusNotice(null);
        }
        return true;
      } finally {
        opts?.signal?.removeEventListener('abort', onExternalAbort);
        if (overviewControllerRef.current === controller) {
          overviewControllerRef.current = null;
        }
        if (toolbarSeq === toolbarRefreshSeqRef.current && mountedRef.current) {
          setRefreshingOverview(false);
        }
      }
    },
    [applyHostPrivilegeSnapshot, setStatusNotice, syncRemoveTopologyTarget, trackActiveOperation],
  );

  const fetchLiveImages = useCallback(
    async (opts?: {
      signal?: AbortSignal;
      clearNoticeOnSuccess?: boolean;
      showRefreshSpinner?: boolean;
      sortOrder?: DockerImageSortOrder;
    }) => {
      if (typeof window === 'undefined') {
        return false;
      }
      const ctx = resolveWorkbenchRuntimeContext('dockerctl');
      if (!ctx) {
        return false;
      }
      imagesControllerRef.current?.abort();
      const controller = new AbortController();
      imagesControllerRef.current = controller;
      const onExternalAbort = () => {
        controller.abort();
      };
      if (opts?.signal) {
        if (opts.signal.aborted) {
          controller.abort();
        } else {
          opts.signal.addEventListener('abort', onExternalAbort, { once: true });
        }
      }
      const seq = ++imagesSeqRef.current;
      const imagesRev = imagesRevisionRef.current;
      const toolbarSeq = opts?.showRefreshSpinner ? ++toolbarRefreshSeqRef.current : null;
      if (toolbarSeq !== null) {
        setRefreshingOverview(true);
      }
      const sortOrder = opts?.sortOrder ?? imageSortRef.current;
      try {
        const res = await workbenchApiGet<{ ok?: boolean; images?: unknown[]; error?: string }>(
          ctx,
          `/api/images?sort=${encodeURIComponent(sortOrder)}`,
          { timeoutMs: 8000, signal: controller.signal },
        );
        if (controller.signal.aborted || seq !== imagesSeqRef.current || !mountedRef.current) {
          return false;
        }
        if (!res.ok || !res.data || res.data.ok !== true) {
          setStatusNotice(
            res.timedOut
              ? '读取 Docker 镜像列表超时，请稍后重试'
              : res.error || `读取 Docker 镜像列表失败 (${res.status || '异常'})`,
          );
          return false;
        }
        const nextImages = normalizeDockerImagesList(res.data.images);
        if (!nextImages) {
          setStatusNotice('读取 Docker 镜像列表返回格式异常');
          return false;
        }
        if (imagesRev === imagesRevisionRef.current) {
          imagesRevisionRef.current += 1;
          setImages(nextImages);
        }
        if (opts?.clearNoticeOnSuccess !== false) {
          setStatusNotice(null);
        }
        return true;
      } finally {
        opts?.signal?.removeEventListener('abort', onExternalAbort);
        if (imagesControllerRef.current === controller) {
          imagesControllerRef.current = null;
        }
        if (toolbarSeq !== null && toolbarSeq === toolbarRefreshSeqRef.current && mountedRef.current) {
          setRefreshingOverview(false);
        }
      }
    },
    [setStatusNotice],
  );

  const fetchLiveTopology = useCallback(
    async (opts?: {
      signal?: AbortSignal;
      clearNoticeOnSuccess?: boolean;
      showRefreshSpinner?: boolean;
      silentErrors?: boolean;
      targets?: 'both' | 'volumes' | 'networks';
    }) => {
      if (typeof window === 'undefined') {
        return false;
      }
      const ctx = resolveWorkbenchRuntimeContext('dockerctl');
      if (!ctx) {
        return false;
      }
      const targets = opts?.targets ?? 'both';
      const wantVolumes = targets === 'both' || targets === 'volumes';
      const wantNetworks = targets === 'both' || targets === 'networks';
      topologyControllerRef.current?.abort();
      const controller = new AbortController();
      topologyControllerRef.current = controller;
      const onExternalAbort = () => {
        controller.abort();
      };
      if (opts?.signal) {
        if (opts.signal.aborted) {
          controller.abort();
        } else {
          opts.signal.addEventListener('abort', onExternalAbort, { once: true });
        }
      }
      const seq = ++topologySeqRef.current;
      const topoRev = topologyRevision.current;
      const toolbarSeq = opts?.showRefreshSpinner ? ++toolbarRefreshSeqRef.current : null;
      if (toolbarSeq !== null) {
        setRefreshingOverview(true);
      }
      try {
        const volumesPromise = wantVolumes
          ? workbenchApiGet<{ ok?: boolean; volumes?: unknown[]; error?: string }>(
              ctx,
              '/api/volumes',
              { timeoutMs: 8000, signal: controller.signal },
            )
          : null;
        const networksPromise = wantNetworks
          ? workbenchApiGet<{ ok?: boolean; networks?: unknown[]; error?: string }>(
              ctx,
              '/api/networks',
              { timeoutMs: 8000, signal: controller.signal },
            )
          : null;
        const [volRes, netRes] = await Promise.all([volumesPromise, networksPromise]);
        if (controller.signal.aborted || seq !== topologySeqRef.current || !mountedRef.current) {
          return false;
        }
        const errors: string[] = [];
        let nextVolumes: DockerVolumeItem[] | null = null;
        let nextNetworks: DockerNetworkItem[] | null = null;
        if (wantVolumes) {
          if (
            !volRes ||
            !volRes.ok ||
            !volRes.data ||
            volRes.data.ok !== true ||
            !Array.isArray(volRes.data.volumes)
          ) {
            errors.push(
              volRes?.timedOut ? '读取存储卷列表超时' : volRes?.error || '读取存储卷列表失败',
            );
          } else {
            nextVolumes = normalizeDockerVolumesPayload(volRes.data.volumes);
          }
        }
        if (wantNetworks) {
          if (
            !netRes ||
            !netRes.ok ||
            !netRes.data ||
            netRes.data.ok !== true ||
            !Array.isArray(netRes.data.networks)
          ) {
            errors.push(
              netRes?.timedOut ? '读取网络列表超时' : netRes?.error || '读取网络列表失败',
            );
          } else {
            nextNetworks = normalizeDockerNetworksPayload(netRes.data.networks);
          }
        }
        if (topoRev === topologyRevision.current && (nextVolumes !== null || nextNetworks !== null)) {
          topologyRevision.current += 1;
          if (nextVolumes !== null) {
            setVolumes(nextVolumes);
          }
          if (nextNetworks !== null) {
            setNetworks(nextNetworks);
          }
          syncRemoveTopologyTarget(nextVolumes, nextNetworks);
        }
        if (errors.length > 0) {
          if (!opts?.silentErrors) {
            setStatusNotice(`${errors.join('；')}，请稍后重试`);
          }
          return false;
        }
        if (opts?.clearNoticeOnSuccess !== false) {
          setStatusNotice(null);
        }
        return true;
      } finally {
        opts?.signal?.removeEventListener('abort', onExternalAbort);
        if (topologyControllerRef.current === controller) {
          topologyControllerRef.current = null;
        }
        if (toolbarSeq !== null && toolbarSeq === toolbarRefreshSeqRef.current && mountedRef.current) {
          setRefreshingOverview(false);
        }
      }
    },
    [setStatusNotice, syncRemoveTopologyTarget],
  );

  const fetchLiveComposeEngine = useCallback(
    async (opts?: {
      signal?: AbortSignal;
      clearNoticeOnSuccess?: boolean;
      showSpinner?: boolean;
      forceRefresh?: boolean;
    }) => {
      if (typeof window === 'undefined') {
        return false;
      }
      const ctx = resolveWorkbenchRuntimeContext('dockerctl');
      if (!ctx) {
        return false;
      }
      composeEngineControllerRef.current?.abort();
      const controller = new AbortController();
      composeEngineControllerRef.current = controller;
      const onExternalAbort = () => {
        controller.abort();
      };
      if (opts?.signal) {
        if (opts.signal.aborted) {
          controller.abort();
        } else {
          opts.signal.addEventListener('abort', onExternalAbort, { once: true });
        }
      }
      const seq = ++composeEngineSeqRef.current;
      const engRev = composeEngineRevisionRef.current;
      if (opts?.showSpinner) {
        setRefreshingComposeEngine(true);
      }
      try {
        const res = await workbenchApiGet<{ ok?: boolean; composeEngine?: unknown; error?: string }>(
          ctx,
          opts?.forceRefresh ? '/api/compose/engine?refresh=1' : '/api/compose/engine',
          { timeoutMs: 8000, signal: controller.signal },
        );
        if (controller.signal.aborted || seq !== composeEngineSeqRef.current || !mountedRef.current) {
          return false;
        }
        if (!res.ok || !res.data || res.data.ok !== true) {
          setStatusNotice(
            res.timedOut
              ? '探测 Compose 引擎状态超时，请稍后重试'
              : res.error || `探测 Compose 引擎状态失败 (${res.status || '异常'})`,
          );
          return false;
        }
        const nextEng = normalizeDockerComposeEnginePayload(res.data.composeEngine);
        if (!nextEng) {
          setStatusNotice('探测 Compose 引擎状态返回格式异常');
          return false;
        }
        if (engRev === composeEngineRevisionRef.current) {
          composeEngineRevisionRef.current += 1;
          setComposeEngine(nextEng);
        }
        if (opts?.clearNoticeOnSuccess !== false) {
          setStatusNotice(null);
        }
        return true;
      } finally {
        opts?.signal?.removeEventListener('abort', onExternalAbort);
        if (composeEngineControllerRef.current === controller) {
          composeEngineControllerRef.current = null;
        }
        if (seq === composeEngineSeqRef.current && mountedRef.current) {
          setRefreshingComposeEngine(false);
        }
      }
    },
    [setStatusNotice],
  );

  const fetchHostPrivilegeStatus = useCallback(
    async (opts?: {
      signal?: AbortSignal;
      clearNoticeOnSuccess?: boolean;
      reason?: HostPrivSyncReason;
    }): Promise<DockerHostPrivilegeStatus | null> => {
      const reason: HostPrivSyncReason = opts?.reason ?? 'silent';
      if (typeof window === 'undefined') {
        return null;
      }
      if (reason === 'silent' && hostPrivInFlightSeqsRef.current.size > 0) {
        return null;
      }
      const ctx = resolveWorkbenchRuntimeContext('dockerctl');
      if (!ctx) {
        if (reason === 'manual') {
          setStatusNotice(formatBackendUnavailableMessage('刷新宿主级权限状态'));
        }
        return null;
      }
      const seq = ++hostPrivFetchSeqRef.current;
      const hpRev = hostPrivilegeRevisionRef.current;
      const prevState = hostPrivilegeRef.current?.state ?? null;
      hostPrivInFlightSeqsRef.current.add(seq);
      if (reason === 'manual' || reason === 'expiry') {
        setHostPrivSyncUiMode(reason);
      }
      try {
        const res = await workbenchApiGet<{ ok?: boolean; hostPrivilege?: unknown }>(
          ctx,
          '/api/host-privilege',
          { timeoutMs: 5000, signal: opts?.signal },
        );
        if (
          opts?.signal?.aborted ||
          seq !== hostPrivFetchSeqRef.current ||
          hpRev !== hostPrivilegeRevisionRef.current
        ) {
          return null;
        }
        if (!res.ok || !res.data) {
          if (reason === 'manual') {
            setStatusNotice(
              res.timedOut
                ? '刷新宿主级权限状态超时，请稍后重试'
                : res.error || `刷新宿主级权限状态失败 (${res.status || '异常'})`,
            );
          }
          return null;
        }
        const nextHp = normalizeDockerHostPrivilegePayload(res.data.hostPrivilege);
        if (!nextHp) {
          if (reason === 'manual') {
            setStatusNotice('刷新宿主级权限状态返回格式异常');
          }
          return null;
        }
        hostPrivilegeRevisionRef.current += 1;
        applyHostPrivilegeSnapshot(nextHp);

        if (prevState !== nextHp.state && (prevState === 'ENABLED' || nextHp.state === 'ENABLED')) {
          void fetchLiveOverview({ clearNoticeOnSuccess: false });
        }

        if (reason === 'conflict') {
          // Keep the caller's 409 error notice intact while syncing authoritative state.
        } else if (prevState === 'PENDING' && nextHp.state === 'ENABLED') {
          setStatusNotice('检测到宿主级权限已通过 root SSH 批准开启。');
        } else if (prevState === 'PENDING' && nextHp.state === 'DISABLED') {
          if (reason === 'expiry') {
            setStatusNotice('宿主级权限 SSH 授权码已过期，当前维持普通编排模式。');
          } else if (reason === 'silent') {
            setStatusNotice('宿主级权限待审批申请已过期或取消，当前维持普通编排模式。');
          } else if (reason === 'manual') {
            setStatusNotice('当前没有待审批的宿主级权限申请，维持普通编排模式。');
          }
        } else if (reason === 'manual' && nextHp.state === 'PENDING') {
          setStatusNotice(
            `已刷新状态，当前仍等待 root SSH 批准（剩余有效期 ${nextHp.pendingRemainingSec} 秒）。`,
          );
        } else if (opts?.clearNoticeOnSuccess !== false) {
          setStatusNotice(null);
        }
        return nextHp;
      } finally {
        hostPrivInFlightSeqsRef.current.delete(seq);
        if (seq === hostPrivFetchSeqRef.current) {
          setHostPrivSyncUiMode('idle');
        }
      }
    },
    [applyHostPrivilegeSnapshot, fetchLiveOverview, setStatusNotice],
  );

  const activeLogContainer = useMemo(
    () =>
      logContainer
        ? containers.find((item) => item.id === logContainer.id) ?? logContainer
        : null,
    [containers, logContainer],
  );

  useEffect(() => {
    if (
      logFollow &&
      activeLogContainer &&
      activeLogContainer.state !== 'running' &&
      activeLogContainer.state !== 'restarting'
    ) {
      setLogFollow(false);
      setStatusNotice('容器已停止运行，已自动停止日志实时跟随。');
    }
  }, [activeLogContainer, logFollow, setStatusNotice]);

  useEffect(() => {
    if (!logContainer) {
      logControllerRef.current?.abort();
      logControllerRef.current = null;
      logSinceRef.current = null;
      logInitialLoadingRef.current = false;
      setLiveLogsState(EMPTY_DOCKER_LOGS_SESSION_STATE);
      setLiveLogsLoading(false);
      return;
    }
    if (typeof window === 'undefined') {
      setLiveLogsState({
        lines: [],
        error: '尚未连接到容器实时日志接口，暂无法读取容器日志。',
        truncated: false,
        possibleGap: false,
      });
      setLiveLogsLoading(false);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setLiveLogsState({
        lines: [],
        error: '尚未连接到容器实时日志接口，暂无法读取容器日志。',
        truncated: false,
        possibleGap: false,
      });
      setLiveLogsLoading(false);
      return;
    }
    logControllerRef.current?.abort();
    const controller = new AbortController();
    logControllerRef.current = controller;
    logSinceRef.current = null;
    logConsecutiveErrorsRef.current = 0;
    logPinnedToBottomRef.current = true;
    logInitialLoadingRef.current = true;
    setLiveLogsLoading(true);
    setLiveLogsState(EMPTY_DOCKER_LOGS_SESSION_STATE);
    // Always request timestamps internally so follow deduplication distinguishes
    // identical log lines emitted at different times; logTimestamps only controls display.
    const logsPath = buildDockerLogsApiPath(logContainer.id, {
      tail: logTail,
      timestamps: true,
    });
    void workbenchApiGet<{
      ok?: boolean;
      logs?: string;
      truncated?: boolean;
      fetchedAt?: string;
      error?: string;
    }>(ctx, logsPath, {
      timeoutMs: 6000,
      signal: controller.signal,
    }).then((res) => {
      if (controller.signal.aborted) {
        return;
      }
      logInitialLoadingRef.current = false;
      setLiveLogsLoading(false);
      if (!res.ok || !res.data || res.data.ok !== true) {
        setLiveLogsState({
          lines: [],
          error: res.timedOut
            ? '读取容器实时日志超时，请稍后重试。'
            : res.error || '读取容器实时日志失败，请稍后重试。',
          truncated: false,
          possibleGap: false,
        });
        return;
      }
      const nextLines = splitDockerLogLines(
        typeof res.data.logs === 'string' ? res.data.logs : '',
      ).slice(-DOCKER_LOG_MAX_LINES);
      setLiveLogsState({
        lines: nextLines,
        error: null,
        truncated: Boolean(res.data.truncated),
        possibleGap: false,
      });
      if (typeof res.data.fetchedAt === 'string' && res.data.fetchedAt.trim()) {
        logSinceRef.current = res.data.fetchedAt.trim();
      }
    });
    return () => {
      controller.abort();
      if (logControllerRef.current === controller) {
        logControllerRef.current = null;
      }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Keyed on logContainer?.id so container object refresh does not restart log loading.
  }, [logContainer?.id, logTail, logRefreshNonce]);

  useEffect(() => {
    if (!logContainer || !logFollow || typeof window === 'undefined') {
      if (logPollTimerRef.current !== null && typeof window !== 'undefined') {
        window.clearTimeout(logPollTimerRef.current);
        logPollTimerRef.current = null;
      }
      logFollowControllerRef.current?.abort();
      logFollowControllerRef.current = null;
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setLogFollow(false);
      return;
    }
    let cancelled = false;

    const scheduleNext = () => {
      if (cancelled) {
        return;
      }
      logPollTimerRef.current = window.setTimeout(() => {
        logPollTimerRef.current = null;
        if (cancelled) {
          return;
        }
        if (logInitialLoadingRef.current) {
          scheduleNext();
          return;
        }
        const pollController = new AbortController();
        logFollowControllerRef.current?.abort();
        logFollowControllerRef.current = pollController;
        const usedSince = logSinceRef.current;
        const pollPath = buildDockerLogsApiPath(logContainer.id, {
          tail: logTail,
          timestamps: true,
          since: usedSince,
        });
        void workbenchApiGet<{
          ok?: boolean;
          logs?: string;
          truncated?: boolean;
          fetchedAt?: string;
          error?: string;
        }>(ctx, pollPath, {
          timeoutMs: 6000,
          signal: pollController.signal,
        }).then((res) => {
          if (cancelled || pollController.signal.aborted) {
            return;
          }
          if (!res.ok || !res.data || res.data.ok !== true) {
            logConsecutiveErrorsRef.current += 1;
            if (
              res.status === 404 ||
              logConsecutiveErrorsRef.current >= DOCKER_LOG_MAX_CONSECUTIVE_ERRORS
            ) {
              setLogFollow(false);
              setStatusNotice('日志实时跟随连续请求失败，已自动停止。');
              return;
            }
            scheduleNext();
            return;
          }
          logConsecutiveErrorsRef.current = 0;
          if (typeof res.data.fetchedAt === 'string' && res.data.fetchedAt.trim()) {
            logSinceRef.current = res.data.fetchedAt.trim();
          }
          if (typeof res.data.logs === 'string' && res.data.logs.trim()) {
            const outputEl = logOutputRef.current;
            if (outputEl) {
              const distanceFromBottom =
                outputEl.scrollHeight - outputEl.scrollTop - outputEl.clientHeight;
              logPinnedToBottomRef.current = distanceFromBottom <= 48;
            }
          }
          const parsedTailLimit = Number.parseInt(logTail, 10);
          setLiveLogsState((prev) =>
            applyDockerLogsPollSuccess(
              prev,
              { logs: res.data?.logs, truncated: res.data?.truncated },
              {
                maxLines: DOCKER_LOG_MAX_LINES,
                tailLimit: usedSince ? parsedTailLimit : undefined,
              },
            ),
          );
          scheduleNext();
        });
      }, DOCKER_LOG_POLL_INTERVAL_MS);
    };

    scheduleNext();
    return () => {
      cancelled = true;
      if (logPollTimerRef.current !== null) {
        window.clearTimeout(logPollTimerRef.current);
        logPollTimerRef.current = null;
      }
      logFollowControllerRef.current?.abort();
      logFollowControllerRef.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Keyed on logContainer?.id so container object refresh does not restart log follow polling.
  }, [logContainer?.id, logFollow, logTail, logRefreshNonce, setStatusNotice]);

  const displayedLogsLines = useMemo(
    () => formatDockerLogLines(liveLogsLines, logTimestamps),
    [liveLogsLines, logTimestamps],
  );

  const filteredLogs = useMemo(
    () => filterDockerLogLines(displayedLogsLines, logQuery),
    [displayedLogsLines, logQuery],
  );

  const canExportLogs = canExportDockerLogs({
    loading: liveLogsLoading,
    error: liveLogsError,
    filteredLineCount: filteredLogs.lines.length,
  });

  useEffect(() => {
    if (!logFollow || !logPinnedToBottomRef.current) {
      return;
    }
    const outputEl = logOutputRef.current;
    if (outputEl) {
      outputEl.scrollTop = outputEl.scrollHeight;
    }
  }, [filteredLogs.lines, logFollow]);

  const handleLogsScroll = useCallback(() => {
    const outputEl = logOutputRef.current;
    if (!outputEl) {
      return;
    }
    const distanceFromBottom =
      outputEl.scrollHeight - outputEl.scrollTop - outputEl.clientHeight;
    logPinnedToBottomRef.current = distanceFromBottom <= 48;
  }, []);

  const handleCopyLogs = useCallback(async () => {
    if (filteredLogs.lines.length === 0) {
      return;
    }
    const copied = await copyTextToClipboard(filteredLogs.lines.join('\n'), {
      restoreFocusOnFailure: true,
    });
    setStatusNotice(
      copied
        ? `已复制 ${filteredLogs.lines.length} 行容器日志到剪贴板。`
        : '复制容器日志失败，请手动选中复制。',
    );
  }, [filteredLogs.lines, setStatusNotice]);

  const handleDownloadLogs = useCallback(() => {
    if (!logContainer || filteredLogs.lines.length === 0) {
      return;
    }
    const filename = formatDockerLogFilename(logContainer.name);
    const blob = new Blob([filteredLogs.lines.join('\n') + '\n'], {
      type: 'text/plain;charset=utf-8',
    });
    const ok = triggerBrowserBlobDownload(blob, filename);
    setStatusNotice(
      ok
        ? `已开始导出日志文件 ${filename}。`
        : '导出日志文件失败，请检查浏览器下载权限。',
    );
  }, [filteredLogs.lines, logContainer, setStatusNotice]);

  // Probe live backend /api/overview when mounted under valid standalone/gateway route
  useEffect(() => {
    if (typeof window === 'undefined') {
      return;
    }
    const controller = new AbortController();
    void fetchLiveOverview({ signal: controller.signal });
    return () => {
      controller.abort();
    };
  }, [fetchLiveOverview]);

  const sortedImages = useMemo(
    () => sortDockerImages(images, imageSort),
    [images, imageSort],
  );

  const toggleSelectContainer = (id: string) => {
    setSelectedIds((prev) =>
      prev.includes(id) ? prev.filter((item) => item !== id) : [...prev, id],
    );
  };

  const recordIncomingOperation = useCallback((op: OperationSnapshot) => {
    trackActiveOperation(op);
    sessionOpIdsRef.current.add(op.operationId);
    if (!isOperationActive(op) || trackedOpIdsRef.current.has(op.operationId)) {
      setOperations((prev) => mergeOperationSnapshot(prev, op));
    }
    scheduleNotificationRefresh();
  }, [scheduleNotificationRefresh, trackActiveOperation]);

  useEffect(() => {
    if (!hasTrackedOperations || typeof window === 'undefined') {
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      return;
    }
    let cancelled = false;
    let timerId: number | null = null;
    const controller = new AbortController();

    const pollOnce = async () => {
      if (cancelled || controller.signal.aborted) {
        return;
      }
      const details = await Promise.all(Array.from(trackedOpIdsRef.current, async (id) => {
        const res = await workbenchApiGet<Record<string, unknown>>(
          ctx,
          `/api/operations?id=${encodeURIComponent(id)}`,
          { timeoutMs: 8000, signal: controller.signal },
        );
        return { id, res };
      }));
      if (cancelled || controller.signal.aborted) {
        return;
      }
      const updates = new Map<string, OperationSnapshot | null>();
      let refreshScope: 'none' | 'images' | 'compose_engine' | 'overview' = 'none';
      const mergeRefreshScope = (
        current: 'none' | 'images' | 'compose_engine' | 'overview',
        next: 'images' | 'compose_engine' | 'overview',
      ): 'images' | 'compose_engine' | 'overview' => (current === 'none' || current === next ? next : 'overview');
      let notifRefreshNeeded = false;
      let terminalNotifRefreshNeeded = false;
      for (const { id, res } of details) {
        if (res.status === 404 && res.errorCode === 'OPERATION_NOT_FOUND') {
          trackedOpIdsRef.current.delete(id);
          pendingOpContextRef.current.delete(id);
          updates.set(id, null);
          setStatusNotice('后台任务记录已过期，无法取得最终状态');
          refreshScope = mergeRefreshScope(refreshScope, 'overview');
          terminalNotifRefreshNeeded = true;
          continue;
        }
        const operation = res.ok ? normalizeOperationSnapshot(res.data) : null;
        if (!operation || operation.operationId !== id) {
          continue;
        }
        updates.set(id, operation);
        if (isOperationActive(operation)) {
          if (notifActiveCountRef.current === 0) {
            notifRefreshNeeded = true;
          }
          continue;
        }
        trackedOpIdsRef.current.delete(id);
        terminalNotifRefreshNeeded = true;
        const pendingCtx = pendingOpContextRef.current.get(operation.operationId);
        pendingOpContextRef.current.delete(operation.operationId);
        if (operation.operationStatus === 'succeeded') {
          if (operation.kind === 'pull_image') {
            refreshScope = mergeRefreshScope(refreshScope, 'images');
            setStatusNotice(`已完成镜像拉取：${operation.target}`);
          } else if (operation.kind === 'container_upgrade') {
            refreshScope = mergeRefreshScope(refreshScope, 'overview');
            const rawRes =
              res.data && typeof res.data.result === 'object' && res.data.result !== null
                ? (res.data.result as Record<string, unknown>)
                : null;
            const summary =
              rawRes && typeof rawRes.healthVerificationSummary === 'string' && rawRes.healthVerificationSummary.trim()
                ? rawRes.healthVerificationSummary.trim()
                : operation.detail || `容器 ${operation.target} 升级完成`;
            setStatusNotice(summary);
          } else if (operation.kind === 'compose_up') {
            if (pendingCtx?.submittedDraft) {
              const submitted = pendingCtx.submittedDraft;
              setComposeDraft((prev) => reconcileComposeDraftAfterDeploy(prev, submitted));
            }
            refreshScope = mergeRefreshScope(refreshScope, 'overview');
            setStatusNotice(`已验证并部署 Compose 编排栈：${operation.target}`);
          } else if (operation.kind === 'compose_pull') {
            refreshScope = mergeRefreshScope(refreshScope, 'overview');
            setStatusNotice(`已完成 Compose 编排栈拉取与更新：${operation.target}`);
          } else if (operation.kind === 'compose_down') {
            refreshScope = mergeRefreshScope(refreshScope, 'overview');
            setStatusNotice(`已停止并清理 Compose 编排栈：${operation.target}（数据卷已保留）`);
          } else if (operation.kind === 'compose_engine_install') {
            refreshScope = mergeRefreshScope(refreshScope, 'compose_engine');
            setComposeCustomOpen(false);
            setStatusNotice('已完成受管 Compose 引擎在线安装与校验');
          } else {
            refreshScope = mergeRefreshScope(refreshScope, 'overview');
          }
        } else if (
          operation.errorCode === 'HOST_PRIVILEGE_CONFIRM_REQUIRED' &&
          (operation.kind === 'compose_up' ||
            operation.kind === 'compose_pull' ||
            operation.kind === 'compose_engine_install')
        ) {
          const fallbackKind =
            operation.kind === 'compose_engine_install'
              ? 'compose_engine_install'
              : operation.kind === 'compose_pull'
                ? 'compose_pull'
                : 'compose_up';
          const confirmPayload = parseHostPrivilegeConfirmPayload(res.data, fallbackKind);
          if (
            confirmPayload && (!pendingCtx?.confirmHostPrivilege ||
              needsNewComposeDigestConfirmation(confirmPayload, pendingCtx.confirmedSha256)) &&
            (operation.kind === 'compose_engine_install' ||
              operation.kind === 'compose_pull' ||
              pendingCtx?.yaml)
          ) {
            setHostPrivConfirm({
              payload: confirmPayload,
              stackName: pendingCtx?.stackName ?? operation.target,
              yaml: pendingCtx?.yaml,
              envPayload: pendingCtx?.envPayload,
              submittedDraft: pendingCtx?.submittedDraft,
              customUrl: pendingCtx?.customUrl,
              customSha256: pendingCtx?.customSha256,
            });
            setStatusNotice(
              operation.kind === 'compose_engine_install'
                ? '自定义 Compose 二进制不属于官方可信摘要，请核对弹窗详情并确认后继续'
                : '检测到高权限 Compose 能力，请核对风险弹窗并确认后执行',
            );
          } else {
            setStatusNotice(operation.error || '后台操作需要宿主级权限二次确认');
          }
        } else {
          if (operation.kind === 'pull_image') {
            refreshScope = mergeRefreshScope(refreshScope, 'images');
          } else if (operation.kind === 'compose_engine_install') {
            refreshScope = mergeRefreshScope(refreshScope, 'compose_engine');
          } else {
            refreshScope = mergeRefreshScope(refreshScope, 'overview');
          }
          setStatusNotice(operation.error || '后台任务未完成');
        }
      }
      if (updates.size > 0) {
        setOperations((prev) => mergeOperationDetails(prev, updates));
      }
      if (terminalNotifRefreshNeeded) {
        scheduleNotificationRefresh();
      } else if (notifRefreshNeeded) {
        void refreshNotifications();
      }
      if (refreshScope === 'images') {
        await fetchLiveImages({ clearNoticeOnSuccess: false, signal: controller.signal });
      } else if (refreshScope === 'compose_engine') {
        await fetchLiveComposeEngine({ clearNoticeOnSuccess: false, signal: controller.signal });
      } else if (refreshScope === 'overview') {
        await fetchLiveOverview({ clearNoticeOnSuccess: false, signal: controller.signal });
      }
      if (cancelled) {
        return;
      }
      if (trackedOpIdsRef.current.size > 0) {
        timerId = window.setTimeout(() => {
          void pollOnce();
        }, OPERATION_POLL_INTERVAL_MS);
      } else {
        setHasTrackedOperations(false);
      }
    };

    timerId = window.setTimeout(() => {
      void pollOnce();
    }, OPERATION_POLL_INTERVAL_MS);

    return () => {
      cancelled = true;
      controller.abort();
      if (timerId !== null) {
        window.clearTimeout(timerId);
      }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing DockerWorkbench operation polling effect deps; defer semantic review to dedicated follow-up.
  }, [fetchLiveComposeEngine, fetchLiveImages, fetchLiveOverview, hasTrackedOperations, refreshNotifications, scheduleNotificationRefresh]);

  const activePullOrComposeOp = useMemo(
    () =>
      findConflictingOperation(operations, {
        kinds: ['pull_image', 'compose_up', 'compose_pull', 'compose_down', 'container_upgrade'],
      }),
    [operations],
  );
  const activeComposeEngineOp = useMemo(
    () => findConflictingOperation(operations, { kinds: ['compose_engine_install'] }),
    [operations],
  );

  const handleCopySshCommand = async (cmdText: string, label: string) => {
    const cleanCmd = cmdText.trim();
    if (!cleanCmd) {
      setStatusNotice(`当前没有可复制的${label}，请先刷新状态`);
      return;
    }
    const copied = await copyTextToClipboard(cleanCmd, { focusAnchor: hostPrivBannerRef.current });
    if (copied) {
      setStatusNotice(`已复制${label}到剪贴板，请在 root SSH 终端执行`);
      return;
    }
    setStatusNotice(`请手动复制${label}：${cleanCmd}`);
  };

  // Drive live 3s / 1s confirmation countdown and 300s challenge expiry independently per open dialog
  useEffect(() => {
    if (
      typeof window === 'undefined' ||
      !hostPrivRequestModal.open ||
      hostPrivRequestModal.loading ||
      !hostPrivRequestModal.challenge ||
      hostPrivRequestModal.invalidated ||
      hostPrivRequestModal.expired
    ) {
      return undefined;
    }
    const { countdownEndMs, expireAtMs } = hostPrivRequestModal;
    const syncTick = () => {
      const nowMs = Date.now();
      const nextCountdown = computeChallengeRemainingSec(nowMs, countdownEndMs);
      const nextExpired = nowMs >= expireAtMs;
      setHostPrivRequestModal((prev) => {
        if (!prev.open || prev.invalidated || prev.expired) {
          return prev;
        }
        if (nextExpired) {
          return {
            ...prev,
            expired: true,
            countdownRemainingSec: 0,
            error:
              prev.error ??
              '本次申请确认已超过 300 秒有效期，请求已自动作废，请关闭弹窗后重新发起申请。',
          };
        }
        if (prev.countdownRemainingSec === nextCountdown) {
          return prev;
        }
        return { ...prev, countdownRemainingSec: nextCountdown };
      });
    };
    syncTick();
    const timerId = window.setInterval(syncTick, 200);
    return () => window.clearInterval(timerId);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing host-privilege request modal countdown effect deps; defer auth/security semantics to dedicated review.
  }, [
    hostPrivRequestModal.open,
    hostPrivRequestModal.loading,
    hostPrivRequestModal.challenge,
    hostPrivRequestModal.countdownEndMs,
    hostPrivRequestModal.expireAtMs,
    hostPrivRequestModal.invalidated,
    hostPrivRequestModal.expired,
  ]);

  useEffect(() => {
    if (
      typeof window === 'undefined' ||
      !hostPrivRevokeModal.open ||
      hostPrivRevokeModal.loading ||
      !hostPrivRevokeModal.challenge ||
      hostPrivRevokeModal.invalidated ||
      hostPrivRevokeModal.expired
    ) {
      return undefined;
    }
    const { countdownEndMs, expireAtMs } = hostPrivRevokeModal;
    const syncTick = () => {
      const nowMs = Date.now();
      const nextCountdown = computeChallengeRemainingSec(nowMs, countdownEndMs);
      const nextExpired = nowMs >= expireAtMs;
      setHostPrivRevokeModal((prev) => {
        if (!prev.open || prev.invalidated || prev.expired) {
          return prev;
        }
        if (nextExpired) {
          return {
            ...prev,
            expired: true,
            countdownRemainingSec: 0,
            error:
              prev.error ??
              '本次确认已超过 300 秒有效期，操作凭证已作废，请关闭弹窗后重新打开。',
          };
        }
        if (prev.countdownRemainingSec === nextCountdown) {
          return prev;
        }
        return { ...prev, countdownRemainingSec: nextCountdown };
      });
    };
    syncTick();
    const timerId = window.setInterval(syncTick, 200);
    return () => window.clearInterval(timerId);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Preserve existing host-privilege revoke modal countdown effect deps; defer auth/security semantics to dedicated review.
  }, [
    hostPrivRevokeModal.open,
    hostPrivRevokeModal.loading,
    hostPrivRevokeModal.challenge,
    hostPrivRevokeModal.countdownEndMs,
    hostPrivRevokeModal.expireAtMs,
    hostPrivRevokeModal.invalidated,
    hostPrivRevokeModal.expired,
  ]);

  const refreshHostPrivilegeOnConflict = (errorCode: string | null | undefined) => {
    if (isHostPrivilegeStateConflict(errorCode)) {
      void fetchHostPrivilegeStatus({ clearNoticeOnSuccess: false, reason: 'conflict' });
    }
  };

  // Local 1-second visual countdown anchored to snapshot receivedAtMs + pendingRemainingSec (zero network ticks)
  useEffect(() => {
    if (
      typeof window === 'undefined' ||
      hostPrivilege?.state !== 'PENDING' ||
      !hostPrivilege.pendingCode ||
      hostPrivPendingDeadlineMs === null
    ) {
      return undefined;
    }
    const activeCode = hostPrivilege.pendingCode;
    const deadlineMs = hostPrivPendingDeadlineMs;
    let timerId: number | null = null;
    const syncCountdown = () => {
      const nextSec = computeHostPrivilegePendingRemainingSec(Date.now(), deadlineMs);
      setHostPrivPendingRemainingSec((prev) => (prev === nextSec ? prev : nextSec));
      if (nextSec <= 0) {
        if (timerId !== null) {
          window.clearInterval(timerId);
          timerId = null;
        }
        if (hostPrivExpiredSyncCodeRef.current !== activeCode) {
          hostPrivExpiredSyncCodeRef.current = activeCode;
          void fetchHostPrivilegeStatus({ clearNoticeOnSuccess: false, reason: 'expiry' });
        }
      }
    };
    syncCountdown();
    if (computeHostPrivilegePendingRemainingSec(Date.now(), deadlineMs) > 0) {
      timerId = window.setInterval(syncCountdown, 1000);
    }
    return () => {
      if (timerId !== null) {
        window.clearInterval(timerId);
      }
    };
  }, [
    fetchHostPrivilegeStatus,
    hostPrivPendingDeadlineMs,
    hostPrivilege?.pendingCode,
    hostPrivilege?.state,
  ]);

  // Low-frequency periodic calibration (30s, paused while hidden) + throttled focus sync
  const isPendingCountingDown =
    hostPrivilege?.state === 'PENDING' &&
    Boolean(hostPrivilege.pendingCode) &&
    hostPrivPendingDeadlineMs !== null &&
    hostPrivPendingRemainingSec > 0;
  useEffect(() => {
    if (typeof window === 'undefined' || !isPendingCountingDown) {
      return undefined;
    }
    const maybeCalibrate = (minElapsedMs: number) => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
        return;
      }
      if (hostPrivInFlightSeqsRef.current.size > 0) {
        return;
      }
      if (Date.now() - hostPrivLastSyncAtRef.current < minElapsedMs) {
        return;
      }
      void fetchHostPrivilegeStatus({ clearNoticeOnSuccess: false, reason: 'silent' });
    };
    const intervalId = window.setInterval(
      () => maybeCalibrate(HOST_PRIVILEGE_PENDING_CALIBRATION_INTERVAL_MS - 1000),
      HOST_PRIVILEGE_PENDING_CALIBRATION_INTERVAL_MS,
    );
    const handleVisibilityOrFocus = () => {
      maybeCalibrate(HOST_PRIVILEGE_PENDING_FOCUS_COOLDOWN_MS);
    };
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', handleVisibilityOrFocus);
    }
    window.addEventListener('focus', handleVisibilityOrFocus);
    return () => {
      window.clearInterval(intervalId);
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', handleVisibilityOrFocus);
      }
      window.removeEventListener('focus', handleVisibilityOrFocus);
    };
  }, [fetchHostPrivilegeStatus, isPendingCountingDown]);

  const handleOpenHostPrivilegeRequestModal = async () => {
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage('申请开启宿主级权限模式'));
      return;
    }
    const seq = ++hpRequestSeqRef.current;
    requestConfirmSentRef.current = false;
    setHostPrivRequestModal({
      ...createClosedRequestModalState(),
      open: true,
      loading: true,
      countdownRemainingSec: HOST_PRIVILEGE_REQUEST_COUNTDOWN_SEC,
    });
    const res = await workbenchApiPost<{ ok?: boolean; challenge?: unknown }>(
      ctx,
      '/api/host-privilege/request/init',
      {},
    );
    const challenge =
      res.ok && res.data
        ? normalizeDockerHostPrivilegeChallenge(res.data.challenge, 'request')
        : null;
    if (hpRequestSeqRef.current !== seq) {
      if (challenge) {
        void workbenchApiPost(
          ctx,
          '/api/host-privilege/request/cancel',
          buildHostPrivilegeChallengeTriplet(challenge),
        );
      }
      return;
    }
    if (!res.ok || !challenge) {
      refreshHostPrivilegeOnConflict(res.errorCode);
      setHostPrivRequestModal((prev) => ({
        ...prev,
        loading: false,
        invalidated: true,
        countdownRemainingSec: 0,
        error: res.error || '发起宿主级权限申请失败，请关闭弹窗后重试。',
      }));
      return;
    }
    const receivedAtMs = Date.now();
    const delaySec = Math.max(HOST_PRIVILEGE_REQUEST_COUNTDOWN_SEC, Math.ceil(challenge.minDelaySec));
    setHostPrivRequestModal((prev) => ({
      ...prev,
      loading: false,
      challenge,
      countdownEndMs: receivedAtMs + delaySec * 1000,
      expireAtMs: receivedAtMs + Math.max(1, challenge.ttlSec) * 1000,
      countdownRemainingSec: delaySec,
      expired: false,
      invalidated: false,
      error: null,
    }));
  };

  const handleCloseHostPrivRequestModal = () => {
    const closingChallenge = hostPrivRequestModal.challenge;
    const shouldVoidOnBackend = Boolean(
      closingChallenge && !hostPrivRequestModal.invalidated && !hostPrivRequestModal.expired,
    );
    hpRequestSeqRef.current += 1;
    requestConfirmSentRef.current = false;
    setHostPrivRequestModal(createClosedRequestModalState());
    if (shouldVoidOnBackend && closingChallenge) {
      const ctx = resolveWorkbenchRuntimeContext('dockerctl');
      if (ctx) {
        void workbenchApiPost(
          ctx,
          '/api/host-privilege/request/cancel',
          buildHostPrivilegeChallengeTriplet(closingChallenge),
        );
      }
    }
  };

  const handleHostPrivRequestCheckboxChange = async (nextChecked: boolean) => {
    if (
      hostPrivRequestModal.loading ||
      hostPrivRequestModal.invalidated ||
      hostPrivRequestModal.expired ||
      hostPrivRequestModal.confirmSending ||
      hostPrivRequestModal.submitting
    ) {
      return;
    }
    setHostPrivRequestModal((prev) => ({
      ...prev,
      checkboxChecked: nextChecked,
      error: null,
    }));
    if (!nextChecked || requestConfirmSentRef.current) {
      return;
    }
    const activeChallenge = hostPrivRequestModal.challenge;
    if (!activeChallenge) {
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      return;
    }
    requestConfirmSentRef.current = true;
    const activeSeq = hpRequestSeqRef.current;
    setHostPrivRequestModal((prev) => ({
      ...prev,
      checkboxChecked: true,
      confirmSending: true,
      error: null,
    }));
    const res = await workbenchApiPost<{ ok?: boolean; confirmed?: boolean }>(
      ctx,
      '/api/host-privilege/request/confirm',
      {
        ...buildHostPrivilegeChallengeTriplet(activeChallenge),
        confirmed: true,
      },
    );
    if (hpRequestSeqRef.current !== activeSeq) {
      return;
    }
    if (!res.ok) {
      refreshHostPrivilegeOnConflict(res.errorCode);
      const invalidated = isHostPrivilegeChallengeInvalidatedError(res.errorCode);
      if (!invalidated) {
        requestConfirmSentRef.current = false;
      }
      setHostPrivRequestModal((prev) => ({
        ...prev,
        checkboxChecked: invalidated ? prev.checkboxChecked : false,
        confirmSending: false,
        confirmAcked: false,
        invalidated: prev.invalidated || invalidated,
        error:
          res.error ||
          (invalidated
            ? '确认知情记录未能同步到服务端，当前申请已无法继续，请关闭弹窗后重新发起申请。'
            : '确认知情记录未能同步到服务端，请重新勾选重试。'),
      }));
      return;
    }
    if (res.data?.confirmed === false) {
      requestConfirmSentRef.current = false;
      setHostPrivRequestModal((prev) => ({
        ...prev,
        checkboxChecked: false,
        confirmSending: false,
        confirmAcked: false,
        error: '服务端未确认风险提示，请重新勾选重试。',
      }));
      return;
    }
    setHostPrivRequestModal((prev) => ({
      ...prev,
      confirmSending: false,
      confirmAcked: true,
      error: null,
    }));
  };

  const handleSubmitHostPrivilegeRequest = async () => {
    if (
      !canSubmitHostPrivilegeRequest({
        hasChallenge: Boolean(hostPrivRequestModal.challenge),
        invalidated: hostPrivRequestModal.invalidated,
        expired: hostPrivRequestModal.expired,
        countdownRemainingSec: hostPrivRequestModal.countdownRemainingSec,
        checkboxChecked: hostPrivRequestModal.checkboxChecked,
        confirmAcked: hostPrivRequestModal.confirmAcked,
        confirmSending: hostPrivRequestModal.confirmSending,
        submitting: hostPrivRequestModal.submitting,
      })
    ) {
      return;
    }
    const activeChallenge = hostPrivRequestModal.challenge;
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx || !activeChallenge) {
      return;
    }
    const activeSeq = hpRequestSeqRef.current;
    setHostPrivRequestModal((prev) => ({ ...prev, submitting: true, error: null }));
    const res = await workbenchApiPost<{ ok?: boolean; hostPrivilege?: unknown }>(
      ctx,
      '/api/host-privilege/request',
      buildHostPrivilegeChallengeTriplet(activeChallenge),
    );
    if (hpRequestSeqRef.current !== activeSeq) {
      return;
    }
    if (!res.ok || !res.data) {
      const isInv = isHostPrivilegeChallengeInvalidatedError(res.errorCode);
      refreshHostPrivilegeOnConflict(res.errorCode);
      setHostPrivRequestModal((prev) => ({
        ...prev,
        submitting: false,
        invalidated: prev.invalidated || isInv,
        error: isInv
          ? res.error || '本次申请凭证已失效或过期，当前请求已作废，请关闭弹窗后重新发起。'
          : res.error || '提交宿主级权限开启申请失败，请稍后重试。',
      }));
      return;
    }
    const nextHp = normalizeDockerHostPrivilegePayload(res.data.hostPrivilege);
    hpRequestSeqRef.current += 1;
    requestConfirmSentRef.current = false;
    setHostPrivRequestModal(createClosedRequestModalState());
    if (nextHp) {
      hostPrivilegeRevisionRef.current += 1;
      applyHostPrivilegeSnapshot(nextHp);
      setHostPrivPanelOpen(true);
      if (nextHp.state === 'PENDING') {
        setHostPrivRevealSeq((prev) => prev + 1);
        setStatusNotice(
          nextHp.pendingCode
            ? `已生成一次性授权码 ${nextHp.pendingCode}（10 分钟内有效），请在顶部高亮栏复制 SSH 命令完成授权。`
            : '已提交宿主级权限申请，请在顶部高亮栏查看并复制 SSH 命令完成授权。',
        );
      } else {
        setStatusNotice('宿主级权限状态已更新。');
      }
    } else {
      setStatusNotice('宿主级权限申请已提交，正在刷新最新状态…');
      void fetchLiveOverview({ clearNoticeOnSuccess: false });
    }
  };

  useEffect(() => {
    if (
      hostPrivRevealSeq <= 0 ||
      hostPrivRevealSeq === lastHandledRevealSeqRef.current ||
      hostPrivilege?.state !== 'PENDING' ||
      hostPrivRequestModal.open ||
      typeof window === 'undefined'
    ) {
      return undefined;
    }
    let cancelled = false;
    let highlightTimer: number | null = null;
    let cleanupAnimListener: (() => void) | null = null;
    const rafId = window.requestAnimationFrame(() => {
      if (cancelled) {
        return;
      }
      const bannerEl = hostPrivBannerRef.current;
      if (!bannerEl) {
        return;
      }
      // Mark consumed only when rAF actually executes so cancelled/remounted setups do not drop the scroll.
      lastHandledRevealSeqRef.current = hostPrivRevealSeq;
      // Focus with preventScroll before measuring/scrolling so scrollTo always has the final say on position
      // (avoiding permanent sticky-topbar occlusion on legacy WebViews that ignore FocusOptions).
      try {
        bannerEl.focus({ preventScroll: true });
      } catch {
        // Do not fall back to parameterless focus(), which would force a native jump scroll.
      }
      const reducedMotion = prefersReducedMotion();
      const behavior: ScrollBehavior = reducedMotion ? 'auto' : 'smooth';
      const measureStickyTopbarHeight = (root: HTMLElement | null): number => {
        const topbar = root?.querySelector<HTMLElement>('.hg-topbar');
        if (!topbar) {
          return 0;
        }
        const pos = window.getComputedStyle?.(topbar)?.position;
        if (pos && pos !== 'sticky' && pos !== 'fixed') {
          return 0;
        }
        return topbar.getBoundingClientRect().height;
      };
      const scrollContainer = bannerEl.closest<HTMLElement>('[data-hg-scroll-container="true"]');
      if (scrollContainer) {
        const containerTop = scrollContainer.getBoundingClientRect().top;
        const targetTop = computeScrollTargetTop({
          elementTop: bannerEl.getBoundingClientRect().top,
          containerTop,
          currentScrollTop: scrollContainer.scrollTop,
          stickyHeaderHeight: measureStickyTopbarHeight(scrollContainer),
          gapPx: 14,
        });
        if (typeof scrollContainer.scrollTo === 'function') {
          try {
            scrollContainer.scrollTo({ top: targetTop, behavior });
          } catch {
            scrollContainer.scrollTop = targetTop;
          }
        } else {
          scrollContainer.scrollTop = targetTop;
        }
      } else {
        const currentY =
          window.scrollY ?? window.pageYOffset ?? document.documentElement?.scrollTop ?? 0;
        const targetTop = computeScrollTargetTop({
          elementTop: bannerEl.getBoundingClientRect().top,
          containerTop: 0,
          currentScrollTop: currentY,
          stickyHeaderHeight: measureStickyTopbarHeight(
            bannerEl.closest<HTMLElement>('.hg-app-shell'),
          ),
          gapPx: 14,
        });
        try {
          window.scrollTo({ top: targetTop, behavior });
        } catch {
          window.scrollTo(0, targetTop);
        }
      }
      if (!reducedMotion) {
        setHostPrivBannerHighlighted(true);
        const finishHighlight = () => {
          if (highlightTimer !== null) {
            window.clearTimeout(highlightTimer);
            highlightTimer = null;
          }
          cleanupAnimListener?.();
          cleanupAnimListener = null;
          setHostPrivBannerHighlighted(false);
        };
        const onAnimEnd = (event: AnimationEvent) => {
          if (event.target === bannerEl && event.animationName === 'hg-warn-banner-arrive') {
            finishHighlight();
          }
        };
        bannerEl.addEventListener('animationend', onAnimEnd);
        cleanupAnimListener = () => bannerEl.removeEventListener('animationend', onAnimEnd);
        highlightTimer = window.setTimeout(finishHighlight, 1350);
      }
    });
    return () => {
      cancelled = true;
      window.cancelAnimationFrame(rafId);
      cleanupAnimListener?.();
      if (highlightTimer !== null) {
        window.clearTimeout(highlightTimer);
      }
      setHostPrivBannerHighlighted(false);
    };
  }, [hostPrivRevealSeq, hostPrivilege?.state, hostPrivRequestModal.open]);

  const handleOpenHostPrivilegeRevokeModal = async (triggerElementId?: string) => {
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage('关闭宿主级权限模式'));
      return;
    }
    const seq = ++hpRevokeSeqRef.current;
    setHostPrivRevokeModal({
      ...createClosedRevokeModalState(),
      open: true,
      loading: true,
      countdownRemainingSec: HOST_PRIVILEGE_REVOKE_COUNTDOWN_SEC,
      triggerElementId,
    });
    const res = await workbenchApiPost<{ ok?: boolean; challenge?: unknown }>(
      ctx,
      '/api/host-privilege/revoke/init',
      {},
    );
    const challenge =
      res.ok && res.data
        ? normalizeDockerHostPrivilegeChallenge(res.data.challenge, 'revoke')
        : null;
    if (hpRevokeSeqRef.current !== seq) {
      if (challenge) {
        void workbenchApiPost(
          ctx,
          '/api/host-privilege/revoke/cancel',
          buildHostPrivilegeChallengeTriplet(challenge),
        );
      }
      return;
    }
    if (!res.ok || !challenge) {
      refreshHostPrivilegeOnConflict(res.errorCode);
      setHostPrivRevokeModal((prev) => ({
        ...prev,
        loading: false,
        invalidated: true,
        countdownRemainingSec: 0,
        error: res.error || '初始化关闭确认失败，请关闭弹窗后重试。',
      }));
      return;
    }
    const receivedAtMs = Date.now();
    const delaySec = Math.max(HOST_PRIVILEGE_REVOKE_COUNTDOWN_SEC, Math.ceil(challenge.minDelaySec));
    setHostPrivRevokeModal((prev) => ({
      ...prev,
      loading: false,
      challenge,
      countdownEndMs: receivedAtMs + delaySec * 1000,
      expireAtMs: receivedAtMs + Math.max(1, challenge.ttlSec) * 1000,
      countdownRemainingSec: delaySec,
      expired: false,
      invalidated: false,
      error: null,
    }));
  };

  const handleCloseHostPrivRevokeModal = () => {
    const closingChallenge = hostPrivRevokeModal.challenge;
    const shouldVoidOnBackend = Boolean(
      closingChallenge && !hostPrivRevokeModal.invalidated && !hostPrivRevokeModal.expired,
    );
    hpRevokeSeqRef.current += 1;
    setHostPrivRevokeModal(createClosedRevokeModalState());
    if (shouldVoidOnBackend && closingChallenge) {
      const ctx = resolveWorkbenchRuntimeContext('dockerctl');
      if (ctx) {
        void workbenchApiPost(
          ctx,
          '/api/host-privilege/revoke/cancel',
          buildHostPrivilegeChallengeTriplet(closingChallenge),
        );
      }
    }
  };

  const handleSubmitHostPrivilegeRevoke = async () => {
    if (
      !canSubmitHostPrivilegeRevoke({
        hasChallenge: Boolean(hostPrivRevokeModal.challenge),
        invalidated: hostPrivRevokeModal.invalidated,
        expired: hostPrivRevokeModal.expired,
        countdownRemainingSec: hostPrivRevokeModal.countdownRemainingSec,
        submitting: hostPrivRevokeModal.submitting,
      })
    ) {
      return;
    }
    const activeChallenge = hostPrivRevokeModal.challenge;
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx || !activeChallenge) {
      return;
    }
    const activeSeq = hpRevokeSeqRef.current;
    setHostPrivRevokeModal((prev) => ({ ...prev, submitting: true, error: null }));
    const res = await workbenchApiPost<{ ok?: boolean; hostPrivilege?: unknown }>(
      ctx,
      '/api/host-privilege/revoke',
      buildHostPrivilegeChallengeTriplet(activeChallenge),
    );
    if (hpRevokeSeqRef.current !== activeSeq) {
      return;
    }
    if (!res.ok || !res.data) {
      const isInv = isHostPrivilegeChallengeInvalidatedError(res.errorCode);
      refreshHostPrivilegeOnConflict(res.errorCode);
      setHostPrivRevokeModal((prev) => ({
        ...prev,
        submitting: false,
        invalidated: prev.invalidated || isInv,
        error: isInv
          ? res.error || '本次确认凭证已失效或过期，请关闭弹窗后重新打开再试。'
          : res.error || '关闭宿主级权限模式失败，请稍后重试。',
      }));
      return;
    }
    hpRevokeSeqRef.current += 1;
    setHostPrivRevokeModal(createClosedRevokeModalState());
    const nextHp = normalizeDockerHostPrivilegePayload(res.data.hostPrivilege);
    if (nextHp) {
      hostPrivilegeRevisionRef.current += 1;
      applyHostPrivilegeSnapshot(nextHp);
    }
    setHostPrivConfirm(null);
    await fetchLiveOverview({ clearNoticeOnSuccess: false });
    setStatusNotice(
      '已关闭宿主级权限并恢复普通编排模式；后续高权限编排与非官方 Compose 引擎将立即被阻止，正在运行中的容器不受影响。',
    );
  };

  const handleCancelPendingHostPrivilege = async () => {
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage('取消宿主级权限申请'));
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{ ok?: boolean; hostPrivilege?: unknown }>(
        ctx,
        '/api/host-privilege/pending/cancel',
        {},
      );
      if (!res.ok || !res.data) {
        refreshHostPrivilegeOnConflict(res.errorCode);
        setStatusNotice(res.error || '取消宿主级权限申请失败');
        return;
      }
      const nextHp = normalizeDockerHostPrivilegePayload(res.data.hostPrivilege);
      if (nextHp) {
        hostPrivilegeRevisionRef.current += 1;
        applyHostPrivilegeSnapshot(nextHp);
      }
      setStatusNotice('已取消本次宿主级权限申请，当前维持普通编排模式。');
    } finally {
      setMutationBusy(false);
    }
  };

  const handleRestartPolicyChange = async (id: string, nextPolicy: DockerRestartPolicy) => {
    const target = containers.find((c) => c.id === id);
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(
        formatBackendUnavailableMessage(`更新容器「${target?.name ?? id}」重启策略`),
      );
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{ ok?: boolean }>(ctx, '/api/containers/restart-policy', {
        id: target?.id ?? id,
        restartPolicy: nextPolicy,
      });
      if (!res.ok) {
        setStatusNotice(res.error || '更新容器重启策略失败');
        return;
      }
      const updatedId = target?.id ?? id;
      containersRevisionRef.current += 1;
      setContainers((prev) =>
        prev.map((item) => (item.id === updatedId ? { ...item, restartPolicy: nextPolicy } : item)),
      );
      setStatusNotice(`已更新容器「${target?.name ?? id}」重启策略为 ${nextPolicy}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleToggleContainerState = async (container: DockerContainerItem) => {
    if (isProtectedDockerContainer(container.name) || container.protectedSystem) {
      setStatusNotice('miot_central 为小米 NAS 系统核心容器，禁止停止或删除');
      return;
    }
    if (container.state === 'paused') return;
    const action = container.state === 'running' || container.state === 'restarting' ? 'stop' : 'start';
    const actionVerb = action === 'start' ? '启动' : '停止';
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(`${actionVerb}容器「${container.name}」`));
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{ ok?: boolean; containers?: unknown[] }>(
        ctx,
        '/api/containers/action',
        { id: container.id, action },
      );
      if (!res.ok) {
        setStatusNotice(res.error || `${actionVerb}容器失败`);
        return;
      }
      const nextContainers = normalizeDockerContainersList(res.data?.containers);
      if (nextContainers) {
        containersRevisionRef.current += 1;
        setContainers(nextContainers);
        const validIds = new Set(nextContainers.map((c) => c.id));
        setSelectedIds((prev) => prev.filter((id) => validIds.has(id)));
      } else {
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
      }
      setStatusNotice(`已${actionVerb}容器「${container.name}」`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleOpenRemoveContainerModal = (container: DockerContainerItem) => {
    const eligibility = resolveDockerContainerRemoveEligibility(container);
    if (!eligibility.allowed) {
      setStatusNotice(eligibility.reason);
      return;
    }
    setRemoveContainerTarget(container);
    setRemoveContainerError(null);
  };

  const handleCloseRemoveContainerModal = () => {
    if (mutationBusy) {
      return;
    }
    setRemoveContainerTarget(null);
    setRemoveContainerError(null);
  };

  const handleConfirmRemoveContainer = async () => {
    if (!removeContainerTarget) {
      return;
    }
    const target = containers.find((c) => c.id === removeContainerTarget.id) ?? removeContainerTarget;
    const eligibility = resolveDockerContainerRemoveEligibility(target);
    if (!eligibility.allowed) {
      setRemoveContainerError(eligibility.reason);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setRemoveContainerError(formatBackendUnavailableMessage(`删除容器「${target.name}」`));
      return;
    }
    setMutationBusy(true);
    setRemoveContainerError(null);
    try {
      const res = await workbenchApiPost<{ ok?: boolean; containers?: unknown[] }>(
        ctx,
        '/api/containers/action',
        { id: target.id, action: 'remove' },
      );
      if (!mountedRef.current) {
        return;
      }
      if (!res.ok) {
        setRemoveContainerError(res.error || '删除容器失败');
        return;
      }
      const nextContainers = normalizeDockerContainersList(res.data?.containers);
      if (nextContainers) {
        containersRevisionRef.current += 1;
        setContainers(nextContainers);
        const validIds = new Set(nextContainers.map((c) => c.id));
        setSelectedIds((prev) => prev.filter((id) => validIds.has(id)));
        void fetchLiveTopology({ clearNoticeOnSuccess: false, targets: 'both', silentErrors: true });
      } else {
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
        if (!mountedRef.current) {
          return;
        }
      }
      if (logContainer?.id === target.id) {
        setLogContainer(null);
      }
      setRemoveContainerTarget(null);
      setRemoveContainerError(null);
      setStatusNotice(`已删除容器「${target.name}」（挂载目录与数据卷已保留）`);
    } finally {
      if (mountedRef.current) {
        setMutationBusy(false);
      }
    }
  };

  const handleOpenProtectedRestartModal = (container: DockerContainerItem) => {
    setProtectedRestartTarget(container);
    setProtectedRestartChecked(false);
    setProtectedRestartError(null);
  };

  const handleCloseProtectedRestartModal = () => {
    if (mutationBusy) {
      return;
    }
    setProtectedRestartTarget(null);
    setProtectedRestartChecked(false);
    setProtectedRestartError(null);
  };

  const handleConfirmProtectedRestart = async () => {
    if (!protectedRestartTarget) {
      return;
    }
    if (!protectedRestartChecked) {
      setProtectedRestartError('请先勾选高影响确认复选框后再继续');
      return;
    }
    const target = protectedRestartTarget;
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setProtectedRestartError(formatBackendUnavailableMessage(`重启核心容器「${target.name}」`));
      return;
    }
    setMutationBusy(true);
    setProtectedRestartError(null);
    try {
      const res = await workbenchApiPost<{ ok?: boolean; containers?: unknown[] }>(
        ctx,
        '/api/containers/action',
        { id: target.id, action: 'restart', confirmProtectedRestart: true },
      );
      if (!mountedRef.current) {
        return;
      }
      if (!res.ok) {
        setProtectedRestartError(res.error || '重启系统核心容器失败');
        return;
      }
      const nextContainers = normalizeDockerContainersList(res.data?.containers);
      if (nextContainers) {
        containersRevisionRef.current += 1;
        setContainers(nextContainers);
        const validIds = new Set(nextContainers.map((c) => c.id));
        setSelectedIds((prev) => prev.filter((id) => validIds.has(id)));
      } else {
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
        if (!mountedRef.current) {
          return;
        }
      }
      setProtectedRestartTarget(null);
      setProtectedRestartChecked(false);
      setProtectedRestartError(null);
      setStatusNotice(`已发起系统核心容器「${target.name}」重启，原厂服务将在数秒内恢复`);
    } finally {
      if (mountedRef.current) {
        setMutationBusy(false);
      }
    }
  };

  const handleOpenUpgradeModal = (container: DockerContainerItem) => {
    const eligibility = resolveDockerContainerUpgradeEligibility(container);
    if (!eligibility.supported) {
      setStatusNotice(eligibility.reason);
      return;
    }
    setUpgradeTarget(container);
    setUpgradeImageInput(container.image);
    setUpgradeForceRecreate(false);
    setUpgradeModalError(null);
    setUpgradeHighRiskConfirm(null);
    setUpgradeHighRiskChecked(false);
  };

  const handleSubmitContainerUpgrade = async () => {
    if (!upgradeTarget) {
      return;
    }
    const targetImg = upgradeImageInput.trim();
    if (!targetImg) {
      setUpgradeModalError('请输入目标镜像名称与标签');
      return;
    }
    if (upgradeHighRiskConfirm && !upgradeHighRiskChecked) {
      setUpgradeModalError('请先勾选高权限风险确认复选框后再继续');
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setUpgradeModalError(formatBackendUnavailableMessage(`升级容器「${upgradeTarget.name}」`));
      return;
    }
    setMutationBusy(true);
    setUpgradeModalError(null);
    try {
      const res = await workbenchApiPost<
        Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          operationId?: string;
          operationStatus?: string;
          healthVerificationSummary?: string;
        }
      >(ctx, '/api/containers/upgrade', {
        id: upgradeTarget.id,
        targetImage: targetImg,
        confirmHighRiskUpgrade: Boolean(upgradeHighRiskConfirm && upgradeHighRiskChecked),
        forceRecreate: upgradeForceRecreate,
        waitTimeoutSec: 0.4,
      });
      if (!res.ok || !res.data) {
        const conflictOp = extractActiveOperationFromPayload(res.data);
        if (conflictOp) {
          recordIncomingOperation(conflictOp);
        } else {
          scheduleNotificationRefresh();
        }
        const highRiskPayload = parseContainerUpgradeConfirmPayload(res.data);
        if (highRiskPayload) {
          setUpgradeHighRiskConfirm(highRiskPayload);
          setUpgradeHighRiskChecked(false);
          setUpgradeModalError(null);
          return;
        }
        setUpgradeModalError(res.error || '容器升级启动失败');
        return;
      }
      if (res.data.accepted || (res.data.operationId && res.data.operationStatus !== 'succeeded')) {
        const acceptedOp = extractActiveOperationFromPayload(res.data);
        if (acceptedOp) {
          recordIncomingOperation(acceptedOp);
        }
        const targetName = upgradeTarget.name;
        setUpgradeTarget(null);
        setUpgradeHighRiskConfirm(null);
        setUpgradeHighRiskChecked(false);
        setStatusNotice(`已转入后台执行容器「${targetName}」镜像升级，正在实时跟踪进度与健康核验`);
        return;
      }
      const targetName = upgradeTarget.name;
      const summary =
        typeof res.data.healthVerificationSummary === 'string' && res.data.healthVerificationSummary.trim()
          ? res.data.healthVerificationSummary.trim()
          : `容器「${targetName}」升级完成`;
      setUpgradeTarget(null);
      setUpgradeHighRiskConfirm(null);
      setUpgradeHighRiskChecked(false);
      scheduleNotificationRefresh();
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(summary);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleRecoverPendingUpgrade = async (
    tx: DockerPendingContainerUpgradeItem,
    action: 'rollback' | 'finalize',
  ) => {
    const label = action === 'rollback' ? '回滚到旧容器' : '确认保留新容器并清理备份';
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(`${label}（${tx.containerName}）`));
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{
        ok?: boolean;
        pendingContainerUpgrades?: unknown[];
      }>(ctx, '/api/containers/upgrade/recover', {
        transactionId: tx.transactionId,
        action,
        ...(action === 'finalize' && unexpectedRecoveryState(tx) ? { confirmedState: tx.newContainerState } : {}),
      });
      if (!res.ok || !res.data) {
        setStatusNotice(res.error || `${label}失败`);
        return;
      }
      if (Array.isArray(res.data.pendingContainerUpgrades)) {
        setPendingContainerUpgrades(
          normalizeDockerPendingContainerUpgrades(res.data.pendingContainerUpgrades),
        );
      } else {
        setPendingContainerUpgrades(previous => previous.filter(item => item.transactionId !== tx.transactionId));
      }
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(
        action === 'rollback'
          ? `已将容器「${tx.containerName}」恢复为升级前备份容器并清理中断记录（旧镜像与卷数据均保留）`
          : `已确认保留容器「${tx.containerName}」新版本并清理旧备份容器（旧镜像仍保留）`,
      );
    } finally {
      setMutationBusy(false);
    }
  };

  const displayedContainers = useMemo(
    () =>
      containerStackFilter
        ? containers.filter((c) => c.composeProject === containerStackFilter)
        : containers,
    [containers, containerStackFilter],
  );

  const visibleSelectedIds = useMemo(
    () => filterSelectedContainerIds(selectedIds, containers, containerStackFilter),
    [selectedIds, containers, containerStackFilter],
  );

  useEffect(() => {
    setSelectedIds((prev) => {
      const next = filterSelectedContainerIds(prev, containers, containerStackFilter);
      return next.length === prev.length ? prev : next;
    });
  }, [containers, containerStackFilter]);

  const handleBatchContainerAction = async (action: 'start' | 'stop' | 'restart') => {
    const targetIds = visibleSelectedIds;
    if (targetIds.length === 0) {
      return;
    }
    if (displayedContainers.some((c) => targetIds.includes(c.id) && c.state === 'paused')) {
      setStatusNotice('所选容器已暂停，请在 Docker 中恢复后再操作');
      return;
    }
    const label = action === 'start' ? '批量启动' : action === 'stop' ? '批量停止' : '批量重启';
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(`${label}容器`));
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{ ok?: boolean; containers?: unknown[] }>(
        ctx,
        '/api/containers/action',
        {
          ids: targetIds,
          action,
        },
      );
      if (!res.ok) {
        if (action === 'restart' && res.errorCode === 'PROTECTED_CONTAINER_CONFIRM_REQUIRED') {
          const protectedItem = displayedContainers.find(
            (c) =>
              targetIds.includes(c.id) &&
              (Boolean(c.protectedSystem) || isProtectedDockerContainer(c.name)),
          );
          if (protectedItem) {
            handleOpenProtectedRestartModal(protectedItem);
            return;
          }
        }
        setStatusNotice(res.error || `${label}失败`);
        return;
      }
      setSelectedIds([]);
      const nextContainers = normalizeDockerContainersList(res.data?.containers);
      if (nextContainers) {
        containersRevisionRef.current += 1;
        setContainers(nextContainers);
      } else {
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
      }
      setStatusNotice(`已完成${label}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handlePullImage = async () => {
    const trimmed = pullInput.trim();
    const imageCheck = validateDockerImageRef(trimmed);
    if (!imageCheck.valid) {
      setPullImageError(imageCheck.message);
      return;
    }
    setPullImageError(null);
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(`拉取镜像 ${trimmed}`));
      return;
    }
    setMutationBusy(true);
    setStatusNotice(`正在拉取镜像 ${trimmed}…`);
    try {
      const res = await workbenchApiPost<
        Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          operationId?: string;
          operationStatus?: string;
          pulledImage?: string;
        }
      >(ctx, '/api/images/pull', { image: trimmed, waitTimeoutSec: 0.4 });
      if (!res.ok || !res.data) {
        const conflictOp = extractActiveOperationFromPayload(res.data);
        if (conflictOp) {
          recordIncomingOperation(conflictOp);
        } else {
          scheduleNotificationRefresh();
        }
        setStatusNotice(res.error || '拉取镜像失败');
        return;
      }
      if (res.data.accepted || (res.data.operationId && res.data.operationStatus !== 'succeeded')) {
        const acceptedOp = extractActiveOperationFromPayload(res.data);
        if (acceptedOp) {
          recordIncomingOperation(acceptedOp);
        }
        setPullInput('');
        setStatusNotice(`已转入后台拉取镜像：${trimmed}`);
        return;
      }
      setPullInput('');
      scheduleNotificationRefresh();
      await fetchLiveImages({ clearNoticeOnSuccess: false });
      setStatusNotice(`已完成镜像拉取：${res.data.pulledImage || trimmed}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleRemoveImage = async (img: DockerImageItem): Promise<string | null> => {
    const ref = img.tag && img.tag !== '<none>' ? `${img.repository}:${img.tag}` : img.id;
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      const errMsg = formatBackendUnavailableMessage(`删除镜像 ${ref}`);
      setStatusNotice(errMsg);
      return errMsg;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{
        ok?: boolean;
        removedImage?: string;
        images?: unknown[];
      }>(ctx, '/api/images/remove', {
        image: ref,
      });
      if (!res.ok) {
        const errMsg = res.error || '删除镜像失败';
        setStatusNotice(errMsg);
        return errMsg;
      }
      const nextImages = normalizeDockerImagesList(res.data?.images);
      if (nextImages) {
        imagesRevisionRef.current += 1;
        setImages(nextImages);
      } else {
        await fetchLiveImages({ clearNoticeOnSuccess: false });
      }
      setStatusNotice(`已删除镜像：${ref}`);
      return null;
    } finally {
      setMutationBusy(false);
    }
  };

  const formatDigestTrustLabel = (trustSource?: DockerComposeDigestTrustSource | null): string => {
    switch (trustSource) {
      case 'official_trusted':
        return '官方可信 SHA-256';
      case 'host_privileged_user_sha256':
        return '宿主级用户提供 SHA-256（仅校验一致性）';
      case 'host_privileged_recorded_sha256':
        return '宿主级自动记录 SHA-256（未独立验证发布者）';
      case 'untrusted':
        return '未通过可信校验';
      default:
        return '';
    }
  };

  const formatHostPrivExpiry = (status: DockerHostPrivilegeStatus): string => {
    if (!status.expiresAtMs) {
      return '长期有效（直至手动撤销或清理 state/）';
    }
    try {
      const formatted = new Date(status.expiresAtMs).toLocaleString('zh-CN', { hour12: false });
      return `临时有效期至 ${formatted}`;
    } catch {
      return '临时有效';
    }
  };

  const nextComposeEnvRowId = () => {
    composeEnvRowSeqRef.current += 1;
    return `env-${composeEnvRowSeqRef.current}`;
  };

  const loadComposeStackDetail = async (
    stackName: string,
    opts?: { switchTab?: boolean; skipDirtyGuard?: boolean },
  ) => {
    const cleaned = stackName.trim().toLowerCase();
    if (!cleaned) {
      return;
    }
    if (!opts?.skipDirtyGuard && isComposeDraftDirty(composeDraft)) {
      setPendingComposeSwitch({
        kind: 'load',
        stackName: cleaned,
        switchTab: Boolean(opts?.switchTab),
      });
      return;
    }
    if (opts?.switchTab) {
      setActiveTab('compose');
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(`读取 Compose 编排栈 ${cleaned}`));
      return;
    }
    const reqSeq = ++composeLoadSeqRef.current;
    setComposeStackLoading(true);
    try {
      const res = await workbenchApiGet<Record<string, unknown>>(
        ctx,
        `/api/compose/stack?name=${encodeURIComponent(cleaned)}`,
      );
      if (reqSeq !== composeLoadSeqRef.current) {
        return;
      }
      if (!res.ok || !res.data) {
        const errCode =
          res.data && typeof res.data.errorCode === 'string' ? res.data.errorCode : '';
        if (errCode === 'COMPOSE_STACK_NOT_FOUND') {
          setComposeDraft(createEmptyComposeDraft(cleaned));
          setStatusNotice(
            `编排栈「${cleaned}」尚未由本控制台纳管；已初始化空白草稿，请粘贴其 docker-compose.yml 后部署接管`,
          );
          return;
        }
        setStatusNotice(res.error || `读取 Compose 编排栈 ${cleaned} 失败`);
        return;
      }
      const detail = normalizeDockerComposeStackDetail(res.data);
      if (!detail) {
        setStatusNotice(`解析 Compose 编排栈 ${cleaned} 详情失败`);
        return;
      }
      setComposeDraft(createComposeDraftFromDetail(detail, false, nextComposeEnvRowId));
      setStatusNotice(`已加载 Compose 编排栈：${detail.stack.name}`);
    } finally {
      if (reqSeq === composeLoadSeqRef.current) {
        setComposeStackLoading(false);
      }
    }
  };

  const handleNewComposeStack = (opts?: { skipDirtyGuard?: boolean }) => {
    if (!opts?.skipDirtyGuard && isComposeDraftDirty(composeDraft)) {
      setPendingComposeSwitch({ kind: 'new' });
      return;
    }
    composeLoadSeqRef.current += 1;
    setComposeDraft(createEmptyComposeDraft(''));
    setStatusNotice('已切换为新建 Compose 编排栈');
  };

  const handleConfirmPendingComposeSwitch = () => {
    const action = pendingComposeSwitch;
    setPendingComposeSwitch(null);
    if (!action) {
      return;
    }
    if (action.kind === 'new') {
      handleNewComposeStack({ skipDirtyGuard: true });
      return;
    }
    void loadComposeStackDetail(action.stackName, {
      switchTab: action.switchTab,
      skipDirtyGuard: true,
    });
  };

  const applyComposeStackNameFill = useCallback(
    (stackName: string) => {
      setComposeDraft((prev) => updateComposeDraftStackName(prev, stackName));
      setStatusNotice(
        `已仅填入编排栈名「${stackName}」（当前 YAML 与草稿内容未变动，不会自动读取已有配置）`,
      );
      if (typeof document !== 'undefined') {
        const inputEl = document.getElementById('docker-compose-stack-name-input');
        if (inputEl instanceof HTMLInputElement) {
          inputEl.focus();
          inputEl.scrollIntoView({ behavior: 'smooth', block: 'center' });
        }
      }
    },
    [setStatusNotice],
  );

  const handleRequestComposeStackNameFill = useCallback(
    (stackName: string) => {
      if (shouldConfirmComposeStackNameSwitch(composeStackName, stackName, composeYaml)) {
        setPendingStackNameFill(stackName);
        return;
      }
      applyComposeStackNameFill(stackName);
    },
    [applyComposeStackNameFill, composeStackName, composeYaml],
  );

  const composeStackRows = useMemo(
    () =>
      buildDockerComposeStackRows(
        composeStacks,
        unconfirmedComposeDeployments,
        containers,
      ),
    [composeStacks, unconfirmedComposeDeployments, containers],
  );

  const composeStackByName = useMemo(() => {
    const map = new Map<string, DockerComposeStackItem>();
    for (const stack of composeStacks) {
      const name = stack.name.trim();
      if (name && !map.has(name)) {
        map.set(name, stack);
      }
    }
    return map;
  }, [composeStacks]);

  const handleAddComposeEnvRow = () => {
    const rowId = nextComposeEnvRowId();
    setComposeDraft((prev) => addComposeDraftEnvRow(prev, rowId));
  };

  const handleUpdateComposeEnvRow = (
    rowId: string,
    field: 'key' | 'value',
    nextVal: string,
  ) => {
    setComposeDraft((prev) => updateComposeDraftEnvRow(prev, rowId, field, nextVal));
  };

  const handleRemoveComposeEnvRow = (rowId: string) => {
    setComposeDraft((prev) => removeComposeDraftEnvRow(prev, rowId));
  };

  const handleToggleComposeEnvReveal = async () => {
    const nextReveal = !composeDraft.envRevealed;
    const targetStack = composeDraft.selectedStack;
    if (!targetStack) {
      setComposeDraft((prev) => applyComposeEnvRevealUpdate(prev, null, nextReveal));
      return;
    }
    if (!nextReveal) {
      setComposeDraft((prev) => applyComposeEnvRevealUpdate(prev, null, false));
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(`读取 Compose 编排栈 ${targetStack} 密钥`));
      return;
    }
    const reqSeq = ++composeLoadSeqRef.current;
    setComposeStackLoading(true);
    try {
      const res = await workbenchApiGet<Record<string, unknown>>(
        ctx,
        `/api/compose/stack?name=${encodeURIComponent(targetStack)}&reveal=1`,
      );
      if (reqSeq !== composeLoadSeqRef.current) {
        return;
      }
      if (!res.ok || !res.data) {
        setStatusNotice(res.error || `读取 Compose 编排栈 ${targetStack} 密钥失败`);
        return;
      }
      const detail = normalizeDockerComposeStackDetail(res.data);
      if (!detail) {
        setStatusNotice(`解析 Compose 编排栈 ${targetStack} 密钥失败`);
        return;
      }
      setComposeDraft((prev) => {
        if (prev.selectedStack !== targetStack) {
          return prev;
        }
        return applyComposeEnvRevealUpdate(prev, detail.env, true);
      });
    } finally {
      if (reqSeq === composeLoadSeqRef.current) {
        setComposeStackLoading(false);
      }
    }
  };

  const handleComposeStackAction = async (
    stackName: string,
    action: 'start' | 'stop' | 'restart',
  ) => {
    const labelMap: Record<'start' | 'stop' | 'restart', string> = {
      start: '启动',
      stop: '停止',
      restart: '重启',
    };
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(`${labelMap[action]} Compose 编排栈 ${stackName}`));
      return;
    }
    setMutationBusy(true);
    setStatusNotice(`正在${labelMap[action]} Compose 栈 ${stackName}…`);
    try {
      const res = await workbenchApiPost<Record<string, unknown>>(ctx, '/api/compose/action', {
        stackName,
        action,
      });
      if (!res.ok) {
        setStatusNotice(res.error || `${labelMap[action]} Compose 栈 ${stackName} 失败`);
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
        return;
      }
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(`已${labelMap[action]} Compose 编排栈：${stackName}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleRedeployComposeStack = async (stackName: string) => {
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(`重新部署 Compose 编排栈 ${stackName}`));
      return;
    }
    setMutationBusy(true);
    setStatusNotice(`正在读取已保存配置并重新部署 Compose 栈 ${stackName}…`);
    let delegated = false;
    try {
      const res = await workbenchApiGet<Record<string, unknown>>(
        ctx,
        `/api/compose/stack?name=${encodeURIComponent(stackName)}`,
      );
      const detail = res.ok ? normalizeDockerComposeStackDetail(res.data) : null;
      if (!res.ok || !detail || !detail.yaml.trim()) {
        setStatusNotice(res.error || `无法读取已保存的 Compose 配置：${stackName}`);
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
        return;
      }
      const savedEnv = detail.env.map((entry) => ({
        key: entry.key,
        value: entry.value,
        ...(entry.masked ? { keepExisting: true } : {}),
      }));
      delegated = true;
      await handleDeployCompose({
        stackNameOverride: stackName,
        yamlOverride: detail.yaml,
        envOverride: savedEnv,
      });
    } finally {
      if (!delegated) {
        setMutationBusy(false);
      }
    }
  };

  const handlePullComposeStack = async (
    stackName: string,
    opts?: { confirmHostPrivilege?: boolean },
  ) => {
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(`拉取并更新 Compose 编排栈 ${stackName}`));
      return;
    }
    setMutationBusy(true);
    setStatusNotice(`正在拉取镜像并更新 Compose 栈 ${stackName}…`);
    try {
      const res = await workbenchApiPost<
        Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          operationId?: string;
          operationStatus?: string;
        }
      >(ctx, '/api/compose/pull', {
        stackName,
        confirmHostPrivilege: Boolean(opts?.confirmHostPrivilege),
        waitTimeoutSec: 0.4,
      });
      if (!res.ok || !res.data) {
        const conflictOp = extractActiveOperationFromPayload(res.data);
        if (conflictOp) {
          recordIncomingOperation(conflictOp);
        } else {
          scheduleNotificationRefresh();
        }
        const confirmPayload = parseHostPrivilegeConfirmPayload(res.data, 'compose_pull');
        if (confirmPayload && !opts?.confirmHostPrivilege) {
          setHostPrivConfirm({
            payload: confirmPayload,
            stackName,
          });
          setStatusNotice('检测到高权限 Compose 能力，请核对风险弹窗并确认后拉取更新');
          return;
        }
        setStatusNotice(res.error || `拉取更新 Compose 栈 ${stackName} 失败`);
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
        return;
      }
      if (res.data.accepted || (res.data.operationId && res.data.operationStatus !== 'succeeded')) {
        const acceptedOp = extractActiveOperationFromPayload(res.data);
        if (acceptedOp) {
          pendingOpContextRef.current.set(acceptedOp.operationId, {
            kind: 'compose_pull',
            stackName,
            confirmHostPrivilege: Boolean(opts?.confirmHostPrivilege),
          });
          recordIncomingOperation(acceptedOp);
        }
        setStatusNotice(`已转入后台拉取并更新 Compose 栈：${stackName}`);
        return;
      }
      scheduleNotificationRefresh();
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(`已完成 Compose 编排栈拉取与更新：${stackName}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleConfirmComposeDown = async () => {
    const target = composeDownTarget;
    if (!target) {
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(`清理 Compose 编排栈 ${target.name}`));
      return;
    }
    const removeConfig = composeDownRemoveConfig;
    setMutationBusy(true);
    setStatusNotice(`正在停止并清理 Compose 栈 ${target.name}…`);
    try {
      const res = await workbenchApiPost<
        Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          operationId?: string;
          operationStatus?: string;
        }
      >(ctx, '/api/compose/down', {
        stackName: target.name,
        removeConfig,
        waitTimeoutSec: 0.4,
      });
      if (!res.ok || !res.data) {
        const conflictOp = extractActiveOperationFromPayload(res.data);
        if (conflictOp) {
          recordIncomingOperation(conflictOp);
        }
        setStatusNotice(res.error || `清理 Compose 栈 ${target.name} 失败`);
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
        return;
      }
      setComposeDownTarget(null);
      setComposeDownRemoveConfig(false);
      if (removeConfig && selectedComposeStack === target.name) {
        composeLoadSeqRef.current += 1;
        setComposeDraft(createEmptyComposeDraft(''));
      }
      if (res.data.accepted || (res.data.operationId && res.data.operationStatus !== 'succeeded')) {
        const acceptedOp = extractActiveOperationFromPayload(res.data);
        if (acceptedOp) {
          pendingOpContextRef.current.set(acceptedOp.operationId, {
            kind: 'compose_down',
            stackName: target.name,
          });
          recordIncomingOperation(acceptedOp);
        }
        setStatusNotice(`已转入后台清理 Compose 栈：${target.name}`);
        return;
      }
      scheduleNotificationRefresh();
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(
        removeConfig
          ? `已停止并移除 Compose 编排栈及配置：${target.name}（数据卷已保留）`
          : `已停止并清理 Compose 编排栈容器与网络：${target.name}（配置与数据卷已保留）`,
      );
    } finally {
      setMutationBusy(false);
    }
  };

  const handleDeployCompose = async (
    opts?: {
      confirmHostPrivilege?: boolean;
      stackNameOverride?: string;
      yamlOverride?: string;
      envOverride?: Array<{ key: string; value: string; keepExisting?: boolean }>;
      submittedDraftOverride?: ComposeSubmittedDraftSnapshot;
    },
  ) => {
    const targetYaml = opts?.yamlOverride ?? composeYaml;
    const resolvedStack = normalizeComposeStackName(
      opts?.stackNameOverride ?? resolveComposeStackName(composeStackName, targetYaml),
    );
    const stackCheck = validateComposeStackName(resolvedStack);
    const yamlCheck = validateComposeYaml(targetYaml);
    setComposeStackError(stackCheck.valid ? null : stackCheck.message);
    setComposeYamlError(yamlCheck.valid ? null : yamlCheck.message);
    if (!stackCheck.valid || !yamlCheck.valid) {
      return;
    }
    const targetEnv = opts?.envOverride ?? buildComposeEnvPayload(composeEnvRows);
    const isEditorDraftDeploy =
      opts?.stackNameOverride === undefined &&
      opts?.yamlOverride === undefined &&
      opts?.envOverride === undefined;
    const submittedDraft: ComposeSubmittedDraftSnapshot | null =
      opts?.submittedDraftOverride ??
      (isEditorDraftDeploy
        ? createComposeSubmittedDraftSnapshot(composeDraft, resolvedStack)
        : null);
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(
        formatBackendUnavailableMessage(`验证并部署 Compose 编排栈 ${resolvedStack || ''}`),
      );
      return;
    }
    setMutationBusy(true);
    setStatusNotice(`正在校验并部署 Compose 栈 ${resolvedStack}…`);
    try {
      const res = await workbenchApiPost<
        Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          operationId?: string;
          operationStatus?: string;
        }
      >(ctx, '/api/compose/up', {
        stackName: resolvedStack,
        yaml: targetYaml,
        env: targetEnv,
        confirmHostPrivilege: Boolean(opts?.confirmHostPrivilege),
        waitTimeoutSec: 0.4,
      });
      if (!res.ok || !res.data) {
        const conflictOp = extractActiveOperationFromPayload(res.data);
        if (conflictOp) {
          recordIncomingOperation(conflictOp);
        } else {
          scheduleNotificationRefresh();
        }
        const confirmPayload = parseHostPrivilegeConfirmPayload(res.data, 'compose_up');
        if (confirmPayload && !opts?.confirmHostPrivilege) {
          setHostPrivConfirm({
            payload: confirmPayload,
            stackName: resolvedStack,
            yaml: targetYaml,
            envPayload: targetEnv,
            submittedDraft: submittedDraft ?? undefined,
          });
          setStatusNotice('检测到高权限 Compose 能力，请核对风险弹窗并确认后执行');
          return;
        }
        setStatusNotice(res.error || 'Compose 校验或部署失败');
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
        return;
      }
      if (res.data.accepted || (res.data.operationId && res.data.operationStatus !== 'succeeded')) {
        const acceptedOp = extractActiveOperationFromPayload(res.data);
        if (acceptedOp) {
          pendingOpContextRef.current.set(acceptedOp.operationId, {
            kind: 'compose_up',
            stackName: resolvedStack,
            yaml: targetYaml,
            envPayload: targetEnv,
            submittedDraft: submittedDraft ?? undefined,
            confirmHostPrivilege: Boolean(opts?.confirmHostPrivilege),
          });
          recordIncomingOperation(acceptedOp);
        }
        setStatusNotice(`已转入后台部署 Compose 栈：${resolvedStack}`);
        return;
      }
      if (submittedDraft) {
        setComposeDraft((prev) => reconcileComposeDraftAfterDeploy(prev, submittedDraft));
      }
      scheduleNotificationRefresh();
      await fetchLiveOverview({ clearNoticeOnSuccess: false });
      setStatusNotice(`已验证并部署 Compose 编排栈：${resolvedStack}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleInstallComposeEngine = async (
    sourceMode: 'official' | 'custom',
    opts?: {
      confirmHostPrivilege?: boolean;
      urlOverride?: string;
      shaOverride?: string;
      confirmedShaOverride?: string;
    },
  ) => {
    const defaultVer = composeEngine?.defaultRelease.version || 'v2.40.3';
    const actionLabel =
      sourceMode === 'official'
        ? `安装官方受管 Compose 引擎 (${defaultVer})`
        : '从自定义 HTTPS 镜像源安装受管 Compose 引擎';
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(actionLabel));
      return;
    }
    const trimmedUrl = (opts?.urlOverride ?? composeCustomUrl).trim();
    const trimmedSha = (opts?.shaOverride ?? composeCustomSha256).trim();
    const trimmedConfirmedSha = (opts?.confirmedShaOverride ?? '').trim();
    if (sourceMode === 'custom' && !trimmedUrl.toLowerCase().startsWith('https://')) {
      setStatusNotice('自定义下载源必须以 https:// 开头');
      return;
    }
    const maybeOpenConfirmModal = (rawPayload: unknown): boolean => {
      const confirmPayload = parseHostPrivilegeConfirmPayload(rawPayload, 'compose_engine_install');
      if (!confirmPayload || sourceMode !== 'custom') {
        return false;
      }
      setHostPrivConfirm({
        payload: confirmPayload,
        customUrl: trimmedUrl,
        customSha256: trimmedSha,
      });
      setStatusNotice(
        opts?.confirmHostPrivilege
          ? '重新下载的自定义 Compose 二进制摘要与此前确认值不一致，请核对最新摘要后重新确认'
          : '自定义 Compose 二进制不属于官方可信摘要，请核对弹窗详情并确认后继续',
      );
      return true;
    };
    setMutationBusy(true);
    setStatusNotice(
      sourceMode === 'official'
        ? `正在请求自动选源安装 Compose ${defaultVer}…`
        : '正在请求从指定 HTTPS 地址安装 Compose…',
    );
    try {
      const res = await workbenchApiPost<
        Record<string, unknown> & {
          ok?: boolean;
          accepted?: boolean;
          operationId?: string;
          operationStatus?: string;
          composeEngine?: unknown;
        }
      >(ctx, '/api/compose/engine/install', {
        sourceMode,
        url: sourceMode === 'custom' ? trimmedUrl : '',
        sha256: sourceMode === 'custom' ? trimmedSha : '',
        confirmedSha256: sourceMode === 'custom' ? trimmedConfirmedSha : '',
        confirmHostPrivilege: Boolean(opts?.confirmHostPrivilege),
        waitTimeoutSec: 0.4,
      });
      if (!res.ok || !res.data) {
        const conflictOp = extractActiveOperationFromPayload(res.data);
        if (conflictOp) {
          recordIncomingOperation(conflictOp);
        } else {
          scheduleNotificationRefresh();
        }
        if (maybeOpenConfirmModal(res.data)) {
          return;
        }
        setStatusNotice(res.error || '受管 Compose 引擎安装失败');
        return;
      }
      if (res.data.accepted || (res.data.operationId && res.data.operationStatus !== 'succeeded')) {
        const acceptedOp = extractActiveOperationFromPayload(res.data);
        if (acceptedOp) {
          pendingOpContextRef.current.set(acceptedOp.operationId, {
            kind: 'compose_engine_install',
            customUrl: trimmedUrl,
            customSha256: trimmedSha,
            confirmedSha256: trimmedConfirmedSha,
            confirmHostPrivilege: Boolean(opts?.confirmHostPrivilege),
          });
          recordIncomingOperation(acceptedOp);
        }
        setStatusNotice(
          sourceMode === 'official'
            ? `受管 Compose (${defaultVer}) 安装已转入后台执行，可随时查看进度`
            : '自定义 Compose 引擎安装已转入后台执行，可随时查看进度',
        );
        return;
      } else {
        const nextEng = res.data.composeEngine
          ? normalizeDockerComposeEnginePayload(res.data.composeEngine)
          : null;
        if (nextEng) {
          composeEngineRevisionRef.current += 1;
          setComposeEngine(nextEng);
        } else {
          await fetchLiveComposeEngine({ clearNoticeOnSuccess: false });
        }
      }
      scheduleNotificationRefresh();
      setComposeCustomOpen(false);
      setStatusNotice(
        sourceMode === 'official'
          ? `已完成受管 Compose 引擎 (${defaultVer}) 在线安装与校验`
          : '已从自定义 HTTPS 镜像源完成受管 Compose 引擎安装与摘要核验',
      );
    } finally {
      setMutationBusy(false);
    }
  };

  const handleConfirmHostPrivilegeSubmit = async () => {
    const current = hostPrivConfirm;
    if (!current) {
      return;
    }
    setHostPrivConfirm(null);
    if (current.payload.actionKind === 'compose_engine_install') {
      const isRecorded = current.payload.digestTrustSource === 'host_privileged_recorded_sha256';
      await handleInstallComposeEngine('custom', {
        confirmHostPrivilege: true,
        urlOverride: current.customUrl || current.payload.url,
        shaOverride: isRecorded ? '' : (current.customSha256 || current.payload.requestedSha256 || ''),
        confirmedShaOverride: isRecorded ? (current.payload.actualSha256 || '') : '',
      });
      return;
    }
    if (
      current.payload.actionKind === 'container_create' ||
      current.payload.actionKind === 'container_recreate'
    ) {
      if (current.onConfirmContainer) {
        await current.onConfirmContainer();
      }
      return;
    }
    if (current.payload.actionKind === 'compose_pull') {
      const targetStack = current.stackName ?? current.payload.stackName ?? '';
      if (targetStack) {
        await handlePullComposeStack(targetStack, { confirmHostPrivilege: true });
      }
      return;
    }
    await handleDeployCompose({
      confirmHostPrivilege: true,
      stackNameOverride: current.stackName ?? current.payload.stackName,
      yamlOverride: current.yaml,
      envOverride: current.envPayload,
      submittedDraftOverride: current.submittedDraft,
    });
  };

  const applyConfigToWizardForm = (
    cfg: DockerContainerConfigSpec,
    options?: { overrideName?: string },
  ) => {
    setWizardName(options?.overrideName !== undefined ? options.overrideName : cfg.name);
    setWizardImage(cfg.image);
    setWizardRestartPolicy(cfg.restartPolicy);
    setWizardNetwork(cfg.network || 'bridge');
    setWizardCpuInput(cfg.cpuLimitCores > 0 ? String(cfg.cpuLimitCores) : '');
    setWizardMemMibInput(
      cfg.memoryLimitBytes > 0 ? String(Math.round(cfg.memoryLimitBytes / (1024 * 1024))) : '',
    );
    setWizardPorts(
      cfg.ports.map((p) => ({
        id: nextWizardRowId('port'),
        hostIp: p.hostIp ?? '',
        hostPort: p.hostPort !== undefined ? String(p.hostPort) : '',
        containerPort: String(p.containerPort),
        protocol: p.protocol,
      })),
    );
    setWizardMounts(
      cfg.mounts.map((m) => ({
        id: nextWizardRowId('mnt'),
        type: m.type,
        source: m.source,
        target: m.target,
        readOnly: m.readOnly,
      })),
    );
    setWizardEnv(
      cfg.env.map((e) => ({
        id: nextWizardRowId('env'),
        key: e.key,
        value: e.value,
      })),
    );
    setWizardPrivileged(Boolean(cfg.privileged));
    setWizardDevicesText((cfg.devices ?? []).join('\n'));
  };

  const handleOpenCreateWizard = (options?: {
    image?: string;
    mode?: DockerContainerWizardMode;
    targetId?: string;
    config?: DockerContainerConfigSpec;
    overrideName?: string;
  }) => {
    wizardImportControllerRef.current.beginSession();
    const mode = options?.mode ?? 'create';
    setWizardMode(mode);
    setWizardStep('basic');
    setWizardTargetId(options?.targetId ?? '');
    setWizardError(null);
    setWizardImportOpen(false);
    setWizardImportJsonText('');
    setWizardStartImmediately(true);
    if (options?.config) {
      applyConfigToWizardForm(options.config, { overrideName: options.overrideName });
    } else {
      const rawImg = (options?.image ?? '').trim();
      const suggestedName = rawImg
        ? rawImg
            .split('/')
            .pop()
            ?.split(':')[0]
            ?.replace(/[^A-Za-z0-9_.-]/g, '-')
            .replace(/^[^A-Za-z0-9]+/, '') || ''
        : '';
      setWizardName(suggestedName);
      setWizardImage(rawImg);
      setWizardRestartPolicy('unless-stopped');
      setWizardCpuInput('');
      setWizardMemMibInput('');
      setWizardNetwork('bridge');
      setWizardPorts([]);
      setWizardMounts([]);
      setWizardEnv([]);
      setWizardPrivileged(false);
      setWizardDevicesText('');
    }
    setWizardOpen(true);
  };

  const fetchContainerConfigSpec = async (
    container: DockerContainerItem,
    actionLabel: string,
  ): Promise<DockerContainerConfigSpec | null> => {
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setStatusNotice(formatBackendUnavailableMessage(actionLabel));
      return null;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiGet<{ ok?: boolean; config?: unknown }>(
        ctx,
        `/api/containers/config?id=${encodeURIComponent(container.id)}`,
      );
      if (!res.ok || !res.data) {
        setStatusNotice(res.error || `${actionLabel}失败`);
        return null;
      }
      const normalized = normalizeDockerContainerConfigSpec(res.data.config);
      if (!normalized) {
        setStatusNotice(`${actionLabel}失败：服务端返回的配置格式无效`);
        return null;
      }
      return normalized;
    } finally {
      setMutationBusy(false);
    }
  };

  const handleOpenEditContainer = async (container: DockerContainerItem) => {
    const cfg = await fetchContainerConfigSpec(container, `读取容器 ${container.name} 配置`);
    if (!cfg) return;
    handleOpenCreateWizard({
      mode: 'edit',
      targetId: container.id,
      config: cfg,
    });
  };

  const handleOpenDuplicateContainer = async (container: DockerContainerItem) => {
    const cfg = await fetchContainerConfigSpec(container, `复制容器 ${container.name} 配置`);
    if (!cfg) return;
    const baseName = (cfg.name || container.name).replace(/-copy(-\d+)?$/, '');
    handleOpenCreateWizard({
      mode: 'duplicate',
      config: cfg,
      overrideName: `${baseName}-copy`,
    });
  };

  const handleExportContainerJson = async (container: DockerContainerItem) => {
    const cfg = await fetchContainerConfigSpec(container, `导出容器 ${container.name} 配置`);
    if (!cfg) return;
    const jsonText = `${JSON.stringify(cfg, null, 2)}\n`;
    const blob = new Blob([jsonText], { type: 'application/json;charset=utf-8' });
    const safeName = container.name.replace(/[^A-Za-z0-9_.-]/g, '_');
    triggerBrowserBlobDownload(blob, `${safeName}-docker-config.json`);
    setStatusNotice(`已导出容器 ${container.name} 的 JSON 配置文件`);
  };

  const handleCloseWizard = () => {
    if (wizardBusy || wizardImportControllerRef.current.isBusy()) return;
    wizardImportControllerRef.current.invalidateSession();
    setWizardOpen(false);
  };

  const applyImportedWizardConfig = (config: DockerContainerConfigSpec) => {
    if (wizardImportControllerRef.current.isBusy()) return;
    applyConfigToWizardForm(config);
    setWizardStep('basic');
    setWizardError(null);
    setWizardImportOpen(false);
    setWizardImportJsonText('');
    setStatusNotice(`已导入容器 JSON 配置（镜像：${config.image}），请核对后提交`);
  };

  const handleImportWizardJsonText = (rawText: string) => {
    if (wizardBusy || wizardImportControllerRef.current.isBusy()) return;
    wizardImportControllerRef.current.importJsonText(rawText, {
      onSuccess: (config) => {
        applyImportedWizardConfig(config);
      },
      onError: (error) => {
        setWizardError(error);
      },
    });
  };

  const handleImportWizardJsonFile = (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    event.target.value = '';
    if (!file || wizardBusy || wizardImportControllerRef.current.isBusy()) return;
    wizardImportControllerRef.current.readFile(file, {
      onSuccess: (config) => {
        applyImportedWizardConfig(config);
      },
      onError: (error) => {
        setWizardError(error);
      },
    });
  };

  const handleSelectWizardStep = (nextStep: 'basic' | 'network' | 'storage') => {
    if (wizardBusy || nextStep === wizardStep) return;
    if (wizardStep === 'basic' && nextStep !== 'basic') {
      const basicValidation = validateDockerWizardBasicStep({
        name: wizardName,
        image: wizardImage,
        cpuInput: wizardCpuInput,
        memoryMibInput: wizardMemMibInput,
      });
      if (!basicValidation.ok) {
        setWizardError(basicValidation.error);
        return;
      }
      setWizardError(null);
    }
    setWizardStep(nextStep);
  };

  const handleWizardNextStep = () => {
    handleSelectWizardStep(wizardStep === 'basic' ? 'network' : 'storage');
  };

  const handleSubmitContainerWizard = async (confirmHostPrivilege = false) => {
    if (wizardBusy || wizardImportControllerRef.current.isBusy()) return;
    wizardImportControllerRef.current.cancelPendingRead();
    const basicValidation = validateDockerWizardBasicStep({
      name: wizardName,
      image: wizardImage,
      cpuInput: wizardCpuInput,
      memoryMibInput: wizardMemMibInput,
    });
    if (!basicValidation.ok) {
      setWizardStep('basic');
      setWizardError(basicValidation.error);
      return;
    }
    const { trimmedName, trimmedImage } = basicValidation;
    const limitValidation = {
      cpuLimitCores: basicValidation.cpuLimitCores,
      memoryLimitBytes: basicValidation.memoryLimitBytes,
    };

    const portsPayload: Array<{
      hostIp?: string;
      hostPort?: number;
      containerPort: number;
      protocol: 'tcp' | 'udp';
    }> = [];
    for (const row of wizardPorts) {
      const cTrim = row.containerPort.trim();
      const hTrim = row.hostPort.trim();
      if (!cTrim && !hTrim) continue;
      const cPort = Number(cTrim);
      if (!Number.isInteger(cPort) || cPort < 1 || cPort > 65535) {
        setWizardStep('network');
        setWizardError('容器端口必须为 1–65535 之间的整数');
        return;
      }
      const entry: {
        hostIp?: string;
        hostPort?: number;
        containerPort: number;
        protocol: 'tcp' | 'udp';
      } = {
        containerPort: cPort,
        protocol: row.protocol,
      };
      if (hTrim) {
        const hPort = Number(hTrim);
        if (!Number.isInteger(hPort) || hPort < 1 || hPort > 65535) {
          setWizardStep('network');
          setWizardError('宿主机端口必须为 1–65535 之间的整数或留空');
          return;
        }
        entry.hostPort = hPort;
      }
      if (row.hostIp.trim()) {
        entry.hostIp = row.hostIp.trim();
      }
      portsPayload.push(entry);
    }

    const mountsPayload: Array<{
      type: 'bind' | 'volume';
      source: string;
      target: string;
      readOnly: boolean;
    }> = [];
    for (const row of wizardMounts) {
      const src = row.source.trim();
      const tgt = row.target.trim();
      if (!src && !tgt) continue;
      if (!src || !tgt) {
        setWizardStep('storage');
        setWizardError('挂载条目的来源与容器内路径均不能为空');
        return;
      }
      mountsPayload.push({
        type: row.type,
        source: src,
        target: tgt,
        readOnly: row.readOnly,
      });
    }

    const envPayload: Array<{ key: string; value: string }> = [];
    for (const row of wizardEnv) {
      const k = row.key.trim();
      if (!k && !row.value) continue;
      if (!k) {
        setWizardStep('storage');
        setWizardError('环境变量名称不能为空');
        return;
      }
      envPayload.push({ key: k, value: row.value });
    }

    const devicesPayload = wizardDevicesText
      .split('\n')
      .map((line) => line.trim())
      .filter(Boolean);

    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    const isEdit = wizardMode === 'edit';
    const actionLabel = isEdit ? `编辑重建容器 ${trimmedName}` : `创建容器 ${trimmedName}`;
    if (!ctx) {
      setWizardError(formatBackendUnavailableMessage(actionLabel));
      return;
    }

    const endpoint = isEdit ? '/api/containers/recreate' : '/api/containers/create';
    const payload: Record<string, unknown> = {
      ...(isEdit ? { id: wizardTargetId } : { start: wizardStartImmediately }),
      name: trimmedName,
      image: trimmedImage,
      restartPolicy: wizardRestartPolicy,
      network: wizardNetwork.trim() || 'bridge',
      ports: portsPayload,
      mounts: mountsPayload,
      env: envPayload,
      cpuLimitCores: limitValidation.cpuLimitCores,
      memoryLimitBytes: limitValidation.memoryLimitBytes,
      privileged: wizardPrivileged,
      devices: devicesPayload,
      ...(confirmHostPrivilege ? { confirmHostPrivilege: true } : {}),
    };

    wizardImportControllerRef.current.setBusy(true);
    setWizardBusy(true);
    setMutationBusy(true);
    setWizardError(null);
    try {
      const res = await workbenchApiPost<{
        ok?: boolean;
        containers?: unknown[];
        healthVerificationSummary?: string;
        started?: boolean;
      }>(ctx, endpoint, payload);
      if (!res.ok || !res.data) {
        const hpChallenge = parseHostPrivilegeConfirmPayload(
          res.data,
          isEdit ? 'container_recreate' : 'container_create',
        );
        if (hpChallenge) {
          setHostPrivConfirm({
            payload: hpChallenge,
            onConfirmContainer: async () => {
              await handleSubmitContainerWizard(true);
            },
          });
          return;
        }
        setWizardError(res.error || `${actionLabel}失败`);
        return;
      }
      if (Array.isArray(res.data.containers)) {
        const normalized = normalizeDockerOverviewPayload({ containers: res.data.containers });
        if (normalized) {
          setContainers(normalized.containers);
        }
      } else {
        await fetchLiveOverview({ clearNoticeOnSuccess: false });
      }
      wizardImportControllerRef.current.invalidateSession();
      setWizardOpen(false);
      setActiveTab('containers');
      setStatusNotice(
        isEdit
          ? res.data.healthVerificationSummary || `容器 ${trimmedName} 已按新配置编辑重建完成`
          : res.data.started
            ? `已创建并启动单容器：${trimmedName}`
            : `已创建单容器（未启动）：${trimmedName}`,
      );
    } finally {
      wizardImportControllerRef.current.setBusy(false);
      setWizardBusy(false);
      setMutationBusy(false);
    }
  };

  const handleOpenResourceLimitEditor = (container: DockerContainerItem) => {
    if (limitEditorContainerId === container.id) {
      setLimitEditorContainerId(null);
      setLimitEditorError(null);
      return;
    }
    setLimitEditorContainerId(container.id);
    setLimitCpuInput(container.cpuLimitCores && container.cpuLimitCores > 0 ? String(container.cpuLimitCores) : '');
    setLimitMemMibInput(
      container.memoryLimitBytes && container.memoryLimitBytes > 0
        ? String(Math.round(container.memoryLimitBytes / (1024 * 1024)))
        : '',
    );
    setLimitEditorError(null);
  };

  const handleSaveResourceLimits = async (container: DockerContainerItem) => {
    const validated = validateDockerResourceLimitInput(limitCpuInput, limitMemMibInput);
    if (!validated.ok) {
      setLimitEditorError(validated.error);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setLimitEditorError(formatBackendUnavailableMessage(`更新容器 ${container.name} 资源限制`));
      return;
    }
    setLimitEditorSaving(true);
    setLimitEditorError(null);
    try {
      const res = await workbenchApiPost<{
        ok?: boolean;
        cpuLimitCores?: number;
        memoryLimitBytes?: number;
        containers?: unknown[];
      }>(ctx, '/api/containers/resources', {
        id: container.id,
        cpuLimitCores: validated.cpuLimitCores,
        memoryLimitBytes: validated.memoryLimitBytes,
      });
      if (!res.ok || !res.data) {
        setLimitEditorError(res.error || '更新容器资源限制失败');
        return;
      }
      if (Array.isArray(res.data.containers)) {
        const normalized = normalizeDockerOverviewPayload({ containers: res.data.containers });
        if (normalized) {
          setContainers(normalized.containers);
        }
      } else {
        setContainers((prev) =>
          prev.map((c) =>
            c.id === container.id
              ? {
                  ...c,
                  cpuLimitCores: validated.cpuLimitCores,
                  memoryLimitBytes: validated.memoryLimitBytes,
                }
              : c,
          ),
        );
      }
      setLimitEditorContainerId(null);
      setStatusNotice(
        `已实时更新容器 ${container.name} 资源限制（CPU：${formatDockerCpuLimit(
          validated.cpuLimitCores,
        )}，内存：${formatDockerMemoryLimit(validated.memoryLimitBytes)}），无需重启容器`,
      );
    } finally {
      setLimitEditorSaving(false);
    }
  };

  const handleUninstallComposeEngine = async (): Promise<string | null> => {
    const actionLabel = '卸载受管 Compose 引擎';
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      const errMsg = formatBackendUnavailableMessage(actionLabel);
      setStatusNotice(errMsg);
      return errMsg;
    }
    setMutationBusy(true);
    setStatusNotice('正在卸载受管 Compose 引擎二进制（既有编排栈与 YAML 将完整保留）…');
    try {
      const res = await workbenchApiPost<{ ok?: boolean; composeEngine?: unknown }>(
        ctx,
        '/api/compose/engine/uninstall',
        {},
      );
      if (!res.ok || !res.data) {
        const errMsg = res.error || '卸载受管 Compose 引擎失败';
        setStatusNotice(errMsg);
        return errMsg;
      }
      const nextEng = res.data.composeEngine
        ? normalizeDockerComposeEnginePayload(res.data.composeEngine)
        : null;
      if (nextEng) {
        composeEngineRevisionRef.current += 1;
        setComposeEngine(nextEng);
      } else {
        await fetchLiveComposeEngine({ clearNoticeOnSuccess: false });
      }
      setStatusNotice(`已卸载受管 Compose 引擎（所有 Compose 编排栈与 YAML 定义均已保留）`);
      return null;
    } finally {
      setMutationBusy(false);
    }
  };

  const handleOpenCreateVolumeModal = () => {
    setNewVolumeName('');
    setVolumeModalError(null);
    setCreateVolumeModalOpen(true);
  };

  const handleCloseCreateVolumeModal = () => {
    if (mutationBusy) {
      return;
    }
    setCreateVolumeModalOpen(false);
    setVolumeModalError(null);
    volumeValidation.reset();
  };

  const handleCreateVolume = async () => {
    volumeValidation.setFieldErrors({}, null, false);
    const validationError = validateDockerVolumeCreateName(newVolumeName);
    if (validationError) {
      setVolumeModalError(validationError);
      volumeValidation.setFieldErrors({ name: validationError }, validationError, true);
      scheduleFocusFirstInvalidField(() => volumeFormRef.current);
      return;
    }
    const trimmedName = newVolumeName.trim();
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setVolumeModalError(formatBackendUnavailableMessage(`新建存储卷 ${trimmedName}`));
      return;
    }
    setMutationBusy(true);
    setVolumeModalError(null);
    try {
      const res = await workbenchApiPost<{
        ok?: boolean;
        volume?: unknown;
        volumes?: unknown[];
      }>(ctx, '/api/volumes/create', { name: trimmedName });
      if (!res.ok || !res.data) {
        setVolumeModalError(res.error || '新建存储卷失败');
        if (res.errorCode === 'VOLUME_ALREADY_EXISTS') {
          await fetchLiveTopology({ clearNoticeOnSuccess: false, targets: 'volumes' });
        }
        return;
      }
      if (Array.isArray(res.data.volumes)) {
        topologyRevision.current++;
        setVolumes(normalizeDockerVolumesPayload(res.data.volumes));
      } else {
        await fetchLiveTopology({ clearNoticeOnSuccess: false, targets: 'volumes' });
      }
      setCreateVolumeModalOpen(false);
      setNewVolumeName('');
      setVolumeModalError(null);
      setStatusNotice(`已新建持久化存储卷：${trimmedName}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleOpenCreateNetworkModal = () => {
    setNewNetworkName('');
    setNewNetworkSubnet('');
    setNewNetworkGateway('');
    setNewNetworkInternal(false);
    networkValidation.reset();
    setCreateNetworkModalOpen(true);
  };

  const handleCloseCreateNetworkModal = () => {
    if (mutationBusy) {
      return;
    }
    setCreateNetworkModalOpen(false);
    networkValidation.reset();
  };

  const handleCreateNetwork = async () => {
    networkValidation.setFieldErrors({}, null, false);
    const validationError = validateDockerNetworkCreateInput({
      name: newNetworkName,
      subnet: newNetworkSubnet,
      gateway: newNetworkGateway,
    });
    if (validationError) {
      const invalidField: 'name' | 'subnet' | 'gateway' =
        validationError.includes('网关')
          ? 'gateway'
          : validationError.includes('子网') || validationError.includes('CIDR')
            ? 'subnet'
            : 'name';
      networkValidation.setFieldErrors({ [invalidField]: validationError }, null, true);
      scheduleFocusFirstInvalidField(() => networkFormRef.current);
      return;
    }
    const trimmedName = newNetworkName.trim();
    const trimmedSubnet = newNetworkSubnet.trim();
    const trimmedGateway = newNetworkGateway.trim();
    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      networkValidation.setFormError(
        formatBackendUnavailableMessage(`新建 Docker 网络 ${trimmedName}`),
      );
      return;
    }
    setMutationBusy(true);
    networkValidation.setFormError(null);
    try {
      const res = await workbenchApiPost<{
        ok?: boolean;
        network?: unknown;
        networks?: unknown[];
      }>(ctx, '/api/networks/create', {
        name: trimmedName,
        driver: 'bridge',
        subnet: trimmedSubnet,
        gateway: trimmedGateway,
        internal: newNetworkInternal,
      });
      if (!res.ok || !res.data) {
        networkValidation.setFormError(res.error || '新建网络失败');
        if (res.errorCode === 'NETWORK_ALREADY_EXISTS') {
          await fetchLiveTopology({ clearNoticeOnSuccess: false, targets: 'networks' });
        }
        return;
      }
      if (Array.isArray(res.data.networks)) {
        topologyRevision.current++;
        setNetworks(normalizeDockerNetworksPayload(res.data.networks));
      } else {
        await fetchLiveTopology({ clearNoticeOnSuccess: false, targets: 'networks' });
      }
      setCreateNetworkModalOpen(false);
      setNewNetworkName('');
      setNewNetworkSubnet('');
      setNewNetworkGateway('');
      setNewNetworkInternal(false);
      networkValidation.reset();
      setStatusNotice(`已新建 Docker bridge 网络：${trimmedName}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleOpenRemoveTopologyModal = (
    target:
      | { kind: 'volume'; volume: DockerVolumeItem }
      | { kind: 'network'; network: DockerNetworkItem },
  ) => {
    setRemoveTopologyError(null);
    setRemoveTopologyTarget(target);
  };

  const handleCloseRemoveTopologyModal = () => {
    if (mutationBusy) {
      return;
    }
    setRemoveTopologyTarget(null);
    setRemoveTopologyError(null);
  };

  const handleConfirmRemoveTopology = async () => {
    const target = removeTopologyTarget;
    if (!target) {
      return;
    }
    const isVolume = target.kind === 'volume';
    const item = isVolume ? target.volume : target.network;
    if (item.protected) {
      setRemoveTopologyError(item.protectedReason || '受保护资源禁止删除');
      return;
    }
    if (item.inUse) {
      setRemoveTopologyError(
        item.containers.length > 0
          ? `仍有容器占用此资源：${item.containers.join('、')}`
          : '该资源仍被容器占用，请先停止并移除关联容器后再删除',
      );
      return;
    }

    const ctx = resolveWorkbenchRuntimeContext('dockerctl');
    if (!ctx) {
      setRemoveTopologyError(
        formatBackendUnavailableMessage(`删除${isVolume ? '存储卷' : '网络'} ${item.name}`),
      );
      return;
    }
    setMutationBusy(true);
    setRemoveTopologyError(null);
    try {
      const endpoint = isVolume ? '/api/volumes/remove' : '/api/networks/remove';
      const payload = isVolume
        ? { name: target.volume.name }
        : buildDockerNetworkRemovePayload(target.network);
      const res = await workbenchApiPost<{
        ok?: boolean;
        removed?: string;
        volumes?: unknown[];
        networks?: unknown[];
      }>(ctx, endpoint, payload);
      if (!res.ok || !res.data) {
        if (res.status === 403 || res.status === 404 || res.status === 409) {
          await fetchLiveTopology({
            clearNoticeOnSuccess: false,
            targets: isVolume ? 'volumes' : 'networks',
          });
        }
        if (res.status === 404) {
          setRemoveTopologyTarget(null);
          setRemoveTopologyError(null);
          setStatusNotice(res.error || '目标资源已不存在，清单已刷新');
          return;
        }
        setRemoveTopologyError(res.error || `删除${isVolume ? '存储卷' : '网络'}失败`);
        return;
      }
      topologyRevision.current++;
      if (isVolume) {
        if (Array.isArray(res.data.volumes)) {
          setVolumes(normalizeDockerVolumesPayload(res.data.volumes));
        } else {
          await fetchLiveTopology({ clearNoticeOnSuccess: false, targets: 'volumes' });
        }
      } else if (Array.isArray(res.data.networks)) {
        setNetworks(normalizeDockerNetworksPayload(res.data.networks));
      } else {
        await fetchLiveTopology({ clearNoticeOnSuccess: false, targets: 'networks' });
      }
      setRemoveTopologyTarget(null);
      setRemoveTopologyError(null);
      setStatusNotice(`已删除${isVolume ? '存储卷' : '网络'}：${item.name}`);
    } finally {
      setMutationBusy(false);
    }
  };

  return (
    <div
      className="hg-workbench-stack"
      data-testid="docker-workbench"
      data-load-status={loadStatus}
    >
      {overviewError ? (
        <WorkbenchErrorState
          variant="inline"
          message={overviewError}
          onRetry={() => void fetchLiveOverview()}
          retrying={refreshingOverview}
          testId="docker-overview-error-banner"
          retryTestId="docker-overview-error-retry-btn"
        />
      ) : null}

      {/* Top Summary Bento */}
      <section className="hg-dm-bento-grid" data-testid="docker-bento-summary">
        <article className="hg-dm-metric-card">
          <div className="hg-dm-card-head">
            <span className="hg-dm-card-label">运行中容器</span>
            <span className="hg-dm-card-icon">
              <HyperGlassIcon name="docker-box" size={17} />
            </span>
          </div>
          <div className="hg-dm-card-value hg-tabular-nums" data-testid="docker-bento-containers-val">
            {liveSnapshotLoaded
              ? `${containers.filter((c) => c.state === 'running').length} / ${containers.length}`
              : '未获取'}
          </div>
          <div className="hg-dm-card-sub">
            {liveSnapshotLoaded
              ? '受保护核心容器 miot_central 禁停保护已启用'
              : '尚未获取守护进程容器快照'}
          </div>
        </article>

        <article className="hg-dm-metric-card">
          <div className="hg-dm-card-head">
            <span className="hg-dm-card-label">本地镜像层</span>
            <span className="hg-dm-card-icon">
              <HyperGlassIcon name="image-layers" size={17} />
            </span>
          </div>
          <div className="hg-dm-card-value hg-tabular-nums" data-testid="docker-bento-images-val">
            {liveSnapshotLoaded ? `${images.length} 个` : '未获取'}
          </div>
          <div className="hg-dm-card-sub">
            {liveSnapshotLoaded
              ? `已同步真实镜像快照 · ${images.filter((i) => i.inUse).length} 个使用中`
              : '尚未获取本地镜像层快照'}
          </div>
        </article>

        <article className="hg-dm-metric-card">
          <div className="hg-dm-card-head">
            <span className="hg-dm-card-label">Compose 编排与网络</span>
            <span className="hg-dm-card-icon">
              <HyperGlassIcon name="compose-topology" size={17} />
            </span>
          </div>
          <div className="hg-dm-card-value hg-tabular-nums" data-testid="docker-bento-compose-val">
            {liveSnapshotLoaded
              ? `${composeStacks.length} 栈 · ${networks.length} 网络${
                  unconfirmedComposeDeployments.length > 0
                    ? ` · ${unconfirmedComposeDeployments.length} 待确认`
                    : ''
                }`
              : '未获取'}
          </div>
          <div className="hg-dm-card-sub">
            {liveSnapshotLoaded
              ? (() => {
                  const stackSummary =
                    composeStacks.length > 0
                      ? `已部署栈：${composeStacks
                          .map((s) => `${s.name}${s.pendingUpdate ? '（有待确认更新）' : ''}`)
                          .join('、')}`
                      : '当前尚未通过本面板部署 Compose 栈';
                  if (unconfirmedComposeDeployments.length === 0) {
                    return stackSummary;
                  }
                  const unconfirmedText = unconfirmedComposeDeployments
                    .map((u) => `${u.name}（${u.kind === 'update' ? '更新待确认' : '新建待确认'}）`)
                    .join('、');
                  return `${stackSummary} · 待核对部署：${unconfirmedText}`;
                })()
              : '尚未连接 Docker 守护进程接口'}
          </div>
        </article>
      </section>

      {hostPrivilege &&
      (hostPrivilege.state === 'PENDING' || hostPrivilege.state === 'ENABLED') ? (
        <div
          ref={hostPrivBannerRef}
          tabIndex={-1}
          className={
            hostPrivilege.state === 'ENABLED'
              ? 'hg-modal-danger-box'
              : `hg-modal-warn-box${hostPrivBannerHighlighted ? ' is-attention-highlight' : ''}`
          }
          role="status"
          data-testid="docker-host-privilege-banner"
        >
          <div className="hg-wb-toolbar">
            <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
              <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8 }}>
                <span
                  className={`hg-dm-status-pill ${
                    hostPrivilege.state === 'ENABLED' ? 'hg-pill-danger' : 'hg-pill-warn'
                  }`}
                >
                  {hostPrivilege.state === 'ENABLED'
                    ? '宿主级权限模式已开启'
                    : '等待 root SSH 带外授权'}
                </span>
                {hostPrivilege.state === 'PENDING' ? (
                  <span>
                    授权验证码：
                    <code
                      className="hg-tabular-nums hg-host-priv-code-chip"
                      data-testid="docker-host-privilege-pending-code"
                    >
                      {hostPrivilege.pendingCode}
                    </code>
                    <span
                      className="hg-tabular-nums"
                      data-testid="docker-host-privilege-pending-countdown"
                    >
                      {hostPrivPendingRemainingSec > 0
                        ? ` · 剩余有效期 ${hostPrivPendingRemainingSec} 秒`
                        : hostPrivSyncUiMode === 'expiry' || hostPrivSyncUiMode === 'manual'
                          ? ' · 授权码已到期，正在同步状态…'
                          : ' · 授权码可能已过期，请刷新状态或重新申请'}
                    </span>
                  </span>
                ) : (
                  <span>
                    已通过 root SSH 批准开启
                    {` · ${formatHostPrivExpiry(hostPrivilege)}`}
                  </span>
                )}
              </div>
              {hostPrivilege.state === 'PENDING' ? (
                <div style={{ fontSize: 12.5 }}>
                  请在 NAS 的 root SSH 终端执行：
                  <code className="hg-tabular-nums hg-host-priv-cmd-code">
                    {hostPrivilege.sshApproveCommand}
                  </code>
                </div>
              ) : (
                <div style={{ fontSize: 12.5 }}>
                  关闭宿主级权限仅阻止后续高权限编排与非官方 Compose 引擎运行，不会自动停止或移除既有容器；/data/docker、/nas/pool0/*/bak 与 miot_central 始终受系统保护。
                </div>
              )}
            </div>
            <div className="hg-wb-actions">
              {hostPrivilege.state === 'PENDING' ? (
                <>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    disabled={mutationBusy}
                    onClick={() =>
                      void handleCopySshCommand(hostPrivilege.sshApproveCommand, 'root SSH 授权命令')
                    }
                    data-testid="docker-host-privilege-copy-cmd-btn"
                  >
                    <span>复制 SSH 命令</span>
                  </button>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    disabled={hostPrivSyncUiMode === 'manual' || refreshingOverview || mutationBusy}
                    onClick={() => void fetchHostPrivilegeStatus({ reason: 'manual' })}
                    data-testid="docker-host-privilege-refresh-btn"
                  >
                    <span>{hostPrivSyncUiMode === 'manual' ? '刷新中…' : '刷新状态'}</span>
                  </button>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    disabled={mutationBusy}
                    onClick={() => void handleCancelPendingHostPrivilege()}
                    data-testid="docker-host-privilege-cancel-btn"
                  >
                    <span>取消申请</span>
                  </button>
                </>
              ) : (
                <button
                  id="docker-host-privilege-revoke-btn"
                  type="button"
                  className="hg-btn hg-btn-sm hg-btn-danger"
                  disabled={mutationBusy}
                  onClick={() =>
                    void handleOpenHostPrivilegeRevokeModal('docker-host-privilege-revoke-btn')
                  }
                  data-testid="docker-host-privilege-revoke-btn"
                >
                  <span>关闭并恢复普通模式</span>
                </button>
              )}
            </div>
          </div>
        </div>
      ) : null}

      {pendingContainerUpgrades.length > 0 ? (
        <div
          className="hg-modal-danger-box hg-workbench-stack"
          style={{ gap: 10 }}
          role="status"
          data-testid="docker-pending-upgrades-banner"
        >
          <div>
            <strong>检测到未完成的容器升级事务（服务中断遗留，未擅自自动回滚）：</strong>
          </div>
          {pendingContainerUpgrades.map((tx) => (
            <div key={tx.transactionId} className="hg-wb-toolbar" style={{ gap: 8 }}>
              <div className="hg-tabular-nums" style={{ flex: '1 1 260px', fontSize: 12.5 }}>
                <div>
                  <strong>{tx.containerName}</strong>（阶段：{tx.stage}）
                </div>
                <div>
                  镜像变更：{tx.originalImage || '--'} → {tx.targetImage || '--'}
                </div>
                <div>
                  {tx.inspectUnknown ? '暂时无法确认容器状态，请刷新后重试。' : <>
                    备份旧容器 {tx.backupContainerName || '--'}：
                    {tx.backupExists ? '存在' : '缺失'} · 新容器：
                    {tx.newContainerExists ? RECOVERY_STATE_LABELS[tx.newContainerState] || '状态不明' : '不存在'}
                  </>}
                </div>
                {tx.lastError ? <div>上次记录：{tx.lastError}</div> : null}
              </div>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm hg-btn-danger"
                  disabled={mutationBusy || !tx.canRollback}
                  onClick={() => void handleRecoverPendingUpgrade(tx, 'rollback')}
                  data-testid={`docker-recover-rollback-${tx.transactionId}`}
                >
                  <span>回滚到旧容器</span>
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={mutationBusy || !tx.canFinalize}
                  onClick={() => void handleRecoverPendingUpgrade(tx, 'finalize')}
                  data-testid={`docker-recover-finalize-${tx.transactionId}`}
                >
                  <span>{tx.canFinalize && unexpectedRecoveryState(tx)
                    ? `仍保留${RECOVERY_STATE_LABELS[tx.newContainerState]}的新容器，删除旧备份`
                    : '确认保留新容器并清理备份'}</span>
                </button>
              </div>
            </div>
          ))}
        </div>
      ) : null}

      {unconfirmedComposeDeployments.length > 0 ? (
        <div
          className="hg-modal-info-box"
          role="status"
          data-testid="docker-unconfirmed-compose-banner"
        >
          检测到未确认提交的 Compose 编排记录：
          {unconfirmedComposeDeployments
            .map((u) => `${u.name}（${u.kind === 'update' ? '更新待确认' : '新建待确认'}）`)
            .join('、')}
          。请在「Compose 编排」中核对并重新验证提交。
        </div>
      ) : null}

      {/* Main Workbench Panel */}
      <section className="hg-dm-panel">
        <div className="hg-wb-toolbar">
          <SegmentedControl
            role="tablist"
            idPrefix="docker-workbench"
            ariaLabel="Docker 控制台视图切换"
            value={activeTab}
            onChange={(nextId) => {
              const nextTab = nextId as 'containers' | 'images' | 'compose' | 'volumes';
              if (nextTab !== 'containers') {
                setContainerStackFilter(null);
              }
              setActiveTab(nextTab);
            }}
            options={[
              { id: 'containers', label: '容器管理', testId: 'docker-tab-containers' },
              { id: 'images', label: '镜像仓库', testId: 'docker-tab-images' },
              { id: 'compose', label: 'Compose 编排', testId: 'docker-tab-compose' },
              { id: 'volumes', label: '存储卷与网络', testId: 'docker-tab-volumes' },
            ]}
          />

          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, alignItems: 'center' }}>
            <button
              type="button"
              className="hg-btn"
              disabled={refreshingOverview || mutationBusy}
              onClick={() => {
                const scope = resolveDockerTabRefreshScope(activeTab, liveSnapshotLoaded);
                if (scope === 'images') {
                  void fetchLiveImages({ showRefreshSpinner: true });
                } else if (scope === 'topology') {
                  void fetchLiveTopology({ showRefreshSpinner: true, targets: 'both' });
                } else {
                  void fetchLiveOverview();
                }
              }}
              data-testid="docker-refresh-btn"
            >
              <HyperGlassIcon name="refresh" size={14} className={refreshingOverview ? 'hg-spin' : ''} />
              <span>{refreshingOverview ? '正在刷新…' : '刷新状态'}</span>
            </button>

            {activeTab === 'containers' ? (
              <button
                type="button"
                className="hg-btn hg-btn-sm hg-btn-primary"
                disabled={mutationBusy}
                onClick={() => handleOpenCreateWizard()}
                data-testid="docker-create-container-btn"
              >
                <HyperGlassIcon name="plus" size={14} />
                <span>新建容器</span>
              </button>
            ) : null}

            {activeTab === 'containers' && visibleSelectedIds.length > 0 ? (
              <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={mutationBusy}
                  onClick={() => void handleBatchContainerAction('start')}
                >
                  启动所选 ({visibleSelectedIds.length})
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={mutationBusy}
                  onClick={() => void handleBatchContainerAction('stop')}
                >
                  停止所选
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={mutationBusy}
                  onClick={() => void handleBatchContainerAction('restart')}
                >
                  重启所选
                </button>
              </div>
            ) : null}

            {activeTab === 'images' ? (
              <AdaptivePicker
                label="镜像排序方式"
                sheetTitle="选择镜像排序方式"
                variant="wheel"
                options={DOCKER_IMAGE_SORT_OPTIONS}
                value={imageSort}
                onChange={setImageSort}
                testId="docker-image-sort-picker"
              />
            ) : null}
          </div>
        </div>

        {/* Tab 1: Containers */}
        <div
          className="hg-dm-docker-list"
          role="tabpanel"
          id={segmentedPanelId('docker-workbench', 'containers')}
          aria-labelledby={segmentedTabId('docker-workbench', 'containers')}
          hidden={activeTab !== 'containers'}
          data-testid={activeTab === 'containers' ? 'docker-containers-list' : undefined}
        >
          {activeTab === 'containers' ? (
            <>
            {containerStackFilter ? (
              <div
                className="hg-modal-info-box hg-wb-toolbar"
                data-testid="docker-containers-stack-filter-bar"
              >
                <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8 }}>
                  <span>已按 Compose 栈筛选：</span>
                  <span className="hg-dm-status-pill hg-pill-system">{containerStackFilter}</span>
                  <span className="hg-tabular-nums" style={{ fontSize: 12.5, color: 'var(--text-secondary)' }}>
                    共 {displayedContainers.length} 个关联容器
                  </span>
                </div>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  onClick={() => setContainerStackFilter(null)}
                  data-testid="docker-containers-clear-stack-filter"
                >
                  清除筛选
                </button>
              </div>
            ) : null}
            {displayedContainers.length === 0 ? (() => {
              if (containerStackFilter) {
                return (
                  <div className="hg-modal-info-box hg-wb-toolbar" data-testid="docker-containers-stack-empty-state">
                    <span>编排栈「{containerStackFilter}」当前没有关联容器。</span>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      onClick={() => setContainerStackFilter(null)}
                    >
                      显示全部容器
                    </button>
                  </div>
                );
              }
              const emptyPresentation = resolveDockerContainersEmptyState(liveSnapshotLoaded);
              return (
                <div className="hg-modal-info-box" data-testid={emptyPresentation.testId}>
                  {emptyPresentation.message}
                </div>
              );
            })() : null}
            {displayedContainers.map((container) => {
              const isProtected =
                Boolean(container.protectedSystem) ||
                isProtectedDockerContainer(container.name);
              const upgradeEligibility = resolveDockerContainerUpgradeEligibility(container);
              const removeEligibility = resolveDockerContainerRemoveEligibility(container);
              const isChecked = selectedIds.includes(container.id);
              return (
                <div
                  key={container.id}
                  className={`hg-dm-docker-row hg-docker-container-row ${isProtected ? 'is-system' : ''}`}
                  data-testid={`docker-container-row-${container.name}`}
                >
                  <div className="hg-docker-container-col-main">
                    <div className="hg-dm-docker-main">
                      <div className="hg-dm-docker-title-row">
                        <HyperGlassCheckbox
                          checked={isChecked}
                          disabled={isProtected || (container.state === 'paused' && !isChecked)}
                          onChange={() => toggleSelectContainer(container.id)}
                          ariaLabel={`选择容器 ${container.name}`}
                        />
                        <span className="hg-dm-docker-name">{container.name}</span>
                        <span
                          className={`hg-dm-status-pill ${
                            container.state === 'running'
                              ? 'hg-pill-ok'
                              : container.state === 'restarting'
                                ? 'hg-pill-warn'
                                : 'hg-pill-neutral'
                          }`}
                        >
                          {container.state === 'running'
                            ? '● 运行中'
                            : container.state === 'restarting'
                              ? '◌ 重启中'
                              : container.state === 'paused' ? 'Ⅱ 已暂停' : '○ 已停止'}
                        </span>
                        {isProtected ? (
                          <StatusPill
                            mode="tooltip"
                            className="hg-dm-status-pill hg-pill-system"
                            testId="docker-miot-protected-badge"
                            popoverTestId="docker-miot-protected-tooltip"
                            content="小米 NAS 系统核心容器，禁止停止或删除"
                          >
                            系统核心
                          </StatusPill>
                        ) : null}
                        {container.managedByHub ? (
                          <StatusPill
                            mode="tooltip"
                            className="hg-dm-status-pill hg-pill-system"
                            testId={`docker-managed-badge-${container.name}`}
                            popoverTestId={`docker-managed-tooltip-${container.name}`}
                            content="由 Plugin Hub 托管的容器"
                          >
                            插件托管
                          </StatusPill>
                        ) : null}
                        {container.composeProject ? (
                          <StatusPill
                            mode="tooltip"
                            className="hg-dm-status-pill hg-pill-neutral"
                            testId={`docker-compose-badge-${container.name}`}
                            popoverTestId={`docker-compose-tooltip-${container.name}`}
                            content={`属于 Compose 编排栈 ${container.composeProject}`}
                          >
                            Compose · {container.composeProject}
                          </StatusPill>
                        ) : null}
                      </div>
                      <div className="hg-dm-docker-meta hg-tabular-nums">
                        <span>镜像：{container.image}</span>
                        <span>·</span>
                        <span>端口：{container.ports}</span>
                        <span>·</span>
                        <span>{container.statusText}</span>
                      </div>
                    </div>

                    <div className="hg-card-btn-pair" style={{ flexWrap: 'wrap' }}>
                      <button
                        id={`docker-logs-btn-${container.name}`}
                        type="button"
                        className="hg-btn"
                        onClick={() => handleOpenLogsModal(container)}
                        data-testid={`docker-logs-btn-${container.name}`}
                      >
                        <HyperGlassIcon name="terminal-log" size={15} />
                        <span>日志</span>
                      </button>
                      <button
                        type="button"
                        className="hg-btn"
                        disabled={isProtected || mutationBusy || container.state === 'paused'}
                        onClick={() => void handleToggleContainerState(container)}
                        data-testid={`docker-toggle-btn-${container.name}`}
                      >
                        <HyperGlassIcon
                          name={
                            container.state === 'running' || container.state === 'restarting'
                              ? 'pause'
                              : 'play'
                          }
                          size={15}
                        />
                        <span>
                          {container.state === 'running' || container.state === 'restarting'
                            ? '停止'
                            : container.state === 'paused' ? '已暂停' : '启动'}
                        </span>
                      </button>
                      {isProtected ? (
                        <button
                          id={`docker-protected-restart-btn-${container.name}`}
                          type="button"
                          className="hg-btn"
                          disabled={mutationBusy || Boolean(activePullOrComposeOp)}
                          title="重启小米 NAS 系统核心守护容器 miot_central（需高影响二次确认）"
                          onClick={() => handleOpenProtectedRestartModal(container)}
                          data-testid={`docker-protected-restart-btn-${container.name}`}
                        >
                          <HyperGlassIcon name="refresh" size={15} />
                          <span>重启</span>
                        </button>
                      ) : null}
                      {container.composeProject ? (
                        <button
                          id={`docker-upgrade-btn-${container.name}`}
                          type="button"
                          className="hg-btn"
                          disabled={mutationBusy || composeStackLoading}
                          title={`跳转到「Compose 编排」页管理编排栈 ${container.composeProject}`}
                          onClick={() =>
                            void loadComposeStackDetail(container.composeProject!, { switchTab: true })
                          }
                          data-testid={`docker-upgrade-btn-${container.name}`}
                        >
                          <HyperGlassIcon name="compose-topology" size={15} />
                          <span>管理栈</span>
                        </button>
                      ) : (
                        <button
                          id={`docker-upgrade-btn-${container.name}`}
                          type="button"
                          className="hg-btn"
                          disabled={!upgradeEligibility.supported || mutationBusy || Boolean(activePullOrComposeOp)}
                          title={
                            upgradeEligibility.reason ||
                            '拉取目标镜像并按原配置安全重建升级容器（自动核验健康并保留回滚能力）'
                          }
                          onClick={() => handleOpenUpgradeModal(container)}
                          data-testid={`docker-upgrade-btn-${container.name}`}
                        >
                          <HyperGlassIcon name="upgrade-arrow" size={15} />
                          <span>升级</span>
                        </button>
                      )}
                      <button
                        id={`docker-edit-btn-${container.name}`}
                        type="button"
                        className="hg-btn"
                        disabled={!upgradeEligibility.supported || mutationBusy || Boolean(activePullOrComposeOp)}
                        title={
                          upgradeEligibility.reason ||
                          '编辑独立容器的端口、挂载、环境变量或资源限制（安全重建并支持失败自动回滚）'
                        }
                        onClick={() => void handleOpenEditContainer(container)}
                        data-testid={`docker-edit-btn-${container.name}`}
                      >
                        <HyperGlassIcon name="settings-gear" size={15} />
                        <span>编辑</span>
                      </button>
                      <button
                        id={`docker-duplicate-btn-${container.name}`}
                        type="button"
                        className="hg-btn"
                        disabled={!upgradeEligibility.supported || mutationBusy}
                        title={
                          upgradeEligibility.reason ||
                          '以当前容器配置预填创建向导，快速复制新实例'
                        }
                        onClick={() => void handleOpenDuplicateContainer(container)}
                        data-testid={`docker-duplicate-btn-${container.name}`}
                      >
                        <HyperGlassIcon name="docker-box" size={15} />
                        <span>复制</span>
                      </button>
                      <button
                        id={`docker-export-btn-${container.name}`}
                        type="button"
                        className="hg-btn"
                        disabled={!upgradeEligibility.supported || mutationBusy}
                        title={
                          upgradeEligibility.reason ||
                          '导出脱敏后的独立容器 JSON 配置文件（可重新导入向导）'
                        }
                        onClick={() => void handleExportContainerJson(container)}
                        data-testid={`docker-export-btn-${container.name}`}
                      >
                        <HyperGlassIcon name="download-install" size={15} />
                        <span>导出 JSON</span>
                      </button>
                      <button
                        id={`docker-remove-container-btn-${container.name}`}
                        type="button"
                        className="hg-btn hg-btn-danger-subtle"
                        disabled={!removeEligibility.allowed || mutationBusy || Boolean(activePullOrComposeOp)}
                        title={removeEligibility.reason || `删除已停止容器 ${container.name}（保留数据卷与挂载目录）`}
                        onClick={() => handleOpenRemoveContainerModal(container)}
                        data-testid={`docker-remove-container-btn-${container.name}`}
                      >
                        <HyperGlassIcon name="trash-uninstall" size={15} />
                        <span>删除</span>
                      </button>
                    </div>
                  </div>

                  <div className="hg-docker-container-col-stats hg-tabular-nums">
                    <div className="hg-dm-docker-stat-cell">
                      <span>CPU 占用</span>
                      <strong>
                        {(Number.isFinite(container.cpuPercent) ? container.cpuPercent : 0).toFixed(1)}%
                      </strong>
                      <span
                        className="hg-docker-limit-badge"
                        data-testid={`docker-cpu-limit-${container.name}`}
                      >
                        上限 {formatDockerCpuLimit(container.cpuLimitCores)}
                      </span>
                    </div>
                    <div className="hg-dm-docker-stat-cell">
                      <span>内存占用</span>
                      <strong>{container.memoryText}</strong>
                      <span
                        className="hg-docker-limit-badge"
                        data-testid={`docker-mem-limit-${container.name}`}
                      >
                        上限 {formatDockerMemoryLimit(container.memoryLimitBytes)}
                      </span>
                    </div>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm hg-docker-limits-trigger"
                      disabled={isProtected || mutationBusy || limitEditorSaving}
                      title={
                        isProtected
                          ? '系统核心容器 miot_central 禁止调整实时资源限制'
                          : '在线调整 CPU 核数与内存上限（docker update 实时生效，无需重启容器）'
                      }
                      aria-expanded={limitEditorContainerId === container.id}
                      onClick={() => handleOpenResourceLimitEditor(container)}
                      data-testid={`docker-limits-btn-${container.name}`}
                    >
                      <HyperGlassIcon name="speed-gauge" size={13} />
                      <span>资源限制</span>
                    </button>
                  </div>

                  {/* Category III Dual-Line Restart Policy Picker */}
                  <div className="hg-docker-container-col-policy">
                    <AdaptivePicker
                      label="重启策略"
                      sheetTitle="设置重启策略"
                      variant="dual-line"
                      options={DOCKER_RESTART_POLICY_OPTIONS}
                      value={container.restartPolicy}
                      disabled={isProtected || mutationBusy}
                      onChange={(next) => void handleRestartPolicyChange(container.id, next)}
                      testId={`docker-restart-picker-${container.name}`}
                    />
                  </div>

                  {limitEditorContainerId === container.id ? (
                    <div
                      className="hg-docker-limits-popover"
                      role="region"
                      aria-label={`设置 ${container.name} 实时资源限制`}
                      data-testid={`docker-limits-popover-${container.name}`}
                    >
                      <div className="hg-docker-limits-popover-head">
                        <strong>实时资源限制（{container.name}）</strong>
                        <span className="hg-field-hint" style={{ margin: 0 }}>
                          通过 <code>docker update</code> 热生效，无需重启容器；留空或填 0 表示取消限制
                        </span>
                      </div>
                      <div className="hg-docker-limits-fields">
                        <div>
                          <label
                            className="hg-field-label"
                            htmlFor={`docker-limit-cpu-input-${container.id}`}
                          >
                            CPU 上限（核数，如 0.5 / 1 / 2）
                          </label>
                          <HyperGlassNumberInput
                            id={`docker-limit-cpu-input-${container.id}`}
                            min={0}
                            max={128}
                            step={0.25}
                            stepperLabel="CPU 上限"
                            inputClassName="hg-tabular-nums"
                            placeholder="0 表示不限制"
                            value={limitCpuInput}
                            disabled={limitEditorSaving}
                            onChange={setLimitCpuInput}
                            data-testid={`docker-limit-cpu-input-${container.name}`}
                          />
                        </div>
                        <div>
                          <label
                            className="hg-field-label"
                            htmlFor={`docker-limit-mem-input-${container.id}`}
                          >
                            内存上限（MiB，16–{DOCKER_MAX_MEMORY_LIMIT_MIB}）
                          </label>
                          <HyperGlassNumberInput
                            id={`docker-limit-mem-input-${container.id}`}
                            min={0}
                            max={DOCKER_MAX_MEMORY_LIMIT_MIB}
                            step={64}
                            stepperLabel="内存上限"
                            inputClassName="hg-tabular-nums"
                            placeholder="0 表示不限制"
                            value={limitMemMibInput}
                            disabled={limitEditorSaving}
                            onChange={setLimitMemMibInput}
                            data-testid={`docker-limit-mem-input-${container.name}`}
                          />
                        </div>
                      </div>
                      <div className="hg-docker-limits-presets">
                        <span className="hg-field-hint" style={{ margin: 0 }}>
                          常用内存档位：
                        </span>
                        {[256, 512, 1024, 2048, 0].map((mib) => (
                          <button
                            key={mib}
                            type="button"
                            className="hg-btn hg-btn-sm"
                            disabled={limitEditorSaving}
                            onClick={() => setLimitMemMibInput(mib === 0 ? '' : String(mib))}
                          >
                            {mib === 0 ? '不限' : mib >= 1024 ? `${mib / 1024} GiB` : `${mib} MiB`}
                          </button>
                        ))}
                      </div>
                      {limitEditorError ? (
                        <div className="hg-modal-danger-box" role="alert">
                          {limitEditorError}
                        </div>
                      ) : null}
                      <div className="hg-wb-actions" style={{ justifyContent: 'flex-end' }}>
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          disabled={limitEditorSaving}
                          onClick={() => {
                            setLimitEditorContainerId(null);
                            setLimitEditorError(null);
                          }}
                        >
                          取消
                        </button>
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm hg-btn-primary"
                          disabled={limitEditorSaving}
                          onClick={() => void handleSaveResourceLimits(container)}
                          data-testid={`docker-limits-save-btn-${container.name}`}
                        >
                          <span>{limitEditorSaving ? '正在应用…' : '应用实时限制'}</span>
                        </button>
                      </div>
                    </div>
                  ) : null}
                </div>
              );
            })}
            </>
          ) : null}
        </div>

        {/* Tab 2: Images */}
        <div
          className="hg-workbench-stack"
          role="tabpanel"
          id={segmentedPanelId('docker-workbench', 'images')}
          aria-labelledby={segmentedTabId('docker-workbench', 'images')}
          hidden={activeTab !== 'images'}
          data-testid={activeTab === 'images' ? 'docker-images-view' : undefined}
        >
          {activeTab === 'images' ? (
            <>
            <div className="hg-folder-new-row">
              <input
                type="text"
                className="hg-input"
                aria-label="镜像名称与标签"
                aria-invalid={pullImageError ? true : undefined}
                aria-describedby={pullImageError ? 'docker-pull-image-error' : undefined}
                placeholder="输入镜像名称与标签（如 lscr.io/linuxserver/transmission:latest）"
                value={pullInput}
                disabled={Boolean(activePullOrComposeOp) || mutationBusy}
                onChange={(e) => {
                  setPullInput(e.target.value);
                  if (pullImageError) {
                    setPullImageError(null);
                  }
                }}
              />
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                disabled={!pullInput.trim() || Boolean(activePullOrComposeOp) || mutationBusy}
                onClick={() => void handlePullImage()}
                data-testid="docker-pull-image-btn"
              >
                <HyperGlassIcon name="download-install" size={15} />
                <span>{activePullOrComposeOp?.kind === 'pull_image' ? '正在拉取镜像…' : '拉取镜像'}</span>
              </button>
            </div>
            {pullImageError ? (
              <div
                id="docker-pull-image-error"
                role="alert"
                className="hg-modal-danger-box"
                data-testid="docker-pull-image-error"
              >
                {pullImageError}
              </div>
            ) : null}

            <div className="hg-dm-docker-list">
              {sortedImages.length === 0 ? (
                <div className="hg-modal-info-box" data-testid="docker-images-live-empty-state">
                  {!liveSnapshotLoaded
                    ? '尚未获取到 Docker 本地镜像列表，请刷新重试。'
                    : '当前暂无本地 Docker 镜像。'}
                </div>
              ) : null}
              {sortedImages.map((img) => {
                const imageRowKey = `${encodeURIComponent(img.repository)}:${encodeURIComponent(img.tag)}:${encodeURIComponent(img.id)}`;
                return (
                <div
                  key={imageRowKey}
                  className="hg-dm-docker-row"
                  data-testid={`docker-image-row-${img.repository}`}
                >
                  <div className="hg-dm-docker-main">
                    <div className="hg-dm-docker-title-row">
                      <span className="hg-dm-docker-name">
                        {img.repository}:{img.tag}
                      </span>
                      <span
                        className={`hg-dm-status-pill ${
                          img.inUse ? 'hg-pill-ok' : 'hg-pill-neutral'
                        }`}
                      >
                        {img.inUse ? '使用中' : '未挂载'}
                      </span>
                    </div>
                    <div className="hg-dm-docker-meta hg-tabular-nums">
                      <span>镜像 ID：{img.id}</span>
                      <span>·</span>
                      <span>{img.pulledAtLabel}</span>
                      <span>·</span>
                      <span>{img.createdAtLabel}</span>
                    </div>
                  </div>
                  <div className="hg-dm-docker-stat-cell hg-tabular-nums">
                    <span>体积</span>
                    <strong>{img.sizeText}</strong>
                  </div>
                  <div className="hg-wb-actions" style={{ flexWrap: 'wrap' }}>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm hg-btn-primary"
                      disabled={mutationBusy}
                      onClick={() => {
                        const ref =
                          img.tag && img.tag !== '<none>' ? `${img.repository}:${img.tag}` : img.id;
                        handleOpenCreateWizard({ image: ref, mode: 'create' });
                      }}
                      data-testid={`docker-image-run-${img.repository}`}
                    >
                      <HyperGlassIcon name="play" size={14} />
                      <span>运行</span>
                    </button>
                    {!img.inUse ? (
                      <button
                        id={`docker-image-remove-btn-${imageRowKey}`}
                        type="button"
                        className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                        disabled={mutationBusy}
                        onClick={() => {
                          const ref =
                            img.tag && img.tag !== '<none>' ? `${img.repository}:${img.tag}` : img.id;
                          confirmAction.requestConfirm({
                            modalId: 'docker-confirm-remove-image-modal',
                            title: '删除 Docker 镜像',
                            subtitle: `${ref} · ${img.sizeText}`,
                            warning:
                              '删除后将从本机 Docker 镜像库移除该未使用镜像，后续如需再次创建容器需要重新拉取；既有容器与持久化数据卷不受影响。',
                            confirmLabel: '确认删除镜像',
                            busyLabel: '正在删除镜像…',
                            triggerElementId: `docker-image-remove-btn-${imageRowKey}`,
                            onConfirm: () => handleRemoveImage(img),
                          });
                        }}
                        data-testid={`docker-image-remove-${img.repository}`}
                      >
                        删除镜像
                      </button>
                    ) : null}
                  </div>
                </div>
                );
              })}
            </div>
            </>
          ) : null}
        </div>

        {/* Tab 3: Compose */}
        <div
          className="hg-workbench-stack"
          role="tabpanel"
          id={segmentedPanelId('docker-workbench', 'compose')}
          aria-labelledby={segmentedTabId('docker-workbench', 'compose')}
          hidden={activeTab !== 'compose'}
          data-testid={activeTab === 'compose' ? 'docker-compose-view' : undefined}
        >
          {activeTab === 'compose' ? (
            <>
            {/* Collapsible Host-Level Privilege Control Panel (Collapsed by default when DISABLED) */}
            <div className="hg-modal-info-box" data-testid="docker-host-privilege-panel">
              <div className="hg-wb-toolbar">
                <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8 }}>
                  <span style={{ fontWeight: 600 }}>宿主级权限模式（需 root SSH 审批）</span>
                  <span
                    className={`hg-dm-status-pill ${
                      hostPrivilege?.state === 'ENABLED'
                        ? 'hg-pill-danger'
                        : hostPrivilege?.state === 'PENDING'
                          ? 'hg-pill-warn'
                          : 'hg-pill-neutral'
                    }`}
                  >
                    {hostPrivilege?.state === 'ENABLED'
                      ? '当前：已开启'
                      : hostPrivilege?.state === 'PENDING'
                        ? '当前：等待 SSH 批准'
                        : '当前：普通编排模式（默认）'}
                  </span>
                </div>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  aria-expanded={hostPrivPanelOpen}
                  aria-controls="docker-host-privilege-panel-content"
                  onClick={() => setHostPrivPanelOpen((prev) => !prev)}
                  data-testid="docker-host-privilege-panel-toggle"
                >
                  <span>{hostPrivPanelOpen ? '收起说明' : '查看说明与权限管理'}</span>
                </button>
              </div>
              {hostPrivPanelOpen ? (
                <div id="docker-host-privilege-panel-content" className="hg-workbench-stack" style={{ marginTop: 10 }}>
                  <p style={{ margin: 0, fontSize: 13, color: 'var(--text-secondary)' }}>
                    开启后将允许在 Compose 中使用特权模式（privileged）、宿主机网络与命名空间、硬件设备直通、内核能力（cap_add）、数据池外目录挂载，以及自定义来源的 Compose 引擎。每次高权限部署前仍会弹出二次风险核对；/data/docker、/nas/pool0/*/bak 与 miot_central 系统核心容器始终禁止触碰。
                  </p>
                  <p style={{ margin: 0, fontSize: 13, color: 'var(--text-secondary)' }}>
                    安全提醒：赋予容器特权模式或挂载 Docker Socket 后，容器内进程可具备接近宿主机 root 的控制能力，甚至可能以 root 身份在 NAS 上执行任意命令。关闭该模式只会阻止后续高权限操作与非官方引擎，不会自动停止运行中的容器。
                  </p>
                  <div className="hg-wb-actions">
                    {hostPrivilege?.state === 'ENABLED' ? (
                      <button
                        id="docker-host-privilege-panel-revoke-btn"
                        type="button"
                        className="hg-btn hg-btn-sm hg-btn-danger"
                        disabled={mutationBusy}
                        onClick={() =>
                          void handleOpenHostPrivilegeRevokeModal(
                            'docker-host-privilege-panel-revoke-btn',
                          )
                        }
                        data-testid="docker-host-privilege-panel-revoke-btn"
                      >
                        <span>关闭并恢复普通模式</span>
                      </button>
                    ) : hostPrivilege?.state === 'PENDING' ? (
                      <>
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          disabled={mutationBusy}
                          onClick={() =>
                            void handleCopySshCommand(
                              hostPrivilege.sshApproveCommand,
                              'root SSH 授权命令',
                            )
                          }
                        >
                          <span>复制 SSH 授权命令</span>
                        </button>
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          disabled={mutationBusy}
                          onClick={() => void handleCancelPendingHostPrivilege()}
                        >
                          <span>取消申请</span>
                        </button>
                      </>
                    ) : (
                      <button
                        id="docker-host-privilege-request-btn"
                        type="button"
                        className="hg-btn hg-btn-sm hg-btn-primary"
                        disabled={mutationBusy}
                        onClick={() => void handleOpenHostPrivilegeRequestModal()}
                        data-testid="docker-host-privilege-request-btn"
                      >
                        <span>申请开启宿主级权限</span>
                      </button>
                    )}
                  </div>
                </div>
              ) : null}
            </div>

            {/* Compose Engine Status & On-Demand Managed Installer */}
            {(() => {
              const composeEngineHealthy = isDockerComposeEngineHealthy(
                composeEngine,
                Boolean(activeComposeEngineOp),
              );
              const composePresentation = resolveDockerComposeEnginePresentation(
                composeEngine,
                liveSnapshotLoaded,
              );
              const isComposeEnginePanelOpen =
                liveSnapshotLoaded && composeEngine
                  ? !composeEngineHealthy || composeEnginePanelExpanded || composeCustomOpen
                  : Boolean(activeComposeEngineOp) || composeEnginePanelExpanded;
              const installOfficialIsPrimary = Boolean(
                composeEngine && !composePresentation.activeAvailable,
              );
              const installCustomIsPrimary = Boolean(
                composeEngine && !composePresentation.activeAvailable,
              );

              return (
                <div
                  className="hg-modal-info-box hg-engine-bar"
                  data-testid="docker-compose-engine-panel"
                >
                  <div className="hg-engine-bar-head">
                    <div className="hg-engine-bar-summary">
                      <span
                        className={`hg-dm-status-pill ${composePresentation.statusBadge.tone}`}
                        data-testid="docker-compose-engine-status-pill"
                      >
                        {composePresentation.statusBadge.label}
                      </span>
                      <span className="hg-engine-bar-title">Compose 引擎</span>
                      <span className="hg-engine-bar-meta hg-tabular-nums">
                        {composePresentation.activeEngineLabel}
                      </span>
                    </div>
                    {composeEngineHealthy || !liveSnapshotLoaded || !composeEngine ? (
                      <button
                        type="button"
                        className="hg-btn hg-btn-sm hg-engine-bar-toggle"
                        aria-expanded={isComposeEnginePanelOpen}
                        onClick={() => setComposeEnginePanelExpanded((prev) => !prev)}
                        data-testid="docker-compose-engine-panel-toggle"
                      >
                        <span>{isComposeEnginePanelOpen ? '收起管理' : '引擎管理'}</span>
                        <HyperGlassIcon
                          name="chevron-down"
                          size={14}
                          className={isComposeEnginePanelOpen ? 'hg-chevron-rotated' : ''}
                        />
                      </button>
                    ) : null}
                  </div>

                  {isComposeEnginePanelOpen ? (
                    <div
                      className="hg-engine-bar-body"
                      data-testid="docker-compose-engine-details"
                    >
                      <div className="hg-wb-toolbar">
                        <div>
                          <div className="hg-field-hint" style={{ marginTop: 0 }}>
                            {composeCustomOpen
                              ? '本次安装只使用下方指定的 HTTPS 地址。'
                              : 'NAS 将同时测速 GitHub 官方源和 DaoCloud，自动选择下载源，下载失败时切换。'}
                          </div>
                          {composeEngine ? (
                            <div
                              className="hg-status-strip"
                              style={{ marginTop: 8, marginBottom: 0, padding: '6px 10px' }}
                            >
                              {composePresentation.activeAvailable ? (
                                <>
                                  <span className="hg-status-chip hg-tabular-nums">
                                    当前引擎：{composePresentation.activeEngineLabel}
                                  </span>
                                  {composeEngine.binaryPath ? (
                                    <span className="hg-status-chip hg-tabular-nums">
                                      路径：{composeEngine.binaryPath}
                                    </span>
                                  ) : null}
                                  <span
                                    className="hg-status-chip"
                                    style={
                                      composePresentation.managedCopyUntrusted
                                        ? { color: 'var(--status-danger-text)' }
                                        : undefined
                                    }
                                    data-testid="docker-compose-managed-copy-chip"
                                  >
                                    {composePresentation.managedCopyLabel}
                                  </span>
                                  {composeEngine.managedInstalled && composeEngine.managedDigestTrustSource ? (
                                    <span className="hg-status-chip">
                                      摘要来源：{formatDigestTrustLabel(composeEngine.managedDigestTrustSource)}
                                    </span>
                                  ) : null}
                                </>
                              ) : composePresentation.managedCopyUntrusted ? (
                                <>
                                  <span className="hg-status-chip">当前引擎：不可用</span>
                                  <span
                                    className="hg-status-chip"
                                    style={{ color: 'var(--status-danger-text)' }}
                                    data-testid="docker-compose-managed-copy-chip"
                                  >
                                    {composeEngine.managedUntrustedReason ||
                                      '当前受管 Compose 二进制未匹配官方可信 SHA-256，已禁止执行。'}
                                  </span>
                                </>
                              ) : (
                                <>
                                  <span className="hg-status-chip">当前引擎：未安装</span>
                                  <span
                                    className="hg-status-chip hg-tabular-nums"
                                    data-testid="docker-compose-managed-copy-chip"
                                  >
                                    {composePresentation.managedCopyLabel} · 目标版本 {composeEngine.defaultRelease.version}（ARM64）
                                  </span>
                                </>
                              )}
                            </div>
                          ) : null}
                        </div>
                        <div className="hg-wb-actions">
                          <button
                            type="button"
                            className="hg-btn"
                            disabled={refreshingComposeEngine || Boolean(activeComposeEngineOp) || mutationBusy}
                            onClick={() => void fetchLiveComposeEngine({ showSpinner: true, forceRefresh: true })}
                            data-testid="docker-compose-engine-refresh-btn"
                          >
                            <HyperGlassIcon
                              name="refresh"
                              size={14}
                              className={refreshingComposeEngine ? 'hg-spin' : ''}
                            />
                            <span>{refreshingComposeEngine ? '探测中…' : '重新探测'}</span>
                          </button>
                          {!composeCustomOpen && (
                            <button
                              type="button"
                              className={installOfficialIsPrimary ? 'hg-btn hg-btn-primary' : 'hg-btn'}
                              disabled={Boolean(activeComposeEngineOp) || mutationBusy}
                              onClick={() => void handleInstallComposeEngine('official')}
                              data-testid="docker-compose-engine-install-official"
                            >
                              <HyperGlassIcon name="download-install" size={14} />
                              <span>
                                {activeComposeEngineOp
                                  ? '正在安装受管引擎…'
                                  : composeEngine?.managedInstalled
                                    ? `自动选源重装 ${composeEngine.defaultRelease.version}`
                                    : `自动选源安装 ${composeEngine?.defaultRelease.version ?? 'v2.40.3'}`}
                              </span>
                            </button>
                          )}
                          <button
                            type="button"
                            className="hg-btn"
                            disabled={Boolean(activeComposeEngineOp) || mutationBusy}
                            onClick={() => setComposeCustomOpen((prev) => !prev)}
                            data-testid="docker-compose-engine-custom-toggle"
                          >
                            <span>{composeCustomOpen ? '切回自动选源' : '指定下载地址'}</span>
                          </button>
                          {composeEngine?.canUninstallManaged ? (
                            <button
                              id="docker-compose-engine-uninstall-btn"
                              type="button"
                              className="hg-btn hg-btn-danger-subtle"
                              disabled={Boolean(activeComposeEngineOp) || mutationBusy}
                              onClick={() => {
                                confirmAction.requestConfirm({
                                  modalId: 'docker-confirm-uninstall-compose-modal',
                                  title: '卸载受管 Compose 引擎',
                                  subtitle: composeEngine.version
                                    ? `Docker Compose ${composeEngine.version}`
                                    : '受管 Docker Compose 引擎',
                                  warning:
                                    '卸载后将移除插件托管的 Docker Compose 引擎二进制，未安装系统级引擎前将无法执行编排栈部署与重建；既有编排栈配置、YAML 文件与运行中的容器会完整保留。',
                                  confirmLabel: '确认卸载引擎',
                                  busyLabel: '正在卸载引擎…',
                                  triggerElementId: 'docker-compose-engine-uninstall-btn',
                                  onConfirm: () => handleUninstallComposeEngine(),
                                });
                              }}
                              data-testid="docker-compose-engine-uninstall"
                            >
                              <HyperGlassIcon name="close" size={14} />
                              <span>卸载受管引擎</span>
                            </button>
                          ) : null}
                        </div>
                      </div>
                      {composeCustomOpen ? (
                        <div
                          className="hg-workbench-stack"
                          style={{ marginTop: 12 }}
                          data-testid="docker-compose-engine-custom-form"
                        >
                          <div>
                            <label className="hg-field-label" htmlFor="docker-compose-custom-url">
                              自定义下载地址（公网 HTTPS）
                            </label>
                            <input
                              id="docker-compose-custom-url"
                              type="url"
                              className="hg-input hg-tabular-nums"
                              placeholder="https://github.com/docker/compose/releases/download/v2.40.3/docker-compose-linux-aarch64"
                              value={composeCustomUrl}
                              disabled={Boolean(activeComposeEngineOp) || mutationBusy}
                              onChange={(e) => setComposeCustomUrl(e.target.value)}
                              data-testid="docker-compose-custom-url-input"
                            />
                          </div>
                          <div>
                            <label className="hg-field-label" htmlFor="docker-compose-custom-sha256">
                              预期 SHA-256 校验摘要（可选；若上游提供摘要建议优先填写）
                            </label>
                            <input
                              id="docker-compose-custom-sha256"
                              type="text"
                              className="hg-input hg-tabular-nums"
                              placeholder="普通模式仅允许官方可信 SHA-256；宿主级模式留空将计算并记录落盘 SHA-256 仅防篡改，不验证发布者真实性"
                              value={composeCustomSha256}
                              disabled={Boolean(activeComposeEngineOp) || mutationBusy}
                              onChange={(e) => setComposeCustomSha256(e.target.value)}
                              data-testid="docker-compose-custom-sha256-input"
                            />
                          </div>
                          <div className="hg-wb-actions">
                            <button
                              type="button"
                              className={installCustomIsPrimary ? 'hg-btn hg-btn-primary' : 'hg-btn'}
                              disabled={Boolean(activeComposeEngineOp) || mutationBusy || !composeCustomUrl.trim()}
                              onClick={() => void handleInstallComposeEngine('custom')}
                              data-testid="docker-compose-engine-install-custom"
                            >
                              <span>{activeComposeEngineOp ? '正在安装受管引擎…' : '从指定地址安装'}</span>
                            </button>
                          </div>
                        </div>
                      ) : null}
                    </div>
                  ) : null}
                </div>
              );
            })()}

            {/* Managed Compose Stacks List */}
            <div className="hg-modal-info-box hg-compose-stacks-card" data-testid="docker-compose-stack-list">
              <div className="hg-wb-toolbar">
                <div className="hg-dm-panel-title-wrap">
                  <span className="hg-dm-section-icon">
                    <HyperGlassIcon name="compose-topology" size={17} />
                  </span>
                  <h2 className="hg-dm-panel-title">已管理 Compose 编排栈</h2>
                  <span
                    className="hg-dm-status-pill hg-pill-system hg-tabular-nums"
                    data-testid="docker-compose-stacks-count"
                  >
                    {composeStackRows.length} 个
                  </span>
                </div>
                <div className="hg-wb-actions">
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    disabled={mutationBusy || composeStackLoading}
                    onClick={() => handleNewComposeStack()}
                    data-testid="docker-compose-new-stack-btn"
                  >
                    <HyperGlassIcon name="plus" size={14} />
                    <span>新建编排栈</span>
                  </button>
                </div>
              </div>
              {composeStackRows.length === 0 ? (
                <div
                  className="hg-wb-muted-text"
                  style={{ fontSize: 13 }}
                  data-testid="docker-compose-stacks-empty"
                >
                  {liveSnapshotLoaded
                    ? '尚未部署受管 Compose 编排栈。可在下方编辑 YAML 与栈内 .env 变量后直接部署。'
                    : '尚未获取 Compose 编排栈快照。'}
                </div>
              ) : (
                <div className="hg-compose-stack-list" data-testid="docker-compose-stacks-list">
                  {composeStackRows.map((row) => {
                    const managedStack = composeStackByName.get(row.name) ?? null;
                    if (!managedStack) {
                      return (
                        <div
                          key={row.name}
                          className="hg-compose-stack-row"
                          data-testid={`docker-compose-stack-row-${row.name}`}
                        >
                          <div className="hg-compose-stack-main">
                            <div className="hg-compose-stack-head">
                              <span className="hg-dm-drive-model">{row.name}</span>
                              {row.pendingBadge ? (
                                <span
                                  className="hg-dm-status-pill hg-pill-warn"
                                  data-testid={`docker-compose-stack-pending-${row.name}`}
                                >
                                  {row.pendingBadge}
                                </span>
                              ) : null}
                            </div>
                            <div className="hg-dm-docker-meta hg-tabular-nums">
                              <span data-testid={`docker-compose-stack-containers-${row.name}`}>
                                {row.containerCount > 0
                                  ? `容器 ${row.runningContainerCount}/${row.containerCount} 运行中`
                                  : '0 个容器'}
                              </span>
                              {row.updatedAt > 0 ? (
                                <>
                                  <span>·</span>
                                  <span>最近更新：{formatComposeStackUpdatedAt(row.updatedAt)}</span>
                                </>
                              ) : null}
                              <span>·</span>
                              <span>待宿主级权限确认后纳管</span>
                            </div>
                          </div>
                          <div className="hg-wb-actions hg-compose-stack-actions">
                            <button
                              type="button"
                              className="hg-btn hg-btn-sm"
                              onClick={() => handleRequestComposeStackNameFill(row.name)}
                              data-testid={`docker-compose-stack-edit-${row.name}`}
                            >
                              <span>仅填入栈名</span>
                            </button>
                            <button
                              type="button"
                              className="hg-btn hg-btn-sm"
                              onClick={() => {
                                setContainerStackFilter(row.name);
                                setSelectedIds((prev) =>
                                  filterSelectedContainerIds(prev, containers, row.name),
                                );
                                setActiveTab('containers');
                              }}
                              data-testid={`docker-compose-stack-inspect-${row.name}`}
                            >
                              <span>查看容器</span>
                            </button>
                          </div>
                        </div>
                      );
                    }
                    const isSelected = selectedComposeStack === managedStack.name;
                    const statusLabel =
                      managedStack.status === 'running'
                        ? '● 运行中'
                        : managedStack.status === 'partial'
                          ? '◐ 部分运行'
                          : managedStack.status === 'stopped'
                            ? '○ 已停止'
                            : '○ 未启动';
                    const statusPillClass =
                      managedStack.status === 'running'
                        ? 'hg-pill-ok'
                        : managedStack.status === 'partial'
                          ? 'hg-pill-warn'
                          : 'hg-pill-neutral';
                    const actionDisabled =
                      mutationBusy || Boolean(activePullOrComposeOp) || composeStackLoading;
                    const lifecycleControls = resolveComposeStackLifecycleControls(managedStack);
                    return (
                      <div
                        key={row.name}
                        className={`hg-compose-stack-row${isSelected ? ' is-selected' : ''}`}
                        data-testid={`docker-compose-stack-row-${row.name}`}
                      >
                        <div className="hg-compose-stack-main">
                          <div className="hg-compose-stack-head">
                            <span className="hg-dm-drive-model">{row.name}</span>
                            <span
                              className={`hg-dm-status-pill ${statusPillClass}`}
                              data-testid={`docker-compose-stack-status-${row.name}`}
                            >
                              {statusLabel}
                            </span>
                            {managedStack.hasEnv ? (
                              <span
                                className="hg-dm-status-pill hg-pill-system hg-tabular-nums"
                                title="已配置栈内独立 .env 变量文件"
                              >
                                .env · {managedStack.envCount ?? 0}
                              </span>
                            ) : null}
                            {row.pendingBadge ? (
                              <span
                                className="hg-dm-status-pill hg-pill-warn"
                                data-testid={`docker-compose-stack-pending-${row.name}`}
                              >
                                {row.pendingBadge}
                              </span>
                            ) : null}
                          </div>
                          <div className="hg-dm-docker-meta hg-tabular-nums">
                            <span>服务 {managedStack.serviceCount ?? 0} 个</span>
                            <span>·</span>
                            <span data-testid={`docker-compose-stack-containers-${row.name}`}>
                              容器 {managedStack.runningCount ?? row.runningContainerCount}/
                              {managedStack.totalCount ?? row.containerCount} 运行中
                            </span>
                            {row.updatedAt > 0 ? (
                              <>
                                <span>·</span>
                                <span>最近更新：{formatComposeStackUpdatedAt(row.updatedAt)}</span>
                              </>
                            ) : null}
                            {lifecycleControls.isEmptyStack ? (
                              <>
                                <span>·</span>
                                <span data-testid={`docker-compose-empty-hint-${row.name}`}>
                                  已保留配置，点击「重新部署」重建容器
                                </span>
                              </>
                            ) : null}
                            {managedStack.containers && managedStack.containers.length > 0 ? (
                              <>
                                <span>·</span>
                                <span>
                                  {managedStack.containers
                                    .slice(0, 3)
                                    .map((c) => c.name)
                                    .join('、')}
                                  {managedStack.containers.length > 3
                                    ? ` 等 ${managedStack.containers.length} 个`
                                    : ''}
                                </span>
                              </>
                            ) : null}
                          </div>
                        </div>
                        <div className="hg-wb-actions hg-compose-stack-actions">
                          <button
                            type="button"
                            className={`hg-btn hg-btn-sm${isSelected ? ' hg-btn-primary' : ''}`}
                            disabled={composeStackLoading}
                            onClick={() => void loadComposeStackDetail(managedStack.name)}
                            data-testid={`docker-compose-edit-btn-${row.name}`}
                          >
                            <span>{isSelected ? '编辑中' : '编辑'}</span>
                          </button>
                          <button
                            type="button"
                            className="hg-btn hg-btn-sm"
                            onClick={() => handleRequestComposeStackNameFill(row.name)}
                            data-testid={`docker-compose-stack-edit-${row.name}`}
                          >
                            <span>仅填入栈名</span>
                          </button>
                          <button
                            type="button"
                            className="hg-btn hg-btn-sm"
                            onClick={() => {
                              setContainerStackFilter(row.name);
                              setSelectedIds((prev) =>
                                filterSelectedContainerIds(prev, containers, row.name),
                              );
                              setActiveTab('containers');
                            }}
                            data-testid={`docker-compose-stack-inspect-${row.name}`}
                          >
                            <span>查看容器</span>
                          </button>
                          {lifecycleControls.primaryAction === 'redeploy' ? (
                            <button
                              type="button"
                              className="hg-btn hg-btn-sm"
                              disabled={actionDisabled || !lifecycleControls.canRedeploy}
                              title="当前编排栈已无容器，仅保留配置；点击将复用已保存的 YAML 与 .env 重新部署"
                              onClick={() => void handleRedeployComposeStack(managedStack.name)}
                              data-testid={`docker-compose-redeploy-btn-${row.name}`}
                            >
                              <HyperGlassIcon name="play" size={14} />
                              <span>重新部署</span>
                            </button>
                          ) : (
                            <button
                              type="button"
                              className="hg-btn hg-btn-sm"
                              disabled={actionDisabled || !lifecycleControls.canStart}
                              onClick={() => void handleComposeStackAction(managedStack.name, 'start')}
                              data-testid={`docker-compose-start-btn-${row.name}`}
                            >
                              <HyperGlassIcon name="play" size={14} />
                              <span>启动</span>
                            </button>
                          )}
                          <button
                            type="button"
                            className="hg-btn hg-btn-sm"
                            disabled={actionDisabled || !lifecycleControls.canStop}
                            onClick={() => void handleComposeStackAction(managedStack.name, 'stop')}
                            data-testid={`docker-compose-stop-btn-${row.name}`}
                          >
                            <HyperGlassIcon name="pause" size={14} />
                            <span>停止</span>
                          </button>
                          <button
                            type="button"
                            className="hg-btn hg-btn-sm"
                            disabled={actionDisabled || !lifecycleControls.canRestart}
                            onClick={() => void handleComposeStackAction(managedStack.name, 'restart')}
                            data-testid={`docker-compose-restart-btn-${row.name}`}
                          >
                            <HyperGlassIcon name="refresh" size={14} />
                            <span>重启</span>
                          </button>
                          <button
                            type="button"
                            className="hg-btn hg-btn-sm"
                            disabled={actionDisabled}
                            onClick={() => void handlePullComposeStack(managedStack.name)}
                            data-testid={`docker-compose-pull-btn-${row.name}`}
                          >
                            <HyperGlassIcon name="upgrade-arrow" size={14} />
                            <span>拉取更新</span>
                          </button>
                          <button
                            type="button"
                            className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                            disabled={actionDisabled}
                            onClick={() => {
                              setComposeDownRemoveConfig(false);
                              setComposeDownTarget(managedStack);
                            }}
                            data-testid={`docker-compose-down-btn-${row.name}`}
                          >
                            <HyperGlassIcon name="trash-uninstall" size={14} />
                            <span>清理</span>
                          </button>
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
            <div className="hg-modal-info-box hg-compose-editor-card">
              <div className="hg-wb-toolbar">
                <div className="hg-dm-panel-title-wrap">
                  <h2 className="hg-dm-panel-title">
                    {composeStackName.trim()
                      ? `${composeStackName.trim()} · docker-compose.yml`
                      : 'Compose 编排配置 · docker-compose.yml'}
                  </h2>
                  {composeDraftDirty ? (
                    <span
                      className="hg-dm-status-pill hg-pill-warn"
                      data-testid="docker-compose-draft-dirty-pill"
                    >
                      有未保存修改
                    </span>
                  ) : null}
                </div>
                <div className="hg-wb-actions">
                  <button
                    type="button"
                    className="hg-btn hg-btn-primary"
                    disabled={
                      !composeYaml.trim() ||
                      Boolean(activePullOrComposeOp) ||
                      mutationBusy ||
                      composeStackLoading
                    }
                    onClick={() => void handleDeployCompose()}
                    data-testid="docker-compose-deploy-btn"
                  >
                    <HyperGlassIcon name="check-circle" size={15} />
                    <span>
                      {activePullOrComposeOp?.kind === 'compose_up'
                        ? '正在部署编排…'
                        : activePullOrComposeOp?.kind === 'compose_pull'
                          ? '正在拉取更新…'
                          : activePullOrComposeOp?.kind === 'compose_down'
                            ? '正在清理编排栈…'
                            : '验证并部署 Compose'}
                    </span>
                  </button>
                </div>
              </div>
              {composeStackLoading ? (
                <div className="hg-wb-muted-text" style={{ fontSize: 13 }}>
                  正在加载编排栈配置与环境变量…
                </div>
              ) : null}
              {selectedComposeStack && !composeStackHasSourceYaml ? (
                <div className="hg-modal-info-box" style={{ fontSize: 12.5 }}>
                  该编排栈为旧版本部署，未单独保存原始模板，当前展示的是已审计规范化后的 compose.yaml；重新部署后将自动保留您编写的源模板与变量引用。
                </div>
              ) : null}
              {composeStackPendingCandidate ? (
                <div className="hg-modal-info-box" style={{ fontSize: 12.5 }}>
                  <div className="hg-wb-toolbar">
                    <span>检测到该编排栈存在未确认的候选更新配置。</span>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      onClick={() =>
                        setComposeDraft((prev) =>
                          updateComposeDraftYaml(prev, composeStackPendingCandidate),
                        )
                      }
                      data-testid="docker-compose-load-candidate-btn"
                    >
                      载入候选 YAML
                    </button>
                  </div>
                </div>
              ) : null}
              <div>
                <label className="hg-field-label" htmlFor="docker-compose-stack-name-input">
                  编排栈名称（stackName，留空时将尝试从 YAML 顶层 name 字段提取）
                </label>
                <input
                  id="docker-compose-stack-name-input"
                  type="text"
                  className="hg-input hg-tabular-nums"
                  placeholder="例如 media-stack（仅允许小写字母、数字、连字符和下划线）"
                  value={composeStackName}
                  aria-invalid={composeStackError ? true : undefined}
                  aria-describedby={composeStackError ? 'docker-compose-stack-name-error' : undefined}
                  onChange={(e) => {
                    setComposeDraft((prev) => updateComposeDraftStackName(prev, e.target.value));
                    if (composeStackError) {
                      setComposeStackError(null);
                    }
                  }}
                  data-testid="docker-compose-stack-name-input"
                />
                {composeStackError ? (
                  <div
                    id="docker-compose-stack-name-error"
                    role="alert"
                    className="hg-modal-danger-box"
                    style={{ marginTop: 8 }}
                    data-testid="docker-compose-stack-name-error"
                  >
                    {composeStackError}
                  </div>
                ) : null}
              </div>
              {composeStacks.some((s) => s.pendingUpdate) || unconfirmedComposeDeployments.length > 0 ? (
                <div className="hg-modal-info-box" data-testid="docker-compose-unconfirmed-list">
                  待核对 Compose 候选更新/未提交部署：
                  {unconfirmedComposeDeployments.length > 0
                    ? unconfirmedComposeDeployments
                        .map((u) => `${u.name}（${u.kind === 'update' ? '更新待确认' : '新建待确认'}）`)
                        .join('、')
                    : composeStacks
                        .filter((s) => s.pendingUpdate)
                        .map((s) => `${s.name}（更新待确认）`)
                        .join('、')}
                </div>
              ) : null}
              <HyperGlassTextarea
                variant="code"
                value={composeYaml}
                aria-invalid={composeYamlError ? true : undefined}
                aria-describedby={composeYamlError ? 'docker-compose-yaml-error' : undefined}
                onChange={(e) => {
                  setComposeDraft((prev) => updateComposeDraftYaml(prev, e.target.value));
                  if (composeYamlError) {
                    setComposeYamlError(null);
                  }
                  if (!composeStackName.trim() && composeStackError) {
                    setComposeStackError(null);
                  }
                }}
                placeholder="粘贴或输入 docker-compose.yml 配置内容…"
                aria-label="Docker Compose YAML 编辑器"
                rows={11}
              />
              {composeYamlError ? (
                <div
                  id="docker-compose-yaml-error"
                  role="alert"
                  className="hg-modal-danger-box"
                  data-testid="docker-compose-yaml-error"
                >
                  {composeYamlError}
                </div>
              ) : null}

              <div className="hg-compose-env-panel" data-testid="docker-compose-env-panel">
                <div className="hg-wb-toolbar">
                  <div>
                    <div className="hg-field-label" style={{ marginBottom: 2 }}>
                      栈内环境变量（.env · 仅当前编排栈生效，权限 0600）
                    </div>
                    <div className="hg-wb-muted-text" style={{ fontSize: 12 }}>
                      在 YAML 中通过 {'${VAR}'} 或 {'${VAR:-默认值}'} 引用；部署前按本栈 .env 展开并执行安全审计，绝不读取宿主机环境变量。
                    </div>
                  </div>
                  <div className="hg-wb-actions">
                    {selectedComposeStack && composeEnvRows.some((row) => row.secret) ? (
                      <button
                        type="button"
                        className="hg-btn hg-btn-sm"
                        disabled={composeStackLoading}
                        onClick={() => void handleToggleComposeEnvReveal()}
                        data-testid="docker-compose-env-reveal-btn"
                      >
                        <span>{composeEnvRevealed ? '隐藏密钥' : '显示密钥'}</span>
                      </button>
                    ) : null}
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      disabled={mutationBusy || composeStackLoading}
                      onClick={handleAddComposeEnvRow}
                      data-testid="docker-compose-env-add-btn"
                    >
                      <HyperGlassIcon name="plus" size={14} />
                      <span>添加变量</span>
                    </button>
                  </div>
                </div>
                {composeEnvRows.length === 0 ? (
                  <div className="hg-wb-muted-text" style={{ fontSize: 12.5 }}>
                    暂未配置栈内环境变量。点击「添加变量」可为当前编排栈定义端口、数据路径或密钥。
                  </div>
                ) : (
                  <div className="hg-compose-env-rows">
                    {composeEnvRows.map((row, idx) => (
                      <div
                        key={row.id}
                        className="hg-compose-env-row"
                        data-testid={`docker-compose-env-row-${idx}`}
                      >
                        <input
                          type="text"
                          className="hg-input hg-tabular-nums hg-compose-env-key"
                          placeholder="例如 APP_PORT"
                          value={row.key}
                          aria-label={`环境变量名 ${idx + 1}`}
                          onChange={(e) => handleUpdateComposeEnvRow(row.id, 'key', e.target.value)}
                          data-testid={`docker-compose-env-key-${idx}`}
                        />
                        <input
                          type={row.secret && !composeEnvRevealed && !row.keepExisting ? 'password' : 'text'}
                          className="hg-input hg-tabular-nums hg-compose-env-val"
                          placeholder={
                            row.keepExisting
                              ? '••••••（保留已保存密钥，输入新值可覆盖）'
                              : '变量值'
                          }
                          value={row.value}
                          aria-label={`环境变量值 ${idx + 1}`}
                          onChange={(e) => handleUpdateComposeEnvRow(row.id, 'value', e.target.value)}
                          data-testid={`docker-compose-env-val-${idx}`}
                        />
                        {row.secret ? (
                          <span className="hg-dm-status-pill hg-pill-warn">密钥</span>
                        ) : null}
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                          aria-label={`移除环境变量 ${row.key || idx + 1}`}
                          onClick={() => handleRemoveComposeEnvRow(row.id)}
                          data-testid={`docker-compose-env-remove-${idx}`}
                        >
                          <HyperGlassIcon name="close" size={14} />
                        </button>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </div>
            </>
          ) : null}
        </div>

        {/* Tab 4: Volumes & Networks */}
        <div
          className="hg-wb-grid-2"
          role="tabpanel"
          id={segmentedPanelId('docker-workbench', 'volumes')}
          aria-labelledby={segmentedTabId('docker-workbench', 'volumes')}
          hidden={activeTab !== 'volumes'}
          data-testid={activeTab === 'volumes' ? 'docker-volumes-view' : undefined}
        >
          {activeTab === 'volumes' ? (
            <>
            {/* Persistent Volumes Card */}
            <div className="hg-dm-drive-card hg-docker-topology-card" data-testid="docker-volumes-card">
              <div className="hg-docker-topology-head">
                <div className="hg-dm-panel-title-wrap">
                  <span className="hg-dm-section-icon">
                    <HyperGlassIcon name="volume-disk" size={17} />
                  </span>
                  <span className="hg-dm-drive-model">持久化存储卷</span>
                  <span
                    className="hg-dm-status-pill hg-pill-system hg-tabular-nums"
                    data-testid="docker-volumes-count"
                  >
                    {!liveSnapshotLoaded ? '未获取' : `${volumes.length} 个`}
                  </span>
                </div>
                <button
                  id="docker-open-create-volume-btn"
                  type="button"
                  className="hg-btn hg-btn-sm hg-btn-primary"
                  disabled={mutationBusy || !liveSnapshotLoaded}
                  onClick={handleOpenCreateVolumeModal}
                  data-testid="docker-open-create-volume-btn"
                >
                  <HyperGlassIcon name="plus" size={14} />
                  <span>新建存储卷</span>
                </button>
              </div>

              {volumes.length === 0 ? (
                !liveSnapshotLoaded ? (
                  <div className="hg-modal-info-box" data-testid="docker-volumes-live-empty-state">
                    尚未获取到真实 Docker 存储卷快照（Docker 守护进程不可用或未加载）。
                  </div>
                ) : (
                  <div className="hg-modal-info-box" data-testid="docker-volumes-empty-state">
                    当前暂无持久化存储卷（0 个），可点击右上角「新建存储卷」创建。
                  </div>
                )
              ) : (
                <div className="hg-docker-topology-list" data-testid="docker-volumes-list">
                  {volumes.map((vol) => {
                    const deleteBlocked = vol.protected || vol.inUse;
                    const deleteTitle = vol.protected
                      ? vol.protectedReason || '受保护存储卷禁止删除'
                      : vol.inUse
                        ? `仍有容器挂载此卷（含已停止容器）：${vol.containers.join('、')}`
                        : `删除存储卷 ${vol.name}`;
                    return (
                      <div
                        key={vol.name}
                        className={`hg-docker-topology-item ${vol.protected ? 'is-system' : ''}`}
                        data-testid={`docker-volume-row-${vol.name}`}
                      >
                        <div className="hg-docker-topology-item-head">
                          <div className="hg-docker-topology-title-group">
                            <span className="hg-docker-topology-name" title={vol.name}>
                              {vol.name}
                            </span>
                            <span className="hg-dm-status-pill hg-pill-neutral">{vol.driver}</span>
                            <span
                              className={`hg-dm-status-pill hg-tabular-nums ${
                                vol.inUse ? 'hg-pill-ok' : 'hg-pill-standby'
                              }`}
                            >
                              {vol.inUse ? `使用中 (${vol.containers.length})` : '未占用'}
                            </span>
                            {vol.protected ? (
                              <span
                                className="hg-dm-status-pill hg-pill-system"
                                title={vol.protectedReason || '受保护存储卷'}
                              >
                                受保护
                              </span>
                            ) : null}
                          </div>
                          <button
                            id={`docker-remove-volume-btn-${vol.name}`}
                            type="button"
                            className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                            disabled={mutationBusy || deleteBlocked}
                            title={deleteTitle}
                            onClick={() =>
                              handleOpenRemoveTopologyModal({ kind: 'volume', volume: vol })
                            }
                            data-testid={`docker-volume-remove-${vol.name}`}
                          >
                            删除
                          </button>
                        </div>

                        <div className="hg-docker-topology-meta hg-tabular-nums">
                          <span
                            className="hg-docker-topology-path"
                            title={vol.mountpoint || '未报告挂载点路径'}
                          >
                            挂载点：{vol.mountpoint || '--'}
                          </span>
                          {vol.containers.length > 0 ? (
                            <span
                              className="hg-docker-topology-note"
                              title={vol.containers.join('、')}
                            >
                              关联容器（含已停止）：{vol.containers.join('、')}
                            </span>
                          ) : null}
                          {vol.protected && vol.protectedReason ? (
                            <span className="hg-docker-topology-note is-protected">
                              {vol.protectedReason}
                            </span>
                          ) : null}
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>

            {/* Docker Networks Card */}
            <div className="hg-dm-drive-card hg-docker-topology-card" data-testid="docker-networks-card">
              <div className="hg-docker-topology-head">
                <div className="hg-dm-panel-title-wrap">
                  <span className="hg-dm-section-icon">
                    <HyperGlassIcon name="network-virtual" size={17} />
                  </span>
                  <span className="hg-dm-drive-model">Docker 网络</span>
                  <span
                    className="hg-dm-status-pill hg-pill-system hg-tabular-nums"
                    data-testid="docker-networks-count"
                  >
                    {!liveSnapshotLoaded ? '未获取' : `${networks.length} 个`}
                  </span>
                </div>
                <button
                  id="docker-open-create-network-btn"
                  type="button"
                  className="hg-btn hg-btn-sm hg-btn-primary"
                  disabled={mutationBusy || !liveSnapshotLoaded}
                  onClick={handleOpenCreateNetworkModal}
                  data-testid="docker-open-create-network-btn"
                >
                  <HyperGlassIcon name="plus" size={14} />
                  <span>新建网络</span>
                </button>
              </div>

              {networks.length === 0 ? (
                !liveSnapshotLoaded ? (
                  <div className="hg-modal-info-box" data-testid="docker-networks-live-empty-state">
                    尚未获取到真实 Docker 网络拓扑快照（Docker 守护进程不可用或未加载）。
                  </div>
                ) : (
                  <div className="hg-modal-info-box" data-testid="docker-networks-empty-state">
                    当前暂无 Docker 网络（0 个），可点击右上角「新建网络」创建。
                  </div>
                )
              ) : (
                <div className="hg-docker-topology-list" data-testid="docker-networks-list">
                  {networks.map((net) => {
                    const deleteBlocked = net.protected || net.inUse;
                    const deleteTitle = net.protected
                      ? net.protectedReason || '系统或受保护网络禁止删除'
                      : net.inUse
                        ? `仍有容器连接此网络（含已停止容器）：${net.containers.join('、')}`
                        : `删除网络 ${net.name}`;
                    const shortNetId = net.id ? net.id.slice(0, 12) : '--';
                    return (
                      <div
                        key={net.id || net.name}
                        className={`hg-docker-topology-item ${net.protected ? 'is-system' : ''}`}
                        data-testid={`docker-network-row-${net.name}`}
                      >
                        <div className="hg-docker-topology-item-head">
                          <div className="hg-docker-topology-title-group">
                            <span className="hg-docker-topology-name" title={net.name}>
                              {net.name}
                            </span>
                            <span className="hg-dm-status-pill hg-pill-neutral">{net.driver}</span>
                            {net.internal ? (
                              <span className="hg-dm-status-pill hg-pill-warn">仅内部</span>
                            ) : null}
                            <span
                              className={`hg-dm-status-pill hg-tabular-nums ${
                                net.inUse ? 'hg-pill-ok' : 'hg-pill-standby'
                              }`}
                            >
                              {net.inUse ? `已连接 (${net.containers.length})` : '未占用'}
                            </span>
                            {net.protected ? (
                              <span
                                className="hg-dm-status-pill hg-pill-system"
                                title={net.protectedReason || '系统或受保护网络'}
                              >
                                受保护
                              </span>
                            ) : null}
                          </div>
                          <button
                            id={`docker-remove-network-btn-${net.name}-${shortNetId}`}
                            type="button"
                            className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                            disabled={mutationBusy || deleteBlocked}
                            title={deleteTitle}
                            onClick={() =>
                              handleOpenRemoveTopologyModal({ kind: 'network', network: net })
                            }
                            data-testid={`docker-network-remove-${net.name}`}
                          >
                            删除
                          </button>
                        </div>

                        <div className="hg-docker-topology-meta hg-tabular-nums">
                          <span>
                            子网：{net.subnet || '未报告'}
                            {net.gateway ? ` · 网关：${net.gateway}` : ''}
                          </span>
                          <span className="hg-docker-topology-path" title={net.id || net.name}>
                            网络 ID：{shortNetId}
                          </span>
                          {net.containers.length > 0 ? (
                            <span
                              className="hg-docker-topology-note"
                              title={net.containers.join('、')}
                            >
                              关联容器（含已停止）：{net.containers.join('、')}
                            </span>
                          ) : null}
                          {net.protected && net.protectedReason ? (
                            <span className="hg-docker-topology-note is-protected">
                              {net.protectedReason}
                            </span>
                          ) : null}
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
            </>
          ) : null}
        </div>
      </section>

      {/* 3-Zone Container Logs Modal */}
      <HyperGlassModal
        isOpen={logContainer !== null}
        modalId="docker-logs-modal"
        title={logContainer ? `容器实时日志 · ${logContainer.name}` : '容器实时日志'}
        subtitle={logContainer ? `镜像：${logContainer.image}` : undefined}
        size="wide"
        triggerElementId={logContainer ? `docker-logs-btn-${logContainer.name}` : undefined}
        backdropTestId="docker-logs-modal"
        closeAriaLabel="关闭日志弹窗"
        onClose={handleCloseLogsModal}
        footer={({ onRequestClose }) => (
          <button type="button" className="hg-btn" onClick={onRequestClose}>
            关闭
          </button>
        )}
      >
        {logContainer ? (
          <div className="hg-workbench-stack" style={{ gap: 10 }}>
            <div className="hg-wb-toolbar" data-testid="docker-logs-toolbar">
              <SegmentedControl
                role="radiogroup"
                ariaLabel="容器日志显示行数"
                dataTestId="docker-logs-tail-segmented"
                value={logTail}
                onChange={(nextId) => {
                  if (nextId === '100' || nextId === '200' || nextId === '500') {
                    setLogTail(nextId);
                  }
                }}
                options={DOCKER_LOG_TAIL_OPTIONS}
              />
              <div className="hg-wb-actions">
                <HyperGlassCheckbox
                  id="docker-logs-timestamps-checkbox"
                  checked={logTimestamps}
                  onChange={setLogTimestamps}
                  label="时间戳"
                  testId="docker-logs-timestamps-toggle"
                />
                <button
                  type="button"
                  className={`hg-btn hg-btn-sm ${logFollow ? 'hg-btn-primary' : ''}`.trim()}
                  aria-pressed={logFollow}
                  disabled={
                    liveLogsLoading ||
                    (activeLogContainer !== null &&
                      activeLogContainer.state !== 'running' &&
                      activeLogContainer.state !== 'restarting')
                  }
                  onClick={() => setLogFollow((prev) => !prev)}
                  data-testid="docker-logs-follow-toggle"
                >
                  <HyperGlassIcon name={logFollow ? 'pause' : 'play'} size={14} />
                  <span>{logFollow ? '停止跟随' : '实时跟随'}</span>
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={liveLogsLoading}
                  onClick={() => setLogRefreshNonce((prev) => prev + 1)}
                  data-testid="docker-logs-refresh-btn"
                >
                  <HyperGlassIcon name="refresh" size={14} className={liveLogsLoading ? 'hg-spin' : ''} />
                  <span>{liveLogsLoading ? '读取中…' : '刷新日志'}</span>
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={!canExportLogs}
                  onClick={() => void handleCopyLogs()}
                  data-testid="docker-logs-copy-btn"
                >
                  <HyperGlassIcon name="copy" size={14} />
                  <span>复制</span>
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={!canExportLogs}
                  onClick={handleDownloadLogs}
                  data-testid="docker-logs-download-btn"
                >
                  <HyperGlassIcon name="download-install" size={14} />
                  <span>导出 .log</span>
                </button>
              </div>
            </div>
            <div
              className="hg-wb-toolbar"
              style={{ gap: 10 }}
              data-testid="docker-logs-search-bar"
            >
              <div style={{ flex: '1 1 240px', minWidth: 0 }}>
                <input
                  type="search"
                  className="hg-input"
                  value={logQuery}
                  onChange={(event) => setLogQuery(event.target.value)}
                  placeholder="按关键词筛选日志（不区分大小写）…"
                  aria-label="筛选容器日志关键词"
                  data-testid="docker-logs-search-input"
                />
              </div>
              <span
                className="hg-tabular-nums"
                style={{ fontSize: 12.5, color: 'var(--text-secondary)', whiteSpace: 'nowrap' }}
                data-testid="docker-logs-match-count"
              >
                {filteredLogs.hasQuery
                  ? `匹配 ${filteredLogs.matchCount} / ${filteredLogs.totalCount} 行`
                  : `共 ${filteredLogs.totalCount} 行`}
              </span>
            </div>
            {logTruncated ? (
              <div
                role="status"
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 8,
                  padding: '8px 12px',
                  borderRadius: 10,
                  background: 'var(--status-warn-bg)',
                  border: '1px solid rgba(217, 119, 6, 0.35)',
                  color: 'var(--text-primary)',
                  fontSize: 12.5,
                }}
                data-testid="docker-logs-truncated-banner"
              >
                <HyperGlassIcon name="alert-triangle" size={15} />
                <span>单次日志输出超过 64 KiB，较早内容已被截断，当前仅保留末尾部分。</span>
              </div>
            ) : null}
            {logPossibleGap ? (
              <div
                role="status"
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 8,
                  padding: '8px 12px',
                  borderRadius: 10,
                  background: 'var(--status-warn-bg)',
                  border: '1px solid rgba(217, 119, 6, 0.35)',
                  color: 'var(--text-primary)',
                  fontSize: 12.5,
                }}
                data-testid="docker-logs-gap-banner"
              >
                <HyperGlassIcon name="alert-triangle" size={15} />
                <span>
                  单次跟随轮询已触及当前 {logTail} 行窗口上限，期间可能存在缺失日志；可调大显示行数或点击“刷新日志”重新同步。
                </span>
              </div>
            ) : null}
            <pre
              ref={logOutputRef}
              onScroll={handleLogsScroll}
              className="hg-recessed-code hg-tabular-nums"
              style={{ maxHeight: '55vh', overflowY: 'auto', margin: 0 }}
              data-testid="docker-logs-output"
            >
              {liveLogsLoading
                ? '正在读取容器实时日志…'
                : liveLogsError !== null
                  ? liveLogsError
                  : filteredLogs.totalCount === 0
                    ? '(容器暂无日志输出)'
                    : filteredLogs.hasQuery && filteredLogs.matchCount === 0
                      ? `未找到包含“${logQuery.trim()}”的日志行。`
                      : filteredLogs.lines.join('\n')}
            </pre>
          </div>
        ) : null}
      </HyperGlassModal>

      {/* 3-Zone Out-of-Band Host-Privilege Request Modal (3s countdown + mandatory ack checkbox) */}
      <HyperGlassModal
        isOpen={hostPrivRequestModal.open}
        modalId="docker-host-priv-request-modal"
        title="开启宿主级权限模式"
        subtitle="提交申请后将生成一次性授权码，还需在 NAS 的 root SSH 终端批准后才会生效"
        size="wide"
        triggerElementId="docker-host-privilege-request-btn"
        closeDisabled={hostPrivRequestModal.submitting}
        backdropTestId="docker-host-privilege-request-modal"
        dialogTestId="docker-host-privilege-request-dialog"
        closeAriaLabel="关闭开启宿主级权限弹窗"
        onClose={handleCloseHostPrivRequestModal}
        footer={({ onRequestClose }) => {
          const canSubmit = canSubmitHostPrivilegeRequest({
            hasChallenge: Boolean(hostPrivRequestModal.challenge),
            invalidated: hostPrivRequestModal.invalidated,
            expired: hostPrivRequestModal.expired,
            countdownRemainingSec: hostPrivRequestModal.countdownRemainingSec,
            checkboxChecked: hostPrivRequestModal.checkboxChecked,
            confirmAcked: hostPrivRequestModal.confirmAcked,
            confirmSending: hostPrivRequestModal.confirmSending,
            submitting: hostPrivRequestModal.submitting,
          });
          const submitLabel = hostPrivRequestModal.loading
            ? '正在准备申请…'
            : hostPrivRequestModal.submitting
              ? '正在提交申请…'
              : hostPrivRequestModal.countdownRemainingSec > 0
                ? `确认申请 (${hostPrivRequestModal.countdownRemainingSec}s)`
                : '确认申请';
          return (
            <>
              <button
                type="button"
                className="hg-btn"
                disabled={hostPrivRequestModal.submitting}
                onClick={onRequestClose}
                data-testid="docker-host-privilege-request-cancel-btn"
              >
                取消
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-danger"
                disabled={!canSubmit}
                onClick={() => void handleSubmitHostPrivilegeRequest()}
                data-testid="docker-host-privilege-request-submit-btn"
              >
                {submitLabel}
              </button>
            </>
          );
        }}
      >
        <div className="hg-workbench-stack" style={{ gap: 12 }}>
          <div className="hg-modal-danger-box" role="alert">
            <div style={{ fontWeight: 600, marginBottom: 4 }}>高风险操作提醒</div>
            <div>
              开启宿主级权限模式将放宽常规容器隔离。一旦在后续编排中启用特权模式（privileged）、挂载 Docker Socket 或敏感系统目录，容器内进程将可能获得等同于宿主机 root 的控制能力，
              <strong>甚至能够以 root 身份在 NAS 上执行任意命令</strong>
              ，从而绕过管理界面的安全限制。
            </div>
          </div>

          <div className="hg-modal-info-box" style={{ lineHeight: 1.6 }}>
            <div>
              <strong>开启后会发生什么：</strong>
              <span>
                允许部署包含特权模式（privileged）、宿主机网络与命名空间（host / pid / ipc）、设备节点直通、内核能力（cap_add）以及数据池外目录挂载的 Compose 配置，也允许安装并使用非官方自定义来源的 Compose 引擎。
              </span>
            </div>
            <div style={{ marginTop: 8 }}>
              <strong>仍保留的保护与生效方式：</strong>
              <span>
                每次高权限操作执行前仍会再次弹窗核对；/data/docker、/nas/pool0/*/bak 与系统核心容器 miot_central 始终禁止触碰。本次点击确认后仅进入等待批准状态，还需在 10 分钟内通过 root SSH 执行授权命令才会正式开启。
              </span>
            </div>
          </div>

          <div className="hg-modal-info-box">
            <HyperGlassCheckbox
              id="docker-host-priv-ack-checkbox"
              checked={hostPrivRequestModal.checkboxChecked}
              disabled={
                hostPrivRequestModal.loading ||
                hostPrivRequestModal.invalidated ||
                hostPrivRequestModal.expired ||
                hostPrivRequestModal.confirmSending ||
                hostPrivRequestModal.submitting
              }
              onChange={(checked) => void handleHostPrivRequestCheckboxChange(checked)}
              label="我已理解启用后会产生的权限变化，知晓该操作可能带来的风险，并自愿承担由此可能导致的不利后果"
              testId="docker-host-priv-ack-checkbox"
            />
          </div>

          {hostPrivRequestModal.error || hostPrivRequestModal.invalidated || hostPrivRequestModal.expired ? (
            <div
              className="hg-modal-danger-box"
              role="alert"
              data-testid="docker-host-privilege-request-error"
            >
              {hostPrivRequestModal.error ||
                '本次申请凭证已失效或过期，请关闭弹窗后重新发起申请。'}
            </div>
          ) : null}
        </div>
      </HyperGlassModal>

      {/* 3-Zone Host-Privilege Revoke Confirmation Modal (1s countdown, no checkbox) */}
      <HyperGlassModal
        isOpen={hostPrivRevokeModal.open}
        modalId="docker-host-priv-revoke-modal"
        title="关闭宿主级权限模式"
        subtitle="确认后将立即切回普通编排模式"
        triggerElementId={hostPrivRevokeModal.triggerElementId}
        closeDisabled={hostPrivRevokeModal.submitting}
        backdropTestId="docker-host-privilege-revoke-modal"
        dialogTestId="docker-host-privilege-revoke-dialog"
        closeAriaLabel="关闭退出宿主级权限确认弹窗"
        onClose={handleCloseHostPrivRevokeModal}
        footer={({ onRequestClose }) => {
          const canSubmit = canSubmitHostPrivilegeRevoke({
            hasChallenge: Boolean(hostPrivRevokeModal.challenge),
            invalidated: hostPrivRevokeModal.invalidated,
            expired: hostPrivRevokeModal.expired,
            countdownRemainingSec: hostPrivRevokeModal.countdownRemainingSec,
            submitting: hostPrivRevokeModal.submitting,
          });
          const submitLabel = hostPrivRevokeModal.loading
            ? '正在准备…'
            : hostPrivRevokeModal.submitting
              ? '正在关闭…'
              : hostPrivRevokeModal.countdownRemainingSec > 0
                ? `确认关闭 (${hostPrivRevokeModal.countdownRemainingSec}s)`
                : '确认关闭';
          return (
            <>
              <button
                type="button"
                className="hg-btn"
                disabled={hostPrivRevokeModal.submitting}
                onClick={onRequestClose}
                data-testid="docker-host-privilege-revoke-cancel-btn"
              >
                取消
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-danger"
                disabled={!canSubmit}
                onClick={() => void handleSubmitHostPrivilegeRevoke()}
                data-testid="docker-host-privilege-revoke-submit-btn"
              >
                {submitLabel}
              </button>
            </>
          );
        }}
      >
        <div className="hg-workbench-stack" style={{ gap: 12 }}>
          <div className="hg-modal-info-box" style={{ lineHeight: 1.6 }}>
            <div>
              <strong>关闭宿主级权限模式后：</strong>
            </div>
            <ul style={{ margin: '6px 0 0 18px', padding: 0 }}>
              <li>立即恢复普通编排隔离规则，后续无法再部署包含特权模式、宿主机网络、设备直通、内核能力或数据池外目录挂载的 Compose 配置；</li>
              <li>此前通过自定义来源安装的第三方 Compose 引擎将被立即禁止执行（磁盘文件仍会保留，重新开启后可恢复使用），官方可信引擎不受影响；</li>
              <li>
                <strong>当前正在运行中的容器不会被自动停止或删除</strong>
                ；若后续需要再次开启，需重新提交申请并通过 root SSH 批准。
              </li>
            </ul>
          </div>

          {hostPrivRevokeModal.error || hostPrivRevokeModal.invalidated || hostPrivRevokeModal.expired ? (
            <div
              className="hg-modal-danger-box"
              role="alert"
              data-testid="docker-host-privilege-revoke-error"
            >
              {hostPrivRevokeModal.error ||
                '本次确认凭证已失效或过期，请关闭弹窗后重新打开再试。'}
            </div>
          ) : null}
        </div>
      </HyperGlassModal>

      {/* 3-Zone Host-Privilege Risk Confirmation Modal */}
      <HyperGlassModal
        isOpen={hostPrivConfirm !== null}
        modalId="docker-host-priv-confirm-modal"
        title="确认宿主级高权限操作"
        subtitle={hostPrivConfirm?.payload.message}
        size="wide"
        closeDisabled={mutationBusy}
        backdropTestId="docker-host-privilege-confirm-modal"
        closeAriaLabel="关闭宿主级高风险确认弹窗"
        onClose={handleCloseHostPrivConfirmModal}
        footer={({ onRequestClose }) => (
          <>
            <button
              type="button"
              className="hg-btn"
              disabled={mutationBusy}
              onClick={onRequestClose}
            >
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-danger"
              disabled={mutationBusy}
              onClick={() => void handleConfirmHostPrivilegeSubmit()}
              data-testid="docker-host-privilege-confirm-submit"
            >
              我已了解风险并确认执行
            </button>
          </>
        )}
      >
        {hostPrivConfirm ? (
          <>
            <div className="hg-modal-danger-box" role="alert">
              {hostPrivConfirm.payload.warning}
            </div>

            {hostPrivConfirm.payload.actionKind === 'compose_engine_install' ? (
              <div className="hg-modal-info-box">
                <div>
                  <strong>目标下载地址：</strong>
                  <span className="hg-tabular-nums" style={{ wordBreak: 'break-all' }}>
                    {hostPrivConfirm.payload.url || composeCustomUrl}
                  </span>
                </div>
                {hostPrivConfirm.payload.actualSha256 ? (
                  <div style={{ marginTop: 4 }}>
                    <strong>实测 SHA-256（将记录防篡改）：</strong>
                    <code className="hg-tabular-nums" style={{ wordBreak: 'break-all' }}>
                      {hostPrivConfirm.payload.actualSha256}
                    </code>
                  </div>
                ) : null}
                {hostPrivConfirm.payload.requestedSha256 ? (
                  <div style={{ marginTop: 4 }}>
                    <strong>用户提供 SHA-256：</strong>
                    <code className="hg-tabular-nums" style={{ wordBreak: 'break-all' }}>
                      {hostPrivConfirm.payload.requestedSha256}
                    </code>
                  </div>
                ) : null}
                {hostPrivConfirm.payload.digestTrustSource ? (
                  <div style={{ marginTop: 4 }}>
                    <strong>信任语义标签：</strong>
                    <span>{formatDigestTrustLabel(hostPrivConfirm.payload.digestTrustSource)}</span>
                  </div>
                ) : null}
              </div>
            ) : null}

            <div className="hg-workbench-stack" style={{ marginTop: 12 }}>
              {hostPrivConfirm.payload.findings.map((finding) => (
                <div key={finding.category} className="hg-modal-info-box">
                  <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8 }}>
                    <strong>{finding.title}</strong>
                    <span
                      className={`hg-dm-status-pill ${
                        finding.highRisk ? 'hg-pill-danger' : 'hg-pill-warn'
                      }`}
                    >
                      {finding.highRisk ? '高影响能力' : '扩展能力'}
                    </span>
                  </div>
                  {finding.summary ? (
                    <div style={{ marginTop: 4, fontSize: 12.5 }}>{finding.summary}</div>
                  ) : null}
                  {finding.items.length > 0 ? (
                    <ul style={{ margin: '6px 0 0 18px', padding: 0, fontSize: 12.5 }}>
                      {finding.items.map((item) => (
                        <li key={item} style={{ wordBreak: 'break-all' }}>
                          {item}
                        </li>
                      ))}
                    </ul>
                  ) : null}
                </div>
              ))}
            </div>
          </>
        ) : null}
      </HyperGlassModal>

      {/* 3-Zone Create Docker Volume Modal */}
      <HyperGlassModal
        isOpen={createVolumeModalOpen}
        modalId="docker-create-volume-modal"
        title="新建持久化存储卷"
        subtitle="创建一个新的本地命名 Docker 存储卷，供容器挂载或 Compose 编排复用"
        triggerElementId="docker-open-create-volume-btn"
        closeDisabled={mutationBusy}
        backdropTestId="docker-create-volume-modal"
        dialogTestId="docker-create-volume-dialog"
        closeAriaLabel="关闭新建存储卷弹窗"
        onClose={handleCloseCreateVolumeModal}
        footerError={volumeModalError}
        footerErrorId={volumeErrorId}
        footerErrorTestId="docker-create-volume-error"
        footer={({ onRequestClose }) => (
          <>
            <button
              type="button"
              className="hg-btn"
              disabled={mutationBusy}
              onClick={onRequestClose}
            >
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              disabled={mutationBusy}
              onClick={() => void handleCreateVolume()}
              data-testid="docker-create-volume-submit-btn"
            >
              {mutationBusy ? '正在创建…' : '确认创建'}
            </button>
          </>
        )}
      >
        <div ref={volumeFormRef} className="hg-workbench-stack" style={{ gap: 12 }}>
          <div>
            <label className="hg-field-label" htmlFor="docker-create-volume-name-input">
              存储卷名称
            </label>
            <input
              id="docker-create-volume-name-input"
              type="text"
              className="hg-input hg-tabular-nums"
              placeholder="例如：media_cache_vol"
              value={newVolumeName}
              disabled={mutationBusy}
              {...volumeValidation.getFieldAriaProps('name', {
                errorId: volumeErrorId,
                hintIds: [volumeHintId],
              })}
              onChange={(e) => {
                setNewVolumeName(e.target.value);
                volumeValidation.clearFieldError('name');
                if (volumeModalError) {
                  setVolumeModalError(null);
                }
              }}
              data-testid="docker-create-volume-name-input"
            />
            <div id={volumeHintId} className="hg-field-hint">
              须以字母或数字开头，仅允许字母、数字、下划线（_）、点（.）或短横线（-），最长 128 个字符。
            </div>
          </div>
        </div>
      </HyperGlassModal>

      {/* 3-Zone Create Docker Network Modal */}
      <HyperGlassModal
        isOpen={createNetworkModalOpen}
        modalId="docker-create-network-modal"
        title="新建 Docker 网络"
        subtitle="创建隔离的 bridge 桥接网络，可按需配置自定义 IPv4 CIDR 子网、网关与内部隔离模式"
        triggerElementId="docker-open-create-network-btn"
        closeDisabled={mutationBusy}
        backdropTestId="docker-create-network-modal"
        dialogTestId="docker-create-network-dialog"
        closeAriaLabel="关闭新建网络弹窗"
        onClose={handleCloseCreateNetworkModal}
        footerError={networkValidation.activeError}
        footerErrorId={networkErrorId}
        footerErrorTestId="docker-create-network-error"
        footer={({ onRequestClose }) => (
          <>
            <button
              type="button"
              className="hg-btn"
              disabled={mutationBusy}
              onClick={onRequestClose}
            >
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              disabled={mutationBusy}
              onClick={() => void handleCreateNetwork()}
              data-testid="docker-create-network-submit-btn"
            >
              {mutationBusy ? '正在创建…' : '确认创建'}
            </button>
          </>
        )}
      >
        <div ref={networkFormRef} className="hg-workbench-stack" style={{ gap: 12 }}>
          <div>
            <label className="hg-field-label" htmlFor="docker-create-network-name-input">
              网络名称
            </label>
            <input
              id="docker-create-network-name-input"
              type="text"
              className="hg-input hg-tabular-nums"
              placeholder="例如：media_bridge"
              value={newNetworkName}
              disabled={mutationBusy}
              {...networkValidation.getFieldAriaProps('name', {
                errorId: networkErrorId,
                hintIds: [networkNameHintId],
              })}
              onChange={(e) => {
                setNewNetworkName(e.target.value);
                networkValidation.clearFieldError('name');
              }}
              data-testid="docker-create-network-name-input"
            />
            <div id={networkNameHintId} className="hg-field-hint">
              须以字母或数字开头，仅允许字母、数字、下划线、点或短横线，不可使用系统保留名称（bridge / host / none / docker_gwbridge / miot_internal）。
            </div>
          </div>
          <div>
            <label className="hg-field-label" htmlFor="docker-create-network-driver-input">
              网络驱动（固定 bridge）
            </label>
            <input
              id="docker-create-network-driver-input"
              type="text"
              className="hg-input"
              value="bridge"
              readOnly
              data-testid="docker-create-network-driver-input"
            />
          </div>
          <div>
            <label className="hg-field-label" htmlFor="docker-create-network-subnet-input">
              IPv4 子网 CIDR（可选）
            </label>
            <input
              id="docker-create-network-subnet-input"
              type="text"
              className="hg-input hg-tabular-nums"
              placeholder="留空由 Docker 自动分配（如 172.28.0.0/16）"
              value={newNetworkSubnet}
              disabled={mutationBusy}
              {...networkValidation.getFieldAriaProps('subnet', { errorId: networkErrorId })}
              onChange={(e) => {
                setNewNetworkSubnet(e.target.value);
                networkValidation.clearFieldError('subnet');
              }}
              data-testid="docker-create-network-subnet-input"
            />
          </div>
          <div>
            <label className="hg-field-label" htmlFor="docker-create-network-gateway-input">
              IPv4 网关（可选，须先填写包含它的子网）
            </label>
            <input
              id="docker-create-network-gateway-input"
              type="text"
              className="hg-input hg-tabular-nums"
              placeholder="例如：172.28.0.1"
              value={newNetworkGateway}
              disabled={mutationBusy}
              {...networkValidation.getFieldAriaProps('gateway', {
                errorId: networkErrorId,
                hintIds: [networkGatewayHintId],
              })}
              onChange={(e) => {
                setNewNetworkGateway(e.target.value);
                networkValidation.clearFieldError('gateway');
              }}
              data-testid="docker-create-network-gateway-input"
            />
            <div
              id={networkGatewayHintId}
              className={`hg-field-hint${
                newNetworkGateway.trim() && !newNetworkSubnet.trim() ? ' is-warn' : ''
              }`}
            >
              {newNetworkGateway.trim() && !newNetworkSubnet.trim()
                ? '填写网关时必须同时填写包含它的 IPv4 CIDR 子网。'
                : '仅在已填写子网网段时可指定该网段内的默认网关地址。'}
            </div>
          </div>
          <HyperGlassCheckbox
            id="docker-create-network-internal-checkbox"
            checked={newNetworkInternal}
            disabled={mutationBusy}
            onChange={setNewNetworkInternal}
            label="仅内部网络（不对外路由，对应 Docker internal=true）"
            testId="docker-create-network-internal-checkbox"
          />
        </div>
      </HyperGlassModal>

      {/* 3-Zone Remove Docker Volume / Network Confirmation Modal */}
      <HyperGlassModal
        isOpen={removeTopologyTarget !== null}
        modalId="docker-remove-topology-modal"
        title={removeTopologyTarget?.kind === 'volume' ? '确认删除 Docker 存储卷' : '确认删除 Docker 网络'}
        subtitle="删除操作将从 Docker 守护进程移除对应配置，请先核对目标详情与占用状态"
        closeDisabled={mutationBusy}
        backdropTestId="docker-remove-topology-modal"
        dialogTestId="docker-remove-topology-dialog"
        closeAriaLabel="关闭删除确认弹窗"
        onClose={handleCloseRemoveTopologyModal}
        footer={({ onRequestClose }) => {
          const item = removeTopologyTarget
            ? removeTopologyTarget.kind === 'volume'
              ? removeTopologyTarget.volume
              : removeTopologyTarget.network
            : null;
          const blocked = Boolean(item && (item.protected || item.inUse));
          return (
            <>
              <button
                type="button"
                className="hg-btn"
                disabled={mutationBusy}
                onClick={onRequestClose}
              >
                取消
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-danger"
                disabled={mutationBusy || blocked}
                onClick={() => void handleConfirmRemoveTopology()}
                data-testid="docker-remove-topology-confirm-btn"
              >
                {mutationBusy ? '正在删除…' : '确认删除'}
              </button>
            </>
          );
        }}
      >
        {removeTopologyTarget ? (() => {
          const isVol = removeTopologyTarget.kind === 'volume';
          const item = isVol ? removeTopologyTarget.volume : removeTopologyTarget.network;
          return (
            <div className="hg-workbench-stack" style={{ gap: 12 }}>
              <div className="hg-modal-danger-box" role="alert">
                {isVol
                  ? '删除存储卷后，该命名卷内尚未迁出的文件将随卷一同从 Docker 存储中移除，操作不可撤销。'
                  : '删除 Docker 网络后，依赖此网络名称或自定义子网的编排配置将无法继续使用该网络。'}
              </div>

              <div className="hg-modal-info-box hg-tabular-nums" style={{ overflowWrap: 'anywhere' }}>
                <div>
                  <strong>目标名称：</strong>
                  <span>{item.name}</span>
                </div>
                <div style={{ marginTop: 4 }}>
                  <strong>资源类型：</strong>
                  <span>{isVol ? `持久化存储卷 (${item.driver})` : `Docker 网络 (${item.driver})`}</span>
                </div>
                {isVol ? (
                  <div style={{ marginTop: 4, wordBreak: 'break-all' }}>
                    <strong>挂载路径：</strong>
                    <span>{removeTopologyTarget.volume.mountpoint || '--'}</span>
                  </div>
                ) : (
                  <>
                    <div style={{ marginTop: 4, wordBreak: 'break-all' }}>
                      <strong>网络 ID：</strong>
                      <span>{removeTopologyTarget.network.id || '--'}</span>
                    </div>
                    <div style={{ marginTop: 4 }}>
                      <strong>子网 / 网关：</strong>
                      <span>
                        {removeTopologyTarget.network.subnet || '未报告'}
                        {removeTopologyTarget.network.gateway
                          ? ` · 网关 ${removeTopologyTarget.network.gateway}`
                          : ''}
                        {removeTopologyTarget.network.internal ? ' · 仅内部网络' : ''}
                      </span>
                    </div>
                  </>
                )}
                <div style={{ marginTop: 4 }}>
                  <strong>占用容器（含已停止）：</strong>
                  <span>
                    {item.containers.length > 0 ? item.containers.join('、') : '无关联容器（0 个）'}
                  </span>
                </div>
                {item.protected ? (
                  <div style={{ marginTop: 4 }}>
                    <strong>系统保护原因：</strong>
                    <span>{item.protectedReason || '受保护系统资源，禁止删除'}</span>
                  </div>
                ) : null}
              </div>

              {removeTopologyError ? (
                <div
                  className="hg-modal-danger-box"
                  role="alert"
                  data-testid="docker-remove-topology-error"
                >
                  {removeTopologyError}
                </div>
              ) : null}
            </div>
          );
        })() : null}
      </HyperGlassModal>

      {/* 3-Zone Remove Docker Container Confirmation Modal */}
      <HyperGlassModal
        isOpen={removeContainerTarget !== null}
        modalId="docker-remove-container-modal"
        title={removeContainerTarget ? `确认删除容器 · ${removeContainerTarget.name}` : '确认删除容器'}
        subtitle="删除操作仅移除容器实例本身，挂载目录、命名数据卷与本地镜像均会保留"
        closeDisabled={mutationBusy}
        triggerElementId={
          removeContainerTarget
            ? `docker-remove-container-btn-${removeContainerTarget.name}`
            : undefined
        }
        backdropTestId="docker-remove-container-modal"
        dialogTestId="docker-remove-container-dialog"
        closeAriaLabel="关闭删除容器确认弹窗"
        onClose={handleCloseRemoveContainerModal}
        footer={({ onRequestClose }) => {
          const liveTarget = removeContainerTarget
            ? containers.find((c) => c.id === removeContainerTarget.id) ?? removeContainerTarget
            : null;
          const blocked = !liveTarget || !resolveDockerContainerRemoveEligibility(liveTarget).allowed;
          return (
            <>
              <button
                type="button"
                className="hg-btn"
                disabled={mutationBusy}
                onClick={onRequestClose}
              >
                取消
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-danger"
                disabled={mutationBusy || blocked}
                onClick={() => void handleConfirmRemoveContainer()}
                data-testid="docker-remove-container-confirm-btn"
              >
                {mutationBusy ? '正在删除…' : '确认删除'}
              </button>
            </>
          );
        }}
      >
        {removeContainerTarget ? (() => {
          const liveTarget =
            containers.find((c) => c.id === removeContainerTarget.id) ?? removeContainerTarget;
          const eligibility = resolveDockerContainerRemoveEligibility(liveTarget);
          return (
            <div className="hg-workbench-stack" style={{ gap: 12 }}>
              <div className="hg-modal-danger-box" role="alert">
                删除后将永久移除该容器实例的配置与容器可写层，操作不可撤销；已挂载的宿主机目录、命名 Docker 存储卷及本地镜像均会保留。
              </div>

              <div className="hg-modal-info-box hg-tabular-nums" style={{ overflowWrap: 'anywhere' }}>
                <div>
                  <strong>容器名称：</strong>
                  <span>{liveTarget.name}</span>
                </div>
                <div style={{ marginTop: 4, wordBreak: 'break-all' }}>
                  <strong>容器 ID：</strong>
                  <span>{liveTarget.id}</span>
                </div>
                <div style={{ marginTop: 4, wordBreak: 'break-all' }}>
                  <strong>当前镜像：</strong>
                  <span>{liveTarget.image}</span>
                </div>
                <div style={{ marginTop: 4 }}>
                  <strong>当前状态：</strong>
                  <span>
                    {liveTarget.state === 'running'
                      ? '运行中'
                      : liveTarget.state === 'restarting'
                        ? '重启中'
                        : '已停止'}
                  </span>
                </div>
                {liveTarget.managedByHub ? (
                  <div style={{ marginTop: 6 }}>
                    <strong>托管提示：</strong>
                    <span>该容器由 Plugin Hub 托管，建议优先在对应插件工作台管理或卸载。</span>
                  </div>
                ) : null}
                {liveTarget.composeProject ? (
                  <div style={{ marginTop: 6 }}>
                    <strong>编排提示：</strong>
                    <span>
                      该容器属于 Compose 编排栈「{liveTarget.composeProject}」，本次操作仅删除容器实例，不清理编排文件或卷数据。
                    </span>
                  </div>
                ) : null}
                {!eligibility.allowed ? (
                  <div style={{ marginTop: 6 }}>
                    <strong>当前不可删除：</strong>
                    <span>{eligibility.reason}</span>
                  </div>
                ) : null}
              </div>

              {removeContainerError ? (
                <div
                  className="hg-modal-danger-box"
                  role="alert"
                  data-testid="docker-remove-container-error"
                >
                  {removeContainerError}
                </div>
              ) : null}
            </div>
          );
        })() : null}
      </HyperGlassModal>

      {/* 3-Zone Protected Container Restart Confirmation Modal */}
      <HyperGlassModal
        isOpen={protectedRestartTarget !== null}
        modalId="docker-protected-restart-modal"
        title={protectedRestartTarget ? `高影响操作确认 · 重启 ${protectedRestartTarget.name}` : '高影响操作确认'}
        subtitle="该容器为小米 NAS 原厂核心守护容器，重启期间原厂服务将短暂中断"
        closeDisabled={mutationBusy}
        triggerElementId={
          protectedRestartTarget
            ? `docker-protected-restart-btn-${protectedRestartTarget.name}`
            : undefined
        }
        backdropTestId="docker-protected-restart-modal"
        dialogTestId="docker-protected-restart-dialog"
        closeAriaLabel="关闭核心容器重启确认弹窗"
        onClose={handleCloseProtectedRestartModal}
        footer={({ onRequestClose }) => (
          <>
            <button
              type="button"
              className="hg-btn"
              disabled={mutationBusy}
              onClick={onRequestClose}
            >
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-danger"
              disabled={mutationBusy || !protectedRestartChecked}
              onClick={() => void handleConfirmProtectedRestart()}
              data-testid="docker-protected-restart-confirm-btn"
            >
              {mutationBusy ? '正在重启…' : '确认重启'}
            </button>
          </>
        )}
      >
        {protectedRestartTarget ? (
          <div className="hg-workbench-stack" style={{ gap: 12 }}>
            <div className="hg-modal-danger-box" role="alert">
              重启 miot_central 属于高影响操作，可能导致小米 NAS 原厂应用与 MiOT 守护服务短暂中断，已连接的客户端可能短暂重连。该容器仍受保护，禁止停止或删除。
            </div>

            <div className="hg-modal-info-box hg-tabular-nums" style={{ overflowWrap: 'anywhere' }}>
              <div>
                <strong>目标容器：</strong>
                <span>{protectedRestartTarget.name}</span>
              </div>
              <div style={{ marginTop: 4, wordBreak: 'break-all' }}>
                <strong>容器 ID：</strong>
                <span>{protectedRestartTarget.id}</span>
              </div>
              <div style={{ marginTop: 4, wordBreak: 'break-all' }}>
                <strong>当前镜像：</strong>
                <span>{protectedRestartTarget.image}</span>
              </div>
              <div style={{ marginTop: 4 }}>
                <strong>当前状态：</strong>
                <span>{protectedRestartTarget.statusText}</span>
              </div>
            </div>

            <HyperGlassCheckbox
              id="docker-protected-restart-confirm-checkbox"
              checked={protectedRestartChecked}
              disabled={mutationBusy}
              onChange={(checked) => {
                setProtectedRestartChecked(checked);
                if (checked) {
                  setProtectedRestartError(null);
                }
              }}
              label="我已了解重启 miot_central 将导致小米 NAS 原厂服务短暂中断，确认继续重启"
              testId="docker-protected-restart-confirm-checkbox"
            />

            {protectedRestartError ? (
              <div
                className="hg-modal-danger-box"
                role="alert"
                data-testid="docker-protected-restart-error"
              >
                {protectedRestartError}
              </div>
            ) : null}
          </div>
        ) : null}
      </HyperGlassModal>

      {/* 3-Zone Standalone Container Safe Upgrade Modal */}
      <HyperGlassModal
        isOpen={upgradeTarget !== null}
        modalId="docker-container-upgrade-modal"
        title={upgradeTarget ? `安全升级容器 · ${upgradeTarget.name}` : '安全升级容器'}
        subtitle="拉取目标镜像并沿用现有容器配置原地重建；启动失败时自动回滚至原备份容器，并保留旧镜像"
        triggerElementId={upgradeTarget ? `docker-upgrade-btn-${upgradeTarget.name}` : undefined}
        closeDisabled={mutationBusy}
        backdropTestId="docker-container-upgrade-modal"
        dialogTestId="docker-container-upgrade-dialog"
        closeAriaLabel="关闭容器升级弹窗"
        onClose={handleCloseUpgradeModal}
        footer={({ onRequestClose }) => (
          <>
            <button
              type="button"
              className="hg-btn"
              disabled={mutationBusy}
              onClick={onRequestClose}
            >
              取消
            </button>
            <button
              type="button"
              className={`hg-btn ${upgradeHighRiskConfirm ? 'hg-btn-danger' : 'hg-btn-primary'}`}
              disabled={
                mutationBusy ||
                !upgradeImageInput.trim() ||
                Boolean(upgradeHighRiskConfirm && !upgradeHighRiskChecked)
              }
              onClick={() => void handleSubmitContainerUpgrade()}
              data-testid="docker-upgrade-submit-btn"
            >
              {mutationBusy
                ? '正在提交升级…'
                : upgradeHighRiskConfirm
                  ? '已知悉风险，立即升级'
                  : '开始安全升级'}
            </button>
          </>
        )}
      >
        {upgradeTarget ? (
          <div className="hg-workbench-stack" style={{ gap: 12 }}>
            <div className="hg-modal-info-box hg-tabular-nums" style={{ lineHeight: 1.6 }}>
              <div>
                <strong>目标容器：</strong>
                <span>{upgradeTarget.name}</span>
              </div>
              <div>
                <strong>当前镜像：</strong>
                <span>{upgradeTarget.image}</span>
              </div>
              <div style={{ marginTop: 6 }}>
                <strong>回滚与数据边界提示：</strong>
                <span>
                  {upgradeHighRiskConfirm?.volumeWarning ||
                    '升级失败自动回滚仅恢复原容器与旧镜像（旧镜像默认保留在本地），不会撤销新容器运行期间对挂载卷（Volume / Bind Mount）或数据库写入的数据变更。'}
                </span>
              </div>
            </div>

            <div>
              <label className="hg-field-label" htmlFor="docker-upgrade-target-image-input">
                目标镜像与标签
              </label>
              <input
                id="docker-upgrade-target-image-input"
                type="text"
                className="hg-input hg-tabular-nums"
                placeholder="输入镜像名称与标签（默认沿用当前标签检查最新摘要）"
                value={upgradeImageInput}
                disabled={mutationBusy}
                onChange={(e) => {
                  setUpgradeImageInput(e.target.value);
                  if (upgradeModalError) {
                    setUpgradeModalError(null);
                  }
                }}
                data-testid="docker-upgrade-target-image-input"
              />
              <div className="hg-field-hint">
                可保留原标签以拉取同名最新构建，或手动修改为指定新版本标签。若摘要未变化且未勾选强制重建，将跳过停机重建。
              </div>
            </div>

            <HyperGlassCheckbox
              id="docker-upgrade-force-recreate-checkbox"
              checked={upgradeForceRecreate}
              disabled={mutationBusy}
              onChange={setUpgradeForceRecreate}
              label="即使镜像摘要未变化也强制按原配置重建容器"
              testId="docker-upgrade-force-recreate-checkbox"
            />

            {upgradeHighRiskConfirm ? (
              <div className="hg-workbench-stack" style={{ gap: 10 }}>
                <div
                  className="hg-modal-danger-box"
                  role="alert"
                  data-testid="docker-upgrade-high-risk-warning"
                >
                  <div>
                    <strong>检测到已有高权限容器配置：</strong>
                    {upgradeHighRiskConfirm.message}
                  </div>
                  <div style={{ marginTop: 4 }}>{upgradeHighRiskConfirm.warning}</div>
                </div>
                {upgradeHighRiskConfirm.findings.map((finding) => (
                  <div key={finding.category} className="hg-modal-info-box">
                    <strong>{finding.title}</strong>
                    {finding.summary ? (
                      <div style={{ marginTop: 4, fontSize: 12.5 }}>{finding.summary}</div>
                    ) : null}
                    {finding.items.length > 0 ? (
                      <ul style={{ margin: '6px 0 0 18px', padding: 0, fontSize: 12.5 }}>
                        {finding.items.map((item) => (
                          <li key={item} style={{ wordBreak: 'break-all' }}>
                            {item}
                          </li>
                        ))}
                      </ul>
                    ) : null}
                  </div>
                ))}
                <HyperGlassCheckbox
                  id="docker-upgrade-high-risk-checkbox"
                  checked={upgradeHighRiskChecked}
                  disabled={mutationBusy}
                  onChange={setUpgradeHighRiskChecked}
                  label="我已核对以上高权限能力与挂载卷非回滚说明，确认沿用原配置执行容器升级"
                  testId="docker-upgrade-high-risk-checkbox"
                />
              </div>
            ) : null}

            {upgradeModalError ? (
              <div
                className="hg-modal-danger-box"
                role="alert"
                data-testid="docker-upgrade-modal-error"
              >
                {upgradeModalError}
              </div>
            ) : null}
          </div>
        ) : null}
      </HyperGlassModal>

      <ConfirmActionModal {...confirmAction.modalProps} />

      {/* Single-Container Create / Duplicate / Edit Wizard Modal */}
      <HyperGlassModal
        isOpen={wizardOpen}
        modalId="docker-container-wizard-modal"
        title={
          wizardMode === 'edit'
            ? `编辑独立容器 · ${wizardName || wizardTargetId}`
            : wizardMode === 'duplicate'
              ? '复制容器配置并创建新实例'
              : '新建单容器向导'
        }
        subtitle={
          wizardMode === 'edit'
            ? '提交后将按新配置安全重建容器；若启动或健康核验失败，自动使用 v=0 清理失败实例并回滚至原容器'
            : '无需编写 Compose YAML，按步骤配置镜像、资源限制、端口、挂载与环境变量'
        }
        backdropTestId="docker-container-wizard-modal"
        dialogTestId="docker-container-wizard-dialog"
        closeDisabled={wizardBusy}
        closeAriaLabel="关闭单容器配置向导"
        onClose={handleCloseWizard}
        footer={({ onRequestClose }) => (
          <>
            <button
              type="button"
              className="hg-btn"
              disabled={wizardBusy}
              onClick={onRequestClose}
            >
              取消
            </button>
            {wizardStep !== 'basic' ? (
              <button
                type="button"
                className="hg-btn"
                disabled={wizardBusy}
                onClick={() =>
                  setWizardStep((prev) => (prev === 'storage' ? 'network' : 'basic'))
                }
                data-testid="docker-wizard-prev-btn"
              >
                上一步
              </button>
            ) : null}
            {wizardStep !== 'storage' ? (
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                disabled={wizardBusy}
                onClick={handleWizardNextStep}
                data-testid="docker-wizard-next-btn"
              >
                下一步
              </button>
            ) : (
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                disabled={wizardBusy || !wizardName.trim() || !wizardImage.trim()}
                onClick={() => void handleSubmitContainerWizard(false)}
                data-testid="docker-wizard-submit-btn"
              >
                <span>
                  {wizardBusy
                    ? wizardMode === 'edit'
                      ? '正在安全重建…'
                      : '正在创建容器…'
                    : wizardMode === 'edit'
                      ? '确认编辑并重建'
                      : wizardStartImmediately
                        ? '创建并启动容器'
                        : '仅创建容器'}
                </span>
              </button>
            )}
          </>
        )}
      >
        <div className="hg-workbench-stack" style={{ gap: 14 }}>
          <div className="hg-wb-toolbar" style={{ flexWrap: 'wrap', gap: 10 }}>
            <SegmentedControl
              idPrefix="docker-wizard-steps"
              ariaLabel="容器向导步骤"
              value={wizardStep}
              onChange={(next) =>
                handleSelectWizardStep(next as 'basic' | 'network' | 'storage')
              }
              options={[
                { id: 'basic', label: '1. 基本与限制', testId: 'docker-wizard-step-basic' },
                { id: 'network', label: '2. 端口与网络', testId: 'docker-wizard-step-network' },
                { id: 'storage', label: '3. 挂载与环境', testId: 'docker-wizard-step-storage' },
              ]}
            />
            {wizardMode !== 'edit' ? (
              <div className="hg-wb-actions">
                <input
                  ref={wizardFileInputRef}
                  type="file"
                  accept=".json,application/json"
                  style={{ display: 'none' }}
                  disabled={wizardBusy}
                  onChange={handleImportWizardJsonFile}
                  data-testid="docker-wizard-import-file-input"
                />
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={wizardBusy}
                  onClick={() => wizardFileInputRef.current?.click()}
                  data-testid="docker-wizard-import-file-btn"
                >
                  导入 JSON 文件
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={wizardBusy}
                  onClick={() => setWizardImportOpen((prev) => !prev)}
                  data-testid="docker-wizard-import-paste-toggle"
                >
                  {wizardImportOpen ? '收起粘贴区' : '粘贴 JSON'}
                </button>
              </div>
            ) : null}
          </div>

          {wizardImportOpen ? (
            <div className="hg-modal-info-box hg-workbench-stack" style={{ gap: 8 }}>
              <label className="hg-field-label" htmlFor="docker-wizard-import-textarea">
                粘贴导出的 dockerctl 容器配置 JSON
              </label>
              <HyperGlassTextarea
                id="docker-wizard-import-textarea"
                rows={5}
                disabled={wizardBusy}
                placeholder='{"schemaVersion": 1, "kind": "dockerctl.container-config", "name": "my-app", "image": "nginx:alpine", ...}'
                value={wizardImportJsonText}
                onChange={(e) => {
                  if (wizardBusy || wizardImportControllerRef.current.isBusy()) return;
                  setWizardImportJsonText(e.target.value);
                }}
                data-testid="docker-wizard-import-textarea"
              />
              <div className="hg-wb-actions" style={{ justifyContent: 'flex-end' }}>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm hg-btn-primary"
                  disabled={wizardBusy}
                  onClick={() => handleImportWizardJsonText(wizardImportJsonText)}
                  data-testid="docker-wizard-import-apply-btn"
                >
                  解析并填充向导
                </button>
              </div>
            </div>
          ) : null}

          {wizardStep === 'basic' ? (
            <div className="hg-workbench-stack" style={{ gap: 12 }} data-testid="docker-wizard-panel-basic">
              <div className="hg-docker-wizard-grid-2">
                <div>
                  <label className="hg-field-label" htmlFor="docker-wizard-name-input">
                    容器名称
                  </label>
                  <input
                    id="docker-wizard-name-input"
                    type="text"
                    className="hg-input hg-tabular-nums"
                    placeholder="例如 nginx-home（禁止使用 miot_central）"
                    value={wizardName}
                    disabled={wizardBusy}
                    onChange={(e) => setWizardName(e.target.value)}
                    data-testid="docker-wizard-name-input"
                  />
                </div>
                <div>
                  <label className="hg-field-label" htmlFor="docker-wizard-image-input">
                    镜像名称与标签
                  </label>
                  <input
                    id="docker-wizard-image-input"
                    type="text"
                    className="hg-input hg-tabular-nums"
                    placeholder="例如 nginx:alpine"
                    value={wizardImage}
                    disabled={wizardBusy}
                    onChange={(e) => setWizardImage(e.target.value)}
                    data-testid="docker-wizard-image-input"
                  />
                </div>
              </div>

              <div className="hg-docker-wizard-grid-2">
                <div>
                  <label className="hg-field-label" htmlFor="docker-wizard-cpu-input">
                    CPU 上限（核数，留空或 0 表示不限制）
                  </label>
                  <HyperGlassNumberInput
                    id="docker-wizard-cpu-input"
                    min={0}
                    max={128}
                    step={0.25}
                    stepperLabel="CPU 上限"
                    inputClassName="hg-tabular-nums"
                    placeholder="例如 1.5"
                    value={wizardCpuInput}
                    disabled={wizardBusy}
                    onChange={setWizardCpuInput}
                    data-testid="docker-wizard-cpu-input"
                  />
                </div>
                <div>
                  <label className="hg-field-label" htmlFor="docker-wizard-mem-input">
                    内存上限（MiB，16–{DOCKER_MAX_MEMORY_LIMIT_MIB}，留空或 0 表示不限制）
                  </label>
                  <HyperGlassNumberInput
                    id="docker-wizard-mem-input"
                    min={0}
                    max={DOCKER_MAX_MEMORY_LIMIT_MIB}
                    step={64}
                    stepperLabel="内存上限"
                    inputClassName="hg-tabular-nums"
                    placeholder="例如 512（保护 RP05 内存）"
                    value={wizardMemMibInput}
                    disabled={wizardBusy}
                    onChange={setWizardMemMibInput}
                    data-testid="docker-wizard-mem-input"
                  />
                </div>
              </div>

              <AdaptivePicker
                label="重启策略"
                sheetTitle="选择容器重启策略"
                variant="dual-line"
                options={DOCKER_RESTART_POLICY_OPTIONS}
                value={wizardRestartPolicy}
                disabled={wizardBusy}
                onChange={setWizardRestartPolicy}
                testId="docker-wizard-restart-picker"
              />

              {wizardMode !== 'edit' ? (
                <HyperGlassCheckbox
                  id="docker-wizard-start-checkbox"
                  checked={wizardStartImmediately}
                  disabled={wizardBusy}
                  onChange={setWizardStartImmediately}
                  label="创建完成后立即启动容器"
                  testId="docker-wizard-start-checkbox"
                />
              ) : (
                <div className="hg-modal-info-box">
                  编辑重建会保留未修改的底层镜像入口参数；若新容器启动失败或健康核验超时，服务端自动使用{' '}
                  <code>v=0</code> 删除失败容器并恢复原容器，挂载卷数据不受删除影响。
                </div>
              )}
            </div>
          ) : null}

          {wizardStep === 'network' ? (
            <div className="hg-workbench-stack" style={{ gap: 12 }} data-testid="docker-wizard-panel-network">
              <div>
                <label className="hg-field-label" htmlFor="docker-wizard-network-input">
                  网络模式 / 自定义网络名称
                </label>
                <input
                  id="docker-wizard-network-input"
                  type="text"
                  className="hg-input hg-tabular-nums"
                  placeholder="默认 bridge（使用 host 需先在 root SSH 批准宿主级权限模式）"
                  value={wizardNetwork}
                  disabled={wizardBusy}
                  onChange={(e) => setWizardNetwork(e.target.value)}
                  list="docker-wizard-network-datalist"
                  data-testid="docker-wizard-network-input"
                />
                <datalist id="docker-wizard-network-datalist">
                  <option value="bridge" />
                  <option value="none" />
                  {hostPrivilege?.state === 'ENABLED' ? <option value="host" /> : null}
                  {networks
                    .filter((n) => !['bridge', 'none', 'host', 'miot_internal'].includes(n.name))
                    .map((n) => (
                      <option key={n.id} value={n.name} />
                    ))}
                </datalist>
              </div>

              <div className="hg-workbench-stack" style={{ gap: 8 }}>
                <div className="hg-wb-toolbar">
                  <span className="hg-field-label" style={{ margin: 0 }}>
                    端口映射（宿主机端口 -&gt; 容器端口）
                  </span>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    disabled={wizardBusy}
                    onClick={() =>
                      setWizardPorts((prev) => [
                        ...prev,
                        {
                          id: nextWizardRowId('port'),
                          hostIp: '',
                          hostPort: '',
                          containerPort: '',
                          protocol: 'tcp',
                        },
                      ])
                    }
                    data-testid="docker-wizard-add-port-btn"
                  >
                    <HyperGlassIcon name="plus" size={13} />
                    <span>添加端口</span>
                  </button>
                </div>
                {wizardPorts.length === 0 ? (
                  <p className="hg-field-hint" style={{ margin: 0 }}>
                    未配置端口映射，点击「添加端口」映射服务端口。
                  </p>
                ) : (
                  wizardPorts.map((row, idx) => (
                    <div key={row.id} className="hg-docker-wizard-kv-row">
                      <HyperGlassNumberInput
                        min={1}
                        max={65535}
                        stepper={false}
                        inputClassName="hg-tabular-nums"
                        placeholder="宿主机端口（如 8080）"
                        aria-label={`第 ${idx + 1} 项宿主机端口`}
                        value={row.hostPort}
                        disabled={wizardBusy}
                        onChange={(value) =>
                          setWizardPorts((prev) =>
                            prev.map((item) =>
                              item.id === row.id ? { ...item, hostPort: value } : item,
                            ),
                          )
                        }
                        data-testid={`docker-wizard-port-host-${idx}`}
                      />
                      <HyperGlassNumberInput
                        min={1}
                        max={65535}
                        stepper={false}
                        inputClassName="hg-tabular-nums"
                        placeholder="容器端口（如 80）"
                        aria-label={`第 ${idx + 1} 项容器端口`}
                        value={row.containerPort}
                        disabled={wizardBusy}
                        onChange={(value) =>
                          setWizardPorts((prev) =>
                            prev.map((item) =>
                              item.id === row.id ? { ...item, containerPort: value } : item,
                            ),
                          )
                        }
                        data-testid={`docker-wizard-port-container-${idx}`}
                      />
                      <button
                        type="button"
                        className="hg-btn hg-btn-sm"
                        disabled={wizardBusy}
                        onClick={() =>
                          setWizardPorts((prev) =>
                            prev.map((item) =>
                              item.id === row.id
                                ? { ...item, protocol: item.protocol === 'tcp' ? 'udp' : 'tcp' }
                                : item,
                            ),
                          )
                        }
                      >
                        {row.protocol.toUpperCase()}
                      </button>
                      <button
                        type="button"
                        className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                        disabled={wizardBusy}
                        aria-label="删除该端口映射"
                        onClick={() =>
                          setWizardPorts((prev) => prev.filter((item) => item.id !== row.id))
                        }
                      >
                        移除
                      </button>
                    </div>
                  ))
                )}
              </div>
            </div>
          ) : null}

          {wizardStep === 'storage' ? (
            <div className="hg-workbench-stack" style={{ gap: 14 }} data-testid="docker-wizard-panel-storage">
              <div className="hg-workbench-stack" style={{ gap: 8 }}>
                <div className="hg-wb-toolbar">
                  <span className="hg-field-label" style={{ margin: 0 }}>
                    存储挂载（数据池绑定目录或命名卷）
                  </span>
                  <div className="hg-wb-actions">
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      disabled={wizardBusy}
                      onClick={() =>
                        setWizardMounts((prev) => [
                          ...prev,
                          {
                            id: nextWizardRowId('mnt'),
                            type: 'bind',
                            source: '/nas/pool0/u10001/data/',
                            target: '',
                            readOnly: false,
                          },
                        ])
                      }
                      data-testid="docker-wizard-add-bind-btn"
                    >
                      <HyperGlassIcon name="plus" size={13} />
                      <span>添加目录挂载</span>
                    </button>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      disabled={wizardBusy}
                      onClick={() =>
                        setWizardMounts((prev) => [
                          ...prev,
                          {
                            id: nextWizardRowId('mnt'),
                            type: 'volume',
                            source: volumes.find((v) => !v.protected)?.name ?? '',
                            target: '',
                            readOnly: false,
                          },
                        ])
                      }
                      data-testid="docker-wizard-add-vol-btn"
                    >
                      <HyperGlassIcon name="volume-disk" size={13} />
                      <span>添加命名卷</span>
                    </button>
                  </div>
                </div>
                <p className="hg-field-hint" style={{ margin: 0 }}>
                  普通模式仅允许绑定 <code>/nas/pool0/&lt;owner&gt;/data</code> 内目录与命名卷；
                  <code>/data/docker</code> 与 <code>/nas/pool0/*/bak</code> 在任何模式下均禁止挂载。
                </p>
                {wizardMounts.map((row, idx) => (
                  <div key={row.id} className="hg-docker-wizard-kv-row">
                    <span className="hg-dm-status-pill hg-pill-neutral">
                      {row.type === 'volume' ? '命名卷' : '目录'}
                    </span>
                    <input
                      type="text"
                      className="hg-input hg-tabular-nums"
                      placeholder={
                        row.type === 'volume' ? '命名卷名称' : '/nas/pool0/u10001/data/app'
                      }
                      aria-label={`第 ${idx + 1} 项挂载源`}
                      value={row.source}
                      disabled={wizardBusy}
                      onChange={(e) =>
                        setWizardMounts((prev) =>
                          prev.map((item) =>
                            item.id === row.id ? { ...item, source: e.target.value } : item,
                          ),
                        )
                      }
                      data-testid={`docker-wizard-mount-source-${idx}`}
                    />
                    <input
                      type="text"
                      className="hg-input hg-tabular-nums"
                      placeholder="容器路径（如 /config）"
                      aria-label={`第 ${idx + 1} 项容器路径`}
                      value={row.target}
                      disabled={wizardBusy}
                      onChange={(e) =>
                        setWizardMounts((prev) =>
                          prev.map((item) =>
                            item.id === row.id ? { ...item, target: e.target.value } : item,
                          ),
                        )
                      }
                      data-testid={`docker-wizard-mount-target-${idx}`}
                    />
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      disabled={wizardBusy}
                      onClick={() =>
                        setWizardMounts((prev) =>
                          prev.map((item) =>
                            item.id === row.id ? { ...item, readOnly: !item.readOnly } : item,
                          ),
                        )
                      }
                    >
                      {row.readOnly ? '只读 ro' : '读写 rw'}
                    </button>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                      disabled={wizardBusy}
                      onClick={() =>
                        setWizardMounts((prev) => prev.filter((item) => item.id !== row.id))
                      }
                    >
                      移除
                    </button>
                  </div>
                ))}
              </div>

              <div className="hg-workbench-stack" style={{ gap: 8 }}>
                <div className="hg-wb-toolbar">
                  <span className="hg-field-label" style={{ margin: 0 }}>
                    环境变量（KEY = VALUE）
                  </span>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    disabled={wizardBusy}
                    onClick={() =>
                      setWizardEnv((prev) => [
                        ...prev,
                        { id: nextWizardRowId('env'), key: '', value: '' },
                      ])
                    }
                    data-testid="docker-wizard-add-env-btn"
                  >
                    <HyperGlassIcon name="plus" size={13} />
                    <span>添加变量</span>
                  </button>
                </div>
                {wizardEnv.map((row, idx) => (
                  <div key={row.id} className="hg-docker-wizard-kv-row">
                    <input
                      type="text"
                      className="hg-input hg-tabular-nums"
                      placeholder="变量名（如 TZ）"
                      aria-label={`第 ${idx + 1} 项环境变量名`}
                      value={row.key}
                      disabled={wizardBusy}
                      onChange={(e) =>
                        setWizardEnv((prev) =>
                          prev.map((item) =>
                            item.id === row.id ? { ...item, key: e.target.value } : item,
                          ),
                        )
                      }
                      data-testid={`docker-wizard-env-key-${idx}`}
                    />
                    <input
                      type="text"
                      className="hg-input hg-tabular-nums"
                      placeholder="变量值（如 Asia/Shanghai）"
                      aria-label={`第 ${idx + 1} 项环境变量值`}
                      value={row.value}
                      disabled={wizardBusy}
                      onChange={(e) =>
                        setWizardEnv((prev) =>
                          prev.map((item) =>
                            item.id === row.id ? { ...item, value: e.target.value } : item,
                          ),
                        )
                      }
                      data-testid={`docker-wizard-env-val-${idx}`}
                    />
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                      disabled={wizardBusy}
                      onClick={() =>
                        setWizardEnv((prev) => prev.filter((item) => item.id !== row.id))
                      }
                    >
                      移除
                    </button>
                  </div>
                ))}
              </div>
            </div>
          ) : null}

          {wizardError ? (
            <div className="hg-modal-danger-box" role="alert" data-testid="docker-wizard-error">
              {wizardError}
            </div>
          ) : null}
        </div>
      </HyperGlassModal>

      {/* 3-Zone Compose Stack Clean (down) Confirmation Modal */}
      <HyperGlassModal
        isOpen={composeDownTarget !== null}
        modalId="docker-compose-down-modal"
        title={composeDownTarget ? `清理 Compose 编排栈 · ${composeDownTarget.name}` : '清理 Compose 编排栈'}
        subtitle="将停止并移除该编排栈创建的容器与专属网络，默认保留所有命名数据卷与 NAS 目录数据"
        size="default"
        triggerElementId={
          composeDownTarget ? `docker-compose-down-btn-${composeDownTarget.name}` : undefined
        }
        closeDisabled={mutationBusy}
        backdropTestId="docker-compose-down-modal"
        closeAriaLabel="关闭清理编排栈弹窗"
        onClose={() => {
          if (!mutationBusy) {
            setComposeDownTarget(null);
            setComposeDownRemoveConfig(false);
          }
        }}
        footer={({ onRequestClose }) => (
          <>
            <button type="button" className="hg-btn" disabled={mutationBusy} onClick={onRequestClose}>
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-danger"
              disabled={mutationBusy || Boolean(activePullOrComposeOp)}
              onClick={() => void handleConfirmComposeDown()}
              data-testid="docker-compose-down-confirm-btn"
            >
              <span>{mutationBusy ? '正在提交清理…' : '确认清理编排栈'}</span>
            </button>
          </>
        )}
      >
        {composeDownTarget ? (
          <div className="hg-workbench-stack" style={{ gap: 12 }}>
            <div className="hg-modal-info-box">
              <div>
                <strong>数据安全保护：</strong>
                执行 <code>docker compose down --remove-orphans</code> 仅移除该编排栈的容器与网络，绝不传递{' '}
                <code>--volumes</code>，也不会删除 <code>/nas/pool0</code> 下的用户持久化数据。
              </div>
              <div style={{ marginTop: 6 }}>
                当前状态：服务 {composeDownTarget.serviceCount ?? 0} 个 · 运行中容器{' '}
                {composeDownTarget.runningCount ?? 0}/{composeDownTarget.totalCount ?? 0} 个
              </div>
            </div>
            <HyperGlassCheckbox
              id="docker-compose-down-remove-config-checkbox"
              checked={composeDownRemoveConfig}
              disabled={mutationBusy}
              onChange={setComposeDownRemoveConfig}
              label="清理完成后同时删除已保存的 Compose 配置文件与栈内 .env 文件（仅清理配置文件，不影响 NAS 数据卷）"
              testId="docker-compose-down-remove-config-checkbox"
            />
          </div>
        ) : null}
      </HyperGlassModal>

      {/* Unsaved Compose Draft Switch Confirmation Modal */}
      <HyperGlassModal
        isOpen={pendingComposeSwitch !== null}
        modalId="docker-compose-switch-confirm-modal"
        title="放弃未保存的 Compose 草稿？"
        subtitle="当前编排栈存在尚未部署的 YAML 或环境变量修改，切换目标后将被清空"
        size="default"
        closeDisabled={composeStackLoading}
        backdropTestId="docker-compose-switch-confirm-modal"
        closeAriaLabel="关闭切换编排栈确认弹窗"
        onClose={() => setPendingComposeSwitch(null)}
        footer={({ onRequestClose }) => (
          <>
            <button
              type="button"
              className="hg-btn"
              onClick={onRequestClose}
              data-testid="docker-compose-switch-cancel-btn"
            >
              保留当前草稿
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-danger"
              onClick={handleConfirmPendingComposeSwitch}
              data-testid="docker-compose-switch-confirm-btn"
            >
              放弃草稿并切换
            </button>
          </>
        )}
      >
        {pendingComposeSwitch ? (
          <div className="hg-modal-info-box">
            {pendingComposeSwitch.kind === 'new' ? (
              <div>
                当前草稿（{composeStackName.trim() || selectedComposeStack || '未命名编排栈'}）包含未提交的修改。确定放弃当前草稿并新建空白编排栈吗？
              </div>
            ) : (
              <div>
                当前草稿（{composeStackName.trim() || selectedComposeStack || '未命名编排栈'}）包含未提交的修改。确定放弃当前草稿并切换至编排栈「
                <code>{pendingComposeSwitch.stackName}</code>」吗？
              </div>
            )}
          </div>
        ) : null}
      </HyperGlassModal>

      {/* Compose Stack Name Switch Confirmation Modal */}
      <HyperGlassModal
        isOpen={pendingStackNameFill !== null}
        modalId="docker-compose-stack-name-switch-modal"
        title="确认仅切换编排栈名称"
        subtitle="该操作只会修改栈名输入框，不会读取已有栈的 YAML 配置"
        backdropTestId="docker-compose-stack-name-switch-modal"
        dialogTestId="docker-compose-stack-name-switch-dialog"
        closeAriaLabel="关闭切换编排栈名称确认弹窗"
        onClose={() => setPendingStackNameFill(null)}
        footer={({ onRequestClose }) => (
          <>
            <button type="button" className="hg-btn" onClick={onRequestClose}>
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              onClick={() => {
                if (pendingStackNameFill) {
                  applyComposeStackNameFill(pendingStackNameFill);
                }
                setPendingStackNameFill(null);
              }}
              data-testid="docker-compose-stack-name-switch-confirm-btn"
            >
              确认仅填入栈名
            </button>
          </>
        )}
      >
        {pendingStackNameFill ? (
          <div className="hg-workbench-stack" style={{ gap: 12 }}>
            <div className="hg-modal-info-box">
              <div>
                编辑器中当前存在未提交的 YAML 草稿
                {composeStackName.trim()
                  ? `（原目标栈名：「${composeStackName.trim()}」）`
                  : '（尚未指定目标栈名）'}
                。
              </div>
              <div style={{ marginTop: 6 }}>
                继续后仅会将栈名改为「<strong>{pendingStackNameFill}</strong>」，
                <strong>不会</strong>载入该栈现有的 <code>docker-compose.yml</code>，当前 YAML 与环境变量草稿会原样保留。请确认是否继续，避免误将当前草稿部署到新目标栈。
              </div>
            </div>
          </div>
        ) : null}
      </HyperGlassModal>
    </div>
  );
};
