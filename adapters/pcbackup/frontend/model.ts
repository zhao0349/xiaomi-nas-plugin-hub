import { formatByteSize } from '../../../frontend/src/lib/byteFormat';
import type { TaskProgressStatus } from '../../../frontend/src/lib/taskProgressState';
import type { WebdavSchedule } from '../../../frontend/src/lib/pluginWorkbenches';

export const PCBACKUP_JOB_POLL_INTERVAL_MS = 3000;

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

export const DEFAULT_PCBACKUP_RELEASE_INFO: PcBackupCompanionReleaseInfo = {
  available: false,
  version: '0.1.0',
  protocolVersion: 1,
  arch: 'win-x64',
  packaging: 'pyinstaller-onedir-zip',
  authenticodeSigned: false,
  signatureType: 'project-p256-detached',
  downloadUrl: null,
  sha256: null,
  filename: null,
};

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

export interface PcBackupPairingBundleResult {
  pairingId: string;
  nasUrl: string;
  certSha256: string;
  deadlineSec: number;
  pairingBundle: string;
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

export function hasActivePcBackupJobs(
  jobs: ReadonlyArray<{
    status?: string;
    phase?: string;
    pendingCommand?: { status?: string } | null;
  }>,
): boolean {
  return jobs.some((job) => {
    if (job.status === 'transferring' || job.status === 'confirming') {
      return true;
    }
    if (
      job.phase === 'scanning' ||
      job.phase === 'hashing' ||
      job.phase === 'planning' ||
      job.phase === 'transferring' ||
      job.phase === 'retrying' ||
      job.phase === 'resuming' ||
      job.phase === 'confirming'
    ) {
      return true;
    }
    const cmdStatus = job.pendingCommand?.status;
    return cmdStatus === 'dispatched' || cmdStatus === 'acknowledged' || cmdStatus === 'running';
  });
}

export function formatUnixTime(ts: number): string {
  if (!ts || !Number.isFinite(ts)) {
    return '尚未连接';
  }
  try {
    return new Date(ts * 1000).toLocaleString();
  } catch {
    return String(ts);
  }
}

export function formatBytesHuman(bytes: number): string {
  return formatByteSize(bytes, { units: ['B', 'KB', 'MB', 'GB', 'TB'], decimals: 2 });
}
