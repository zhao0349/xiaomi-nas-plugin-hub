import {
  resolveTaskProgressPresentation,
  type TaskProgressPresentation,
  type TaskProgressStatus,
} from "../../lib/pluginWorkbenches";
import type { WebdavSchedule } from "../webdav/model";

// ============================================================================
// 5. PC Backup Workbench Pure Logic (pcbackup, TLS-pinned Windows Companion)
// ============================================================================

export const PC_BACKUP_NON_DESTRUCTIVE_RECOVERY_NOTE =
  '单向非破坏增量备份：Windows 本机删文件、磁盘离线或撤销授权均不会删除 NAS 上已提交的历史备份。需恢复文件时，可直接通过小米 NAS 客户端或局域网 SMB 打开对应 NAS 目标目录按原目录结构复制取回。';

interface PcBackupAuthorizedSource {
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

interface PcBackupPendingCommand {
  id: string;
  type: 'trigger' | 'full_verify';
  requestedAt: number;
  status: 'dispatched' | 'running' | 'completed' | 'rejected';
}

interface PcBackupReportIssue {
  path: string;
  kind: 'filtered' | 'skipped' | 'failed';
  reason: string;
}

interface PcBackupReportSummary {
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

type PcBackupJobPhase =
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

interface PcBackupJobPresentation {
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
