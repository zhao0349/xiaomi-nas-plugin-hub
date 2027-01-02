import type {
  PcBackupBrowseEntry,
  PcBackupCompanionReleaseInfo,
  PcBackupDeviceItem,
  PcBackupFileVersionItem,
  PcBackupJobItem,
  PcBackupRetentionPolicy,
} from '../../../frontend/src/workbenches/pcbackup/model';
import { formatPcBackupRetentionLabel } from '../../../frontend/src/workbenches/pcbackup/presentationModel';
import {
  errorResponse,
  jsonResponse,
  validateDemoCreateSubfolder,
  type DemoEndpointHandler,
  type DemoRequestContext,
} from './types';

const PC_BACKUP_SCHEDULE_LABELS: Record<string, string> = {
  manual: '仅手动触发增量同步',
  '15m': '每 15 分钟增量同步',
  '1h': '每 1 小时增量同步',
  '6h': '每 6 小时增量同步',
  '24h': '每 24 小时增量同步',
};

interface DemoMockFileRecord {
  relPath: string;
  current: {
    size: number;
    sizeText: string;
    mtime: number;
    content: string;
  } | null;
  versions: Array<PcBackupFileVersionItem & { content: string }>;
}

function formatDemoBytes(size: number): string {
  const value = Math.max(0, Number(size) || 0);
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
  if (value < 1024 * 1024 * 1024) return `${(value / (1024 * 1024)).toFixed(2)} MB`;
  return `${(value / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

function normalizeDemoRetention(raw: unknown): PcBackupRetentionPolicy {
  if (!raw || typeof raw !== 'object') {
    return { mode: 'off', maxVersions: 10, retentionDays: 30 };
  }
  const obj = raw as Record<string, unknown>;
  const mode = obj.mode === 'count' || obj.mode === 'days' ? obj.mode : 'off';
  const maxVersions = Math.max(1, Math.min(1000, Number(obj.maxVersions) || 10));
  const retentionDays = Math.max(1, Math.min(3650, Number(obj.retentionDays) || 30));
  return { mode, maxVersions, retentionDays };
}

export class PcBackupMock implements DemoEndpointHandler {
  private devices: PcBackupDeviceItem[] = [];
  private jobs: PcBackupJobItem[] = [];
  private nasDirectories: string[] = [];
  private companionRelease!: PcBackupCompanionReleaseInfo;
  private jobFiles: Record<string, DemoMockFileRecord[]> = {};

  constructor() {
    this.reset();
  }

  private recomputeArchiveStats(jobId: string): void {
    const files = this.jobFiles[jobId] ?? [];
    let count = 0;
    let totalBytes = 0;
    for (const file of files) {
      for (const ver of file.versions) {
        count += 1;
        totalBytes += ver.size;
      }
    }
    this.jobs = this.jobs.map((j) =>
      j.id === jobId
        ? {
            ...j,
            versionArchiveCount: count,
            versionArchiveBytes: totalBytes,
            versionArchiveBytesText: formatDemoBytes(totalBytes),
          }
        : j,
    );
  }

  reset(): void {
    const nowSec = Math.floor(Date.now() / 1000);
    this.nasDirectories = [
      '/nas/pool0/u10001/data/PCBackups',
      '/nas/pool0/u10001/data/PCBackups/Workstation',
      '/nas/pool0/u10001/data/PCBackups/LightroomRAW',
      '/nas/pool0/u10001/data/Photos',
      '/nas/pool0/u10001/data/Restored',
    ];
    this.devices = [
      {
        deviceId: 'pc-studio-01',
        deviceName: 'Xiaomi-Book-Pro-16',
        clientVersion: '1.2.4',
        protocolVersion: 1,
        createdAt: nowSec - 86400 * 14,
        lastSeenAt: nowSec - 18,
        online: true,
        revoked: false,
        authorizedSources: [
          {
            sourceId: 'src-projects',
            displayName: 'StudioProjects',
            displayPath: 'D:\\Workspace\\StudioProjects',
            available: true,
            revoked: false,
          },
          {
            sourceId: 'src-raw',
            displayName: '2026_RAW',
            displayPath: 'D:\\LightroomCatalog\\2026_RAW',
            available: true,
            revoked: false,
          },
        ],
      },
      {
        deviceId: 'pc-desktop-02',
        deviceName: 'Render-Workstation',
        clientVersion: '1.2.4',
        protocolVersion: 1,
        createdAt: nowSec - 86400 * 30,
        lastSeenAt: nowSec - 7200,
        online: false,
        revoked: false,
        authorizedSources: [
          {
            sourceId: 'src-cad',
            displayName: 'DesignAssets',
            displayPath: 'E:\\Archive\\DesignAssets',
            available: true,
            revoked: false,
          },
        ],
      },
    ];
    const policy1: PcBackupRetentionPolicy = { mode: 'days', maxVersions: 10, retentionDays: 30 };
    const policy2: PcBackupRetentionPolicy = { mode: 'count', maxVersions: 5, retentionDays: 30 };
    this.jobs = [
      {
        id: 'pcb-job-1',
        deviceId: 'pc-studio-01',
        sourceId: 'src-raw',
        sourceName: '2026_RAW',
        pcName: 'Xiaomi-Book-Pro-16',
        sourcePath: 'D:\\LightroomCatalog\\2026_RAW',
        nasTargetPath: '/nas/pool0/u10001/data/PCBackups/LightroomRAW',
        schedule: '1h',
        scheduleLabel: '每 1 小时增量对比',
        retentionPolicy: policy1,
        retentionLabel: formatPcBackupRetentionLabel(policy1),
        versionArchiveBytes: 1843200,
        versionArchiveBytesText: '1.76 MB',
        versionArchiveCount: 1,
        addedFiles: 128,
        modifiedFiles: 14,
        unchangedFiles: 2840,
        transferredBytesText: '18.6 GB / 27.4 GB',
        percent: 68,
        serverConfirmedCompleted: false,
        status: 'transferring',
        phase: 'transferring',
        localPaused: false,
        deviceRevoked: false,
        lastSyncAt: '正在传输 2026-12/DSC_4092.ARW · 42.8 MB/s',
      },
      {
        id: 'pcb-job-2',
        deviceId: 'pc-studio-01',
        sourceId: 'src-projects',
        sourceName: 'StudioProjects',
        pcName: 'Xiaomi-Book-Pro-16',
        sourcePath: 'D:\\Workspace\\StudioProjects',
        nasTargetPath: '/nas/pool0/u10001/data/PCBackups/Workstation',
        schedule: '6h',
        scheduleLabel: '每 6 小时',
        retentionPolicy: policy2,
        retentionLabel: formatPcBackupRetentionLabel(policy2),
        versionArchiveBytes: 0,
        versionArchiveBytesText: '0 B',
        versionArchiveCount: 0,
        addedFiles: 46,
        modifiedFiles: 19,
        unchangedFiles: 18355,
        transferredBytesText: '4.12 GB',
        percent: 100,
        serverConfirmedCompleted: true,
        status: 'completed',
        phase: 'completed',
        localPaused: false,
        deviceRevoked: false,
        lastSyncAt: '12 分钟前完成校验（共 18,420 个文件）',
      },
    ];
    this.jobFiles = {
      'pcb-job-1': [
        {
          relPath: '2026-12/DSC_4092.ARW',
          current: {
            size: 42800000,
            sizeText: formatDemoBytes(42800000),
            mtime: nowSec - 600,
            content: 'RAW-DEMO-V2',
          },
          versions: [
            {
              versionId: 'v-raw-01',
              size: 1843200,
              sha256: 'a'.repeat(64),
              archivedAt: nowSec - 86400,
              reason: 'modified',
              generation: 1,
              available: true,
              content: 'RAW-DEMO-V1',
            },
          ],
        },
      ],
      'pcb-job-2': [
        {
          relPath: 'docs/architecture.md',
          current: {
            size: 24576,
            sizeText: formatDemoBytes(24576),
            mtime: nowSec - 720,
            content: '# Architecture v3 (Current)\n',
          },
          versions: [
            {
              versionId: 'v-arch-02',
              size: 21504,
              sha256: 'b'.repeat(64),
              archivedAt: nowSec - 3600 * 6,
              reason: 'modified',
              generation: 4,
              available: true,
              content: '# Architecture v2\n',
            },
            {
              versionId: 'v-arch-01',
              size: 18432,
              sha256: 'c'.repeat(64),
              archivedAt: nowSec - 86400 * 2,
              reason: 'modified',
              generation: 3,
              available: true,
              content: '# Architecture v1\n',
            },
          ],
        },
        {
          relPath: 'docs/legacy-notes.txt',
          current: null,
          versions: [
            {
              versionId: 'v-legacy-del',
              size: 4096,
              sha256: 'd'.repeat(64),
              archivedAt: nowSec - 86400,
              reason: 'deleted',
              generation: 4,
              available: true,
              content: 'Legacy notes before deletion\n',
            },
          ],
        },
        {
          relPath: 'README.md',
          current: {
            size: 3072,
            sizeText: formatDemoBytes(3072),
            mtime: nowSec - 1800,
            content: '# StudioProjects\n',
          },
          versions: [],
        },
      ],
    };
    this.recomputeArchiveStats('pcb-job-1');
    this.recomputeArchiveStats('pcb-job-2');
    this.companionRelease = {
      available: true,
      version: '0.2.0',
      protocolVersion: 1,
      arch: 'win-x64',
      packaging: 'pyinstaller-onedir-zip',
      authenticodeSigned: false,
      signatureType: 'project-p256-detached',
      downloadUrl: 'https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/download/v1.1.0/xiaomi-pcbackup-companion-0.2.0-win-x64.zip',
      sha256: '1102c2900bb0774c91d35a636a021e19d52c5eca1e2e5c46548fcf2d98c1ecb0',
      filename: 'xiaomi-pcbackup-companion-0.2.0-win-x64.zip',
    };
  }

  private fullStatusPayload() {
    return {
      ok: true,
      poolReady: true,
      jobs: this.jobs,
      devices: this.devices,
      lanTlsCertSha256: '9d4e7f2b1c8a5e03b2f4d1a6c9e807124b5c6d7e8f9a0b1c2d3e4f5a6b7c8d9e',
      lanTlsPort: 18443,
      companionRelease: this.companionRelease,
      directories: this.nasDirectories,
    };
  }

  handle(req: DemoRequestContext): Response {
    const p = req.path;
    if (p === '/api/status' && req.method === 'GET') {
      return jsonResponse(this.fullStatusPayload());
    }
    if (p === '/api/jobs' && req.method === 'GET') {
      const modes = req.searchParams.getAll('mode');
      if (modes.length > 1) {
        return errorResponse('mode 参数仅支持 light 或 full', 400, { errorCode: 'INVALID_MODE' });
      }
      const mode = (modes[0] ?? '').trim();
      if (mode === 'light') {
        return jsonResponse({ ok: true, jobs: this.jobs, devices: this.devices });
      }
      if (mode && mode !== 'full') {
        return errorResponse('mode 参数仅支持 light 或 full', 400, { errorCode: 'INVALID_MODE' });
      }
      return jsonResponse(this.fullStatusPayload());
    }
    if (p === '/api/companion/pairings' && req.method === 'POST') {
      const body = req.bodyJson<{ nasUrl?: string; label?: string }>();
      const nasUrl = String(body.nasUrl || 'https://192.168.31.10:18443').trim();
      const pairingId = `pair-${Date.now()}`;
      const certSha256 = '9d4e7f2b1c8a5e03b2f4d1a6c9e807124b5c6d7e8f9a0b1c2d3e4f5a6b7c8d9e';
      const expiresAt = Math.floor(Date.now() / 1000) + 600;
      const pairingBundle = JSON.stringify({
        v: 1,
        pairingId,
        nasUrl,
        certSha256,
        label: body.label || 'Windows-Demo',
        token: 'demo-one-time-pair-token',
      });
      return jsonResponse({
        ok: true,
        pairingId,
        nasUrl,
        certSha256,
        expiresAt,
        pairingBundle,
      });
    }
    if (p === '/api/companion/devices/revoke' && req.method === 'POST') {
      const body = req.bodyJson<{ deviceId?: string }>();
      this.devices = this.devices.map((d) => (d.deviceId === body.deviceId ? { ...d, revoked: true, online: false } : d));
      this.jobs = this.jobs.map((j) => (j.deviceId === body.deviceId ? { ...j, deviceRevoked: true, status: 'paused', phase: 'paused' } : j));
      return jsonResponse({ ok: true });
    }
    if (p === '/api/jobs' && req.method === 'POST') {
      const body = req.bodyJson<Record<string, unknown>>();
      const dev = this.devices.find((d) => d.deviceId === body.deviceId) ?? this.devices[0];
      const src = dev?.authorizedSources.find((s) => s.sourceId === body.sourceId);
      const scheduleKey = String(body.schedule || '6h');
      const schedule = scheduleKey as NonNullable<PcBackupJobItem['schedule']>;
      const nasTargetPath =
        String(
          body.nasTargetPath || body.targetNasPath || '/nas/pool0/u10001/data/PCBackups',
        ).trim() || '/nas/pool0/u10001/data/PCBackups';
      const scheduleLabel =
        PC_BACKUP_SCHEDULE_LABELS[scheduleKey] ?? String(body.scheduleLabel || '每 6 小时增量同步');
      const retentionPolicy = normalizeDemoRetention(body.retentionPolicy);
      const job: PcBackupJobItem = {
        id: `pcb-job-${Date.now()}`,
        deviceId: dev?.deviceId ?? 'pc-studio-01',
        sourceId: src?.sourceId ?? 'src-projects',
        sourceName: src?.displayName ?? 'StudioProjects',
        pcName: dev?.deviceName ?? 'Xiaomi-Book-Pro-16',
        sourcePath: src?.displayPath ?? String(body.sourcePath || 'D:\\Workspace\\StudioProjects'),
        nasTargetPath,
        schedule,
        scheduleLabel,
        retentionPolicy,
        retentionLabel: formatPcBackupRetentionLabel(retentionPolicy),
        versionArchiveBytes: 0,
        versionArchiveBytesText: '0 B',
        versionArchiveCount: 0,
        addedFiles: 0,
        modifiedFiles: 0,
        unchangedFiles: 0,
        transferredBytesText: '0 B',
        percent: 0,
        serverConfirmedCompleted: false,
        status: 'transferring',
        phase: 'queued',
        localPaused: false,
        deviceRevoked: false,
        lastSyncAt: '已就绪 · 等待下次同步调度',
      };
      this.jobs.unshift(job);
      this.jobFiles[job.id] = [];
      return jsonResponse({ ok: true, job });
    }
    if (p === '/api/jobs/retention' && req.method === 'POST') {
      const body = req.bodyJson<{ jobId?: string; retentionPolicy?: unknown }>();
      const job = this.jobs.find((j) => j.id === body.jobId);
      if (!job) {
        return errorResponse('备份任务不存在', 404, { errorCode: 'JOB_NOT_FOUND' });
      }
      const policy = normalizeDemoRetention(body.retentionPolicy);
      this.jobs = this.jobs.map((j) =>
        j.id === job.id
          ? { ...j, retentionPolicy: policy, retentionLabel: formatPcBackupRetentionLabel(policy) }
          : j,
      );
      if (policy.mode === 'count') {
        for (const f of this.jobFiles[job.id] ?? []) {
          f.versions = f.versions.slice(0, policy.maxVersions);
        }
        this.recomputeArchiveStats(job.id);
      }
      const updated = this.jobs.find((j) => j.id === job.id)!;
      return jsonResponse({ ok: true, job: updated });
    }
    if (p === '/api/jobs/browse' && req.method === 'GET') {
      const jobId = (req.searchParams.get('jobId') ?? '').trim();
      const job = this.jobs.find((j) => j.id === jobId);
      if (!job) {
        return errorResponse('备份任务不存在', 404, { errorCode: 'JOB_NOT_FOUND' });
      }
      const relDir = (req.searchParams.get('path') ?? '').trim().replace(/^\/+|\/+$/g, '');
      const includeDeleted = ['1', 'true', 'yes'].includes((req.searchParams.get('includeDeleted') ?? '').toLowerCase());
      const prefix = relDir ? `${relDir}/` : '';
      const dirMap = new Map<string, PcBackupBrowseEntry>();
      const fileEntries: PcBackupBrowseEntry[] = [];
      for (const rec of this.jobFiles[jobId] ?? []) {
        if (prefix && !rec.relPath.startsWith(prefix)) continue;
        const remainder = prefix ? rec.relPath.slice(prefix.length) : rec.relPath;
        if (!remainder) continue;
        const slashIdx = remainder.indexOf('/');
        if (slashIdx >= 0) {
          const childDir = remainder.slice(0, slashIdx);
          const childRel = prefix ? `${prefix}${childDir}` : childDir;
          if (!rec.current && !includeDeleted) continue;
          const existing = dirMap.get(childRel);
          if (!existing) {
            dirMap.set(childRel, {
              name: childDir,
              relPath: childRel,
              kind: 'dir',
              size: 0,
              mtime: rec.current?.mtime ?? rec.versions[0]?.archivedAt ?? 0,
              deleted: !rec.current,
              versionCount: 0,
              latestVersionId: null,
            });
          } else if (rec.current) {
            existing.deleted = false;
          }
        } else {
          if (!rec.current && !includeDeleted) continue;
          const latestVer = rec.versions[0];
          const size = rec.current?.size ?? latestVer?.size ?? 0;
          fileEntries.push({
            name: remainder,
            relPath: rec.relPath,
            kind: 'file',
            size,
            mtime: rec.current?.mtime ?? latestVer?.archivedAt ?? 0,
            deleted: !rec.current,
            versionCount: rec.versions.length,
            latestVersionId: latestVer?.versionId ?? null,
          });
        }
      }
      const entries = [...Array.from(dirMap.values()).sort((a, b) => a.name.localeCompare(b.name)), ...fileEntries.sort((a, b) => a.name.localeCompare(b.name))];
      return jsonResponse({
        ok: true,
        jobId,
        path: relDir,
        nasTargetPath: job.nasTargetPath,
        entries,
      });
    }
    if (p === '/api/jobs/versions' && req.method === 'GET') {
      const jobId = (req.searchParams.get('jobId') ?? '').trim();
      const relPath = (req.searchParams.get('relPath') ?? '').trim();
      const rec = (this.jobFiles[jobId] ?? []).find((f) => f.relPath === relPath);
      if (!rec) {
        return errorResponse('未找到该文件或历史版本', 404, { errorCode: 'FILE_NOT_FOUND' });
      }
      return jsonResponse({
        ok: true,
        jobId,
        relPath,
        current: rec.current
          ? { exists: true, size: rec.current.size, mtime: rec.current.mtime, sha256: 'f'.repeat(64) }
          : { exists: false, size: 0, mtime: 0, sha256: '' },
        versions: rec.versions.map(({ content: _c, ...rest }) => rest),
      });
    }
    if (p === '/api/jobs/download' && req.method === 'GET') {
      const jobId = (req.searchParams.get('jobId') ?? '').trim();
      const relPath = (req.searchParams.get('relPath') ?? '').trim();
      const versionId = (req.searchParams.get('versionId') ?? '').trim();
      const rec = (this.jobFiles[jobId] ?? []).find((f) => f.relPath === relPath);
      if (!rec) {
        return errorResponse('文件不存在', 404, { errorCode: 'FILE_NOT_FOUND' });
      }
      let content: string | null = null;
      if (versionId) {
        content = rec.versions.find((v) => v.versionId === versionId)?.content ?? null;
      } else {
        content = rec.current?.content ?? null;
      }
      if (content === null) {
        return errorResponse('目标版本不存在', 404, { errorCode: 'VERSION_NOT_FOUND' });
      }
      const filename = relPath.split('/').pop() || 'download.bin';
      return new Response(content, {
        status: 200,
        headers: {
          'Content-Type': 'application/octet-stream',
          'Content-Disposition': `attachment; filename="${encodeURIComponent(filename)}"`,
          'X-Content-Type-Options': 'nosniff',
        },
      });
    }
    if (p === '/api/jobs/restore' && req.method === 'POST') {
      const body = req.bodyJson<{
        jobId?: string;
        relPath?: string;
        versionId?: string;
        targetMode?: 'original' | 'custom';
        targetDir?: string;
      }>();
      const job = this.jobs.find((j) => j.id === body.jobId);
      if (!job) {
        return errorResponse('备份任务不存在', 404, { errorCode: 'JOB_NOT_FOUND' });
      }
      const relPath = String(body.relPath || '').trim();
      const rec = (this.jobFiles[job.id] ?? []).find((f) => f.relPath === relPath);
      if (!rec) {
        return errorResponse('未找到要恢复的文件', 404, { errorCode: 'FILE_NOT_FOUND' });
      }
      const ver = body.versionId ? rec.versions.find((v) => v.versionId === body.versionId) : null;
      if (body.versionId && !ver) {
        return errorResponse('目标历史版本不存在', 404, { errorCode: 'VERSION_NOT_FOUND' });
      }
      const restoredContent = ver ? ver.content : rec.current?.content;
      const restoredSize = ver ? ver.size : rec.current?.size ?? 0;
      if (restoredContent === undefined) {
        return errorResponse('当前文件已删除，请选择历史版本进行恢复', 404, { errorCode: 'FILE_NOT_FOUND' });
      }
      const targetMode = body.targetMode === 'custom' ? 'custom' : 'original';
      const nowSec = Math.floor(Date.now() / 1000);
      let restoredPath = `${job.nasTargetPath.replace(/\/+$/, '')}/${relPath}`;
      if (targetMode === 'custom') {
        const customDir = String(body.targetDir || '/nas/pool0/u10001/data/Restored').replace(/\/+$/, '');
        restoredPath = `${customDir}/${relPath.split('/').pop() || 'restored.bin'}`;
      } else {
        if (rec.current && job.retentionPolicy?.mode && job.retentionPolicy.mode !== 'off') {
          rec.versions.unshift({
            versionId: `v-pre-${Date.now()}`,
            size: rec.current.size,
            sha256: 'e'.repeat(64),
            archivedAt: nowSec,
            reason: 'pre_restore',
            generation: 99,
            available: true,
            content: rec.current.content,
          });
        }
        rec.current = {
          size: restoredSize,
          sizeText: formatDemoBytes(restoredSize),
          mtime: nowSec,
          content: restoredContent,
        };
        if (job.retentionPolicy?.mode === 'count') {
          rec.versions = rec.versions.slice(0, Math.max(1, job.retentionPolicy.maxVersions));
        }
        this.recomputeArchiveStats(job.id);
      }
      const updated = this.jobs.find((j) => j.id === job.id)!;
      return jsonResponse({
        ok: true,
        restoredPath,
        relPath,
        restoredSize,
        versionId: body.versionId ?? null,
        targetMode,
        job: updated,
      });
    }
    if (p === '/api/jobs/action' && req.method === 'POST') {
      const body = req.bodyJson<{ jobId?: string; id?: string; action?: string }>();
      const targetId = body.jobId ?? body.id;
      if (body.action === 'delete') {
        this.jobs = this.jobs.filter((j) => j.id !== targetId);
      } else {
        this.jobs = this.jobs.map((j) => {
          if (j.id !== targetId) return j;
          if (body.action === 'pause') {
            return { ...j, status: 'paused', phase: 'paused', lastSyncAt: '已手动暂停' };
          }
          return { ...j, status: 'transferring', phase: 'transferring', lastSyncAt: '正在同步增量变更…' };
        });
      }
      return jsonResponse({ ok: true });
    }
    if (p === '/api/directories' && req.method === 'GET') {
      const parent = req.searchParams.get('parent') ?? '';
      const dirs = parent
        ? this.nasDirectories.filter((d) => d === parent || d.startsWith(`${parent}/`))
        : this.nasDirectories;
      return jsonResponse({ ok: true, directories: dirs });
    }
    if (p === '/api/directories/mkdir' && req.method === 'POST') {
      const body = req.bodyJson<{ parentPath?: string; parent?: string; name?: unknown }>();
      const parent =
        String(
          body.parentPath || body.parent || '/nas/pool0/u10001/data/PCBackups',
        ).replace(/\/+$/, '') || '/nas/pool0/u10001/data/PCBackups';
      const validated = validateDemoCreateSubfolder(parent, body.name, this.nasDirectories);
      if (!validated.ok) return validated.response;
      const next = validated.nextPath;
      if (!this.nasDirectories.includes(next)) this.nasDirectories.push(next);
      return jsonResponse({ ok: true, path: next, directories: this.nasDirectories });
    }
    return errorResponse(`Unsupported pcbackup endpoint: ${req.method} ${p}`, 404);
  }
}
