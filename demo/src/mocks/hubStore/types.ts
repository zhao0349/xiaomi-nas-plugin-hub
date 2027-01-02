import type { LogSettings } from '../../../../frontend/src/lib/diagnosticsClient';
import type {
  DeveloperModeState,
  DeveloperModeStatus,
} from '../../../../frontend/src/lib/developerModeState';
import type { NotificationItem } from '../../../../frontend/src/lib/notificationCenter';
import type {
  CatalogCategory,
  CatalogPackage,
  OfficialAppItem,
} from '../../../../frontend/src/lib/pluginCardState';
import type { WebAppCardItem } from '../../../../frontend/src/lib/webApps';

export const NOTIF_ID_REGEX = /^[A-Za-z0-9:._-]{1,96}$/;
export const NOTIF_OWNER_REGEX = /^(?:hub|[a-z0-9][a-z0-9-]{0,63})$/;
export const NOTIF_TERMINAL_RETENTION_MS = 24 * 60 * 60 * 1000;

export const CATEGORIES: CatalogCategory[] = [
  { id: 'monitoring', label: '监控运维' },
  { id: 'container', label: '容器服务' },
  { id: 'media', label: '影音录像' },
  { id: 'backup', label: '备份同步' },
  { id: 'files', label: '文件共享' },
  { id: 'download', label: '离线下载' },
];

export const OFFICIAL_SIGNER =
  'SHA256:9f2c8e1a44d7b0e2196f3a8d10c5e2b79f4a8d3c1e7b905a2d6c8e4b1a3f5d70';

export const FIRST_PARTY_BRIDGE_IDS = new Set([
  'nvr',
  'devicemanager',
  'dockerctl',
  'pcbackup',
  'motrix',
  'webdav',
  'qbittorrent',
  '115sync',
  'aliyundrivesync',
]);

export const DEMO_SAMPLE_FAVICON_PNG_B64 =
  'iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAAGUlEQVR4nGNQKvr2nxLMMGrAqAGjBgwXAwALu4kfBhqRzQAAAABJRU5ErkJggg==';

export type DemoStoredNotification = NotificationItem & {
  dismissed: boolean;
  lastHeartbeatAtMs: number;
};

export interface DemoSourceItem {
  id: string;
  name: string;
  url: string;
  fingerprint: string;
  enabled: boolean;
  error?: string;
}

export interface DemoBatchUpdateItem {
  targetKey: string;
  targetType: 'hub' | 'plugin';
  targetId: string;
  name: string;
  sourceId: string;
  sourceName: string;
  fromVersion: string;
  toVersion: string;
  status:
    | 'queued'
    | 'running'
    | 'waiting_restart'
    | 'succeeded'
    | 'failed'
    | 'skipped'
    | 'cancelled'
    | 'interrupted';
  stage: string;
  detail: string;
  percent: number | null;
  progressMode: 'determinate' | 'indeterminate';
  errorCode?: string | null;
  error?: string | null;
  operationId?: string | null;
}

export interface DemoBatchUpdate {
  batchId: string;
  status: 'running' | 'waiting_hub_restart' | 'completed' | 'cancelled' | 'failed';
  createdAt: number;
  updatedAt: number;
  finishedAt: number | null;
  cancelRequested: boolean;
  currentTarget: string | null;
  hubFromVersion: string | null;
  hubTargetVersion: string | null;
  items: DemoBatchUpdateItem[];
}

export interface DemoAutoUpdateHistoryItem {
  timestamp: number;
  targetType: 'plugin';
  targetId: string;
  targetName: string;
  fromVersion: string;
  toVersion: string;
  status: 'succeeded' | 'deferred';
  reason: string;
}

export interface HubStoreState {
  authenticated: boolean;
  authUserId: string;
  authTokenSeq: number;
  authConfigCorrupted: boolean;
  packages: CatalogPackage[];
  officialApps: OfficialAppItem[];
  cacheClearedByPlugin: Set<string>;
  serviceStatusByPlugin: Map<string, string>;
  logSettings: LogSettings;
  hubVersion: string;
  hubLatestVersion: string;
  lastUpdateCheckAt: number;
  updateIgnores: Map<string, { mode: 'version' | 'all'; version?: string; ignoredAt: number }>;
  batchUpdate: DemoBatchUpdate | null;
  batchTimer: ReturnType<typeof setTimeout> | null;
  autoUpdateConfig: {
    autoUpdateHub: boolean;
    autoUpdatePlugins: boolean;
    includeThirdPartySources: boolean;
  };
  autoUpdateHistory: DemoAutoUpdateHistoryItem[];
  developerMode: DeveloperModeStatus;
  developerModeListeners: Set<(state: DeveloperModeState) => void>;
  sources: DemoSourceItem[];
  pendingPreviewCandidate: DemoSourceItem | null;
  manualUploadPreview: {
    token: string;
    id: string;
    name: string;
    version: string;
  } | null;
  webApps: WebAppCardItem[];
  webAppIcons: Map<string, string>;
  nextWebAppId: number;
  readonly webAppReservedPorts: number[];
  notifications: Map<string, DemoStoredNotification>;
  notificationSeq: number;
}

export function compareSemver(a: string, b: string): number {
  const pa = a.split('.').map((n) => parseInt(n, 10) || 0);
  const pb = b.split('.').map((n) => parseInt(n, 10) || 0);
  const len = Math.max(pa.length, pb.length);
  for (let i = 0; i < len; i += 1) {
    const da = pa[i] ?? 0;
    const db = pb[i] ?? 0;
    if (da !== db) return da < db ? -1 : 1;
  }
  return 0;
}
