import type {
  AlertSummaryPayload,
  AlertsPayload,
  DockerContainerItem,
  SmartDriveItem,
  SmartTestSummaryPayload,
  SmartTestsPayload,
  UpsSnapshot,
} from '../state/hardwareModels';
import type { HistoryPoint } from '../state/chartGeometry';
import type { PollingSequenceState } from '../state/pollingAndFormat';

export interface LiveSnapshotPayload {
  ok?: boolean;
  sampledAtMs?: number;
  updatedAt?: string;
  hostname?: string;
  platform?: string;
  kernel?: string;
  uptimeSec?: number | null;
  cpu?: {
    percent: number | null;
    source?: string;
    cores?: number;
    load?: {
      load1: number;
      load5: number;
      load15: number;
    } | null;
  };
  memory?: {
    available?: boolean;
    percent: number | null;
    totalBytes: number | null;
    usedBytes: number | null;
    availBytes?: number | null;
    cachedBytes?: number | null;
    swapTotalBytes?: number | null;
    swapUsedBytes?: number | null;
    swapPercent?: number | null;
  };
  storage?: {
    mount?: string;
    percent: number | null;
    totalBytes: number | null;
    usedBytes: number | null;
    freeBytes: number | null;
    source?: string;
  };
  network?: {
    interfaces?: string[];
    rxBps: number | null;
    txBps: number | null;
    unit?: string;
    source?: string;
  };
  diskIo?: {
    devices?: string[];
    readBps: number | null;
    writeBps: number | null;
    unit?: string;
    source?: string;
  };
  sensors?: {
    temperatures?: Array<{
      id: string;
      label: string;
      celsius: number;
      source?: string;
    }>;
    fans?: Array<{
      id: string;
      label: string;
      rpm: number;
      source?: string;
    }>;
    summary?: {
      maxCelsius: number | null;
      avgCelsius: number | null;
      tempCount?: number;
      fanCount?: number;
    };
  };
  ups?: UpsSnapshot;
  alertSummary?: AlertSummaryPayload;
  smartTestSummary?: SmartTestSummaryPayload;
}

export interface DetailsSnapshotPayload {
  ok?: boolean;
  sampledAtMs?: number;
  drives?: {
    available: boolean;
    cachedAtMs: number | null;
    ttlSec: number;
    standbyProtected?: boolean;
    items: SmartDriveItem[];
  };
  docker?: {
    available: boolean;
    cachedAtMs: number | null;
    statsTtlSec: number;
    serviceActive: boolean;
    version: string | null;
    error: string | null;
    counts?: {
      total: number;
      running: number;
      exited: number;
      other: number;
    };
    containers: DockerContainerItem[];
  };
  history?: {
    intervalSec: number;
    maxPoints: number;
    cursor?: string | null;
    incremental?: boolean;
    points: HistoryPoint[];
  };
  smartTests?: SmartTestsPayload;
  alerts?: AlertsPayload;
}

export type UpsPolicySyncState = 'idle' | 'submitting' | 'reconciling' | 'unconfirmed';

export interface UpsObservation {
  sampledAtMs: number;
  ups: UpsSnapshot;
}

export type UpsSource = 'live' | 'watch' | 'monitor';

export type TimedUps = {
  ups: UpsSnapshot;
  sampledAtMs?: number | null;
  boot: string;
  tick?: number | null;
  until: number;
  bootOrder: number;
};

export type UpsReadings = Partial<Record<UpsSource, TimedUps>>;

export interface DeviceManagerMountContext {
  basePath?: string;
  marketPath?: string;
  session?: string;
  csrf?: string;
  assetBase?: string;
  onReturn?: (() => void) | null;
  shadowHost?: HTMLElement | ShadowRoot | null;
  initialLive?: LiveSnapshotPayload | null;
  initialDetails?: DetailsSnapshotPayload | null;
  initialPolicySyncState?: UpsPolicySyncState;
}

export interface DeviceManagerRuntimeEnv {
  basePath: string;
  sessionToken: string;
  csrfToken: string;
  assetBase?: string;
  clientId?: string;
  fetchImpl?: typeof fetch;
  setIntervalImpl?: (handler: () => void, timeoutMs: number) => unknown;
  clearIntervalImpl?: (id: unknown) => void;
  setTimeoutImpl?: (handler: () => void, timeoutMs: number) => unknown;
  clearTimeoutImpl?: (id: unknown) => void;
  liveTimeoutMs?: number;
  detailsTimeoutMs?: number;
  policyTimeoutMs?: number;
  documentLike?: {
    hidden?: boolean;
    addEventListener?: (type: string, listener: () => void) => void;
    removeEventListener?: (type: string, listener: () => void) => void;
  } | null;
  onLiveUpdate: (
    updater: (prev: LiveSnapshotPayload | null) => LiveSnapshotPayload | null,
  ) => void;
  onDetailsUpdate: (details: DetailsSnapshotPayload) => void;
  onUpsObservation?: (sample: UpsObservation | null) => void;
  onToast: (message: string) => void;
  onPageHiddenChange?: (hidden: boolean) => void;
  onMutatingChange?: (mutating: boolean) => void;
  onPolicySyncStateChange?: (state: UpsPolicySyncState) => void;
  onChannelError?: (message: string | null, channel: 'live' | 'details') => void;
}

export interface DeviceManagerRuntimeController {
  start: () => void;
  stop: () => void;
  fetchLive: (options?: { force?: boolean }) => Promise<boolean>;
  fetchDetails: (options?: { force?: boolean; fullHistory?: boolean }) => Promise<boolean>;
  refreshAll: () => Promise<void>;
  toggleUpsPolicy: (nextEnabled: boolean) => Promise<void>;
  getState: () => {
    active: boolean;
    mutating: boolean;
    policySyncState: UpsPolicySyncState;
    seqTracker: PollingSequenceState;
  };
}
