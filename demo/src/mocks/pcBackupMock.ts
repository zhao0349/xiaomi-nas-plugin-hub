import {
  formatPcBackupRetentionLabel,
  type PcBackupBrowseEntry,
  type PcBackupCompanionReleaseInfo,
  type PcBackupDeviceItem,
  type PcBackupFileVersionItem,
  type PcBackupJobItem,
  type PcBackupRetentionPolicy,
} from '../../../frontend/src/lib/pluginWorkbenches';
import {
  dispatchRoutes,
  errorResponse,
  handleDirectoryMkdir,
  jsonResponse,
  okResponse,
  type DemoEndpointHandler,
  type DemoRequestContext,
} from './types';

const SCHEDULE_LABELS: Record<string, string> = {
  manual: '仅手动触发增量同步',
  '15m': '每 15 分钟增量同步',
  '1h': '每 1 小时增量同步',
  '6h': '每 6 小时增量同步',
  '24h': '每 24 小时增量同步',
};

interface DemoFileRecord {
  relPath: string;
  current: { size: number; mtime: number; content: string } | null;
  versions: Array<PcBackupFileVersionItem & { content: string }>;
}

function parseRetention(raw: unknown): PcBackupRetentionPolicy {
  const obj = raw && typeof raw === 'object' ? (raw as Partial<PcBackupRetentionPolicy>) : {};
  const mode = obj.mode === 'count' || obj.mode === 'days' ? obj.mode : 'off';
  return { mode, maxVersions: Math.max(1, Number(obj.maxVersions) || 10), retentionDays: Math.max(1, Number(obj.retentionDays) || 30) };
}

export class PcBackupMock implements DemoEndpointHandler {
  private devices: PcBackupDeviceItem[] = [];
  private jobs: PcBackupJobItem[] = [];
  private nasDirectories: string[] = [];
  private companionRelease!: PcBackupCompanionReleaseInfo;
  private jobFiles: Record<string, DemoFileRecord[]> = {};

  constructor() {
    this.reset();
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
        deviceId: 'pc-studio-01', deviceName: 'Xiaomi-Book-Pro-16', clientVersion: '1.2.4', protocolVersion: 1,
        createdAt: nowSec - 86400 * 14, lastSeenAt: nowSec - 18, online: true, revoked: false,
        authorizedSources: [
          { sourceId: 'src-projects', displayName: 'StudioProjects', displayPath: 'D:\\Workspace\\StudioProjects', available: true, revoked: false },
          { sourceId: 'src-raw', displayName: '2026_RAW', displayPath: 'D:\\LightroomCatalog\\2026_RAW', available: true, revoked: false },
        ],
      },
      {
        deviceId: 'pc-desktop-02', deviceName: 'Render-Workstation', clientVersion: '1.2.4', protocolVersion: 1,
        createdAt: nowSec - 86400 * 30, lastSeenAt: nowSec - 7200, online: false, revoked: false,
        authorizedSources: [{ sourceId: 'src-cad', displayName: 'DesignAssets', displayPath: 'E:\\Archive\\DesignAssets', available: true, revoked: false }],
      },
    ];
    const p1: PcBackupRetentionPolicy = { mode: 'days', maxVersions: 10, retentionDays: 30 };
    const p2: PcBackupRetentionPolicy = { mode: 'count', maxVersions: 5, retentionDays: 30 };
    this.jobs = [
      {
        id: 'pcb-job-1', deviceId: 'pc-studio-01', sourceId: 'src-raw', sourceName: '2026_RAW', pcName: 'Xiaomi-Book-Pro-16',
        sourcePath: 'D:\\LightroomCatalog\\2026_RAW', nasTargetPath: '/nas/pool0/u10001/data/PCBackups/LightroomRAW',
        schedule: '1h', scheduleLabel: '每 1 小时增量对比', retentionPolicy: p1, retentionLabel: formatPcBackupRetentionLabel(p1),
        versionArchiveBytes: 1843200, versionArchiveBytesText: '1.76 MB', versionArchiveCount: 1,
        addedFiles: 128, modifiedFiles: 14, unchangedFiles: 2840, transferredBytesText: '18.6 GB / 27.4 GB',
        percent: 68, serverConfirmedCompleted: false, status: 'transferring', phase: 'transferring',
        localPaused: false, deviceRevoked: false, lastSyncAt: '正在传输 2026-12/DSC_4092.ARW · 42.8 MB/s',
      },
      {
        id: 'pcb-job-2', deviceId: 'pc-studio-01', sourceId: 'src-projects', sourceName: 'StudioProjects', pcName: 'Xiaomi-Book-Pro-16',
        sourcePath: 'D:\\Workspace\\StudioProjects', nasTargetPath: '/nas/pool0/u10001/data/PCBackups/Workstation',
        schedule: '6h', scheduleLabel: '每 6 小时', retentionPolicy: p2, retentionLabel: formatPcBackupRetentionLabel(p2),
        versionArchiveBytes: 44032, versionArchiveBytesText: '43.0 KB', versionArchiveCount: 3,
        addedFiles: 46, modifiedFiles: 19, unchangedFiles: 18355, transferredBytesText: '4.12 GB',
        percent: 100, serverConfirmedCompleted: true, status: 'completed', phase: 'completed',
        localPaused: false, deviceRevoked: false, lastSyncAt: '12 分钟前完成校验（共 18,420 个文件）',
      },
    ];
    this.jobFiles = {
      'pcb-job-1': [{
        relPath: '2026-12/DSC_4092.ARW',
        current: { size: 42800000, mtime: nowSec - 600, content: 'RAW-DEMO-V2' },
        versions: [{ versionId: 'v-raw-01', size: 1843200, sha256: 'a'.repeat(64), archivedAt: nowSec - 86400, reason: 'modified', generation: 1, available: true, content: 'RAW-DEMO-V1' }],
      }],
      'pcb-job-2': [
        {
          relPath: 'docs/architecture.md',
          current: { size: 24576, mtime: nowSec - 720, content: '# Architecture v3 (Current)\n' },
          versions: [
            { versionId: 'v-arch-02', size: 21504, sha256: 'b'.repeat(64), archivedAt: nowSec - 21600, reason: 'modified', generation: 4, available: true, content: '# Architecture v2\n' },
            { versionId: 'v-arch-01', size: 18432, sha256: 'c'.repeat(64), archivedAt: nowSec - 172800, reason: 'modified', generation: 3, available: true, content: '# Architecture v1\n' },
          ],
        },
        {
          relPath: 'docs/legacy-notes.txt', current: null,
          versions: [{ versionId: 'v-legacy-del', size: 4096, sha256: 'd'.repeat(64), archivedAt: nowSec - 86400, reason: 'deleted', generation: 4, available: true, content: 'Legacy notes before deletion\n' }],
        },
        { relPath: 'README.md', current: { size: 3072, mtime: nowSec - 1800, content: '# StudioProjects\n' }, versions: [] },
      ],
    };
    this.companionRelease = {
      available: true, version: '0.2.0', protocolVersion: 1, arch: 'win-x64', packaging: 'pyinstaller-onedir-zip',
      authenticodeSigned: false, signatureType: 'project-p256-detached',
      downloadUrl: 'https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/download/v1.1.0/xiaomi-pcbackup-companion-0.2.0-win-x64.zip',
      sha256: '1102c2900bb0774c91d35a636a021e19d52c5eca1e2e5c46548fcf2d98c1ecb0',
      filename: 'xiaomi-pcbackup-companion-0.2.0-win-x64.zip',
    };
  }

  private fullStatusPayload() {
    return {
      ok: true, poolReady: true, jobs: this.jobs, devices: this.devices,
      lanTlsCertSha256: '9d4e7f2b1c8a5e03b2f4d1a6c9e807124b5c6d7e8f9a0b1c2d3e4f5a6b7c8d9e',
      lanTlsPort: 18443, companionRelease: this.companionRelease, directories: this.nasDirectories,
    };
  }

  handle(req: DemoRequestContext): Response {
    return dispatchRoutes(req, {
      'GET /api/status': () => jsonResponse(this.fullStatusPayload()),
      'GET /api/jobs': () => {
        const mode = req.searchParams.get('mode') || 'full';
        if (mode === 'light') return okResponse({ jobs: this.jobs, devices: this.devices });
        if (mode !== 'full') return errorResponse('任务列表模式无效', 400, { errorCode: 'INVALID_MODE' });
        return jsonResponse(this.fullStatusPayload());
      },
      'POST /api/companion/pairings': () => {
        const b = req.bodyJson<{ nasUrl?: string; label?: string }>();
        const nasUrl = String(b.nasUrl || 'https://192.168.31.10:18443').trim();
        const pairingId = `pair-${Date.now()}`;
        const certSha256 = '9d4e7f2b1c8a5e03b2f4d1a6c9e807124b5c6d7e8f9a0b1c2d3e4f5a6b7c8d9e';
        const expiresAt = Math.floor(Date.now() / 1000) + 600;
        const pairingBundle = JSON.stringify({ v: 1, pairingId, nasUrl, certSha256, label: b.label || 'Windows-Demo', token: 'demo-one-time-pair-token' });
        return okResponse({ pairingId, nasUrl, certSha256, expiresAt, pairingBundle });
      },
      'POST /api/companion/devices/revoke': () => {
        const deviceId = req.bodyJson<{ deviceId?: string }>().deviceId;
        this.devices = this.devices.map((d) => (d.deviceId === deviceId ? { ...d, revoked: true, online: false } : d));
        this.jobs = this.jobs.map((j) => (j.deviceId === deviceId ? { ...j, deviceRevoked: true, status: 'paused', phase: 'paused' } : j));
        return okResponse();
      },
      'POST /api/jobs': () => {
        const b = req.bodyJson<Record<string, unknown>>();
        const dev = this.devices.find((d) => d.deviceId === b.deviceId) ?? this.devices[0];
        const src = dev?.authorizedSources.find((s) => s.sourceId === b.sourceId);
        const scheduleKey = String(b.schedule || '6h');
        const retentionPolicy = parseRetention(b.retentionPolicy);
        const job: PcBackupJobItem = {
          id: `pcb-job-${Date.now()}`, deviceId: dev?.deviceId ?? 'pc-studio-01',
          sourceId: src?.sourceId ?? 'src-projects', sourceName: src?.displayName ?? 'StudioProjects',
          pcName: dev?.deviceName ?? 'Xiaomi-Book-Pro-16', sourcePath: src?.displayPath ?? String(b.sourcePath || 'D:\\Workspace\\StudioProjects'),
          nasTargetPath: String(b.nasTargetPath || b.targetNasPath || '/nas/pool0/u10001/data/PCBackups').trim(),
          schedule: scheduleKey as NonNullable<PcBackupJobItem['schedule']>,
          scheduleLabel: SCHEDULE_LABELS[scheduleKey] ?? '每 6 小时增量同步',
          retentionPolicy, retentionLabel: formatPcBackupRetentionLabel(retentionPolicy),
          versionArchiveBytes: 0, versionArchiveBytesText: '0 B', versionArchiveCount: 0,
          addedFiles: 0, modifiedFiles: 0, unchangedFiles: 0, transferredBytesText: '0 B',
          percent: 0, serverConfirmedCompleted: false, status: 'transferring', phase: 'queued',
          localPaused: false, deviceRevoked: false, lastSyncAt: '已就绪 · 等待下次同步调度',
        };
        this.jobs.unshift(job);
        this.jobFiles[job.id] = [];
        return okResponse({ job });
      },
      'POST /api/jobs/retention': () => {
        const b = req.bodyJson<{ jobId?: string; retentionPolicy?: unknown }>();
        const job = this.jobs.find((j) => j.id === b.jobId);
        if (!job) return errorResponse('备份任务不存在', 404, { errorCode: 'JOB_NOT_FOUND' });
        const policy = parseRetention(b.retentionPolicy);
        const updated = { ...job, retentionPolicy: policy, retentionLabel: formatPcBackupRetentionLabel(policy) };
        this.jobs = this.jobs.map((j) => (j.id === job.id ? updated : j));
        return okResponse({ job: updated });
      },
      'GET /api/jobs/browse': () => {
        const jobId = (req.searchParams.get('jobId') ?? '').trim();
        const job = this.jobs.find((j) => j.id === jobId);
        if (!job) return errorResponse('备份任务不存在', 404, { errorCode: 'JOB_NOT_FOUND' });
        const relDir = (req.searchParams.get('path') ?? '').trim().replace(/^\/+|\/+$/g, '');
        const includeDeleted = ['1', 'true', 'yes'].includes((req.searchParams.get('includeDeleted') ?? '').toLowerCase());
        const prefix = relDir ? `${relDir}/` : '';
        const dirs = new Map<string, PcBackupBrowseEntry>();
        const files: PcBackupBrowseEntry[] = [];
        for (const rec of this.jobFiles[jobId] ?? []) {
          if ((prefix && !rec.relPath.startsWith(prefix)) || (!rec.current && !includeDeleted)) continue;
          const rest = prefix ? rec.relPath.slice(prefix.length) : rec.relPath;
          const slash = rest.indexOf('/');
          if (slash >= 0) {
            const name = rest.slice(0, slash);
            const relPath = prefix ? `${prefix}${name}` : name;
            if (!dirs.has(relPath)) dirs.set(relPath, { name, relPath, kind: 'dir', size: 0, mtime: rec.current?.mtime ?? 0, deleted: !rec.current, versionCount: 0, latestVersionId: null });
          } else {
            const latest = rec.versions[0];
            files.push({ name: rest, relPath: rec.relPath, kind: 'file', size: rec.current?.size ?? latest?.size ?? 0, mtime: rec.current?.mtime ?? latest?.archivedAt ?? 0, deleted: !rec.current, versionCount: rec.versions.length, latestVersionId: latest?.versionId ?? null });
          }
        }
        return okResponse({ jobId, path: relDir, nasTargetPath: job.nasTargetPath, entries: [...dirs.values(), ...files] });
      },
      'GET /api/jobs/versions': () => {
        const jobId = (req.searchParams.get('jobId') ?? '').trim();
        const relPath = (req.searchParams.get('relPath') ?? '').trim();
        const rec = (this.jobFiles[jobId] ?? []).find((f) => f.relPath === relPath);
        if (!rec) return errorResponse('未找到该文件或历史版本', 404, { errorCode: 'FILE_NOT_FOUND' });
        return okResponse({
          jobId, relPath,
          current: rec.current ? { exists: true, size: rec.current.size, mtime: rec.current.mtime, sha256: 'f'.repeat(64) } : { exists: false, size: 0, mtime: 0, sha256: '' },
          versions: rec.versions.map(({ content: _c, ...rest }) => rest),
        });
      },
      'GET /api/jobs/download': () => {
        const jobId = (req.searchParams.get('jobId') ?? '').trim();
        const relPath = (req.searchParams.get('relPath') ?? '').trim();
        const versionId = (req.searchParams.get('versionId') ?? '').trim();
        const rec = (this.jobFiles[jobId] ?? []).find((f) => f.relPath === relPath);
        const content = versionId ? rec?.versions.find((v) => v.versionId === versionId)?.content : rec?.current?.content;
        if (!content) return errorResponse('目标文件或版本不存在', 404, { errorCode: 'FILE_NOT_FOUND' });
        const filename = relPath.split('/').pop() || 'download.bin';
        return new Response(content, {
          status: 200,
          headers: { 'Content-Type': 'application/octet-stream', 'Content-Disposition': `attachment; filename="${encodeURIComponent(filename)}"`, 'X-Content-Type-Options': 'nosniff' },
        });
      },
      'POST /api/jobs/restore': () => {
        const b = req.bodyJson<{ jobId?: string; relPath?: string; versionId?: string; targetMode?: 'original' | 'custom'; targetDir?: string }>();
        const job = this.jobs.find((j) => j.id === b.jobId);
        const rec = job ? (this.jobFiles[job.id] ?? []).find((f) => f.relPath === b.relPath) : undefined;
        if (!job || !rec) return errorResponse('未找到要恢复的任务或文件', 404, { errorCode: 'FILE_NOT_FOUND' });
        const ver = b.versionId ? rec.versions.find((v) => v.versionId === b.versionId) : null;
        const content = ver ? ver.content : rec.current?.content;
        if (content === undefined) return errorResponse('目标版本不存在', 404, { errorCode: 'VERSION_NOT_FOUND' });
        const targetMode = b.targetMode === 'custom' ? 'custom' : 'original';
        const restoredSize = ver ? ver.size : rec.current?.size ?? 0;
        const restoredPath = targetMode === 'custom'
          ? `${String(b.targetDir || '/nas/pool0/u10001/data/Restored').replace(/\/+$/, '')}/${rec.relPath.split('/').pop()}`
          : `${job.nasTargetPath.replace(/\/+$/, '')}/${rec.relPath}`;
        if (targetMode === 'original') rec.current = { size: restoredSize, mtime: Math.floor(Date.now() / 1000), content };
        return okResponse({ restoredPath, relPath: rec.relPath, restoredSize, versionId: b.versionId ?? null, targetMode, job });
      },
      'POST /api/jobs/action': () => {
        const b = req.bodyJson<{ jobId?: string; id?: string; action?: string }>();
        const id = b.jobId ?? b.id;
        if (b.action === 'delete') this.jobs = this.jobs.filter((j) => j.id !== id);
        else {
          this.jobs = this.jobs.map((j) => (j.id !== id ? j : b.action === 'pause'
            ? { ...j, status: 'paused', phase: 'paused', lastSyncAt: '已手动暂停' }
            : { ...j, status: 'transferring', phase: 'transferring', lastSyncAt: '正在同步增量变更…' }));
        }
        return okResponse();
      },
      'GET /api/directories': () => {
        const parent = req.searchParams.get('parent') ?? '';
        return okResponse({ directories: parent ? this.nasDirectories.filter((d) => d === parent || d.startsWith(`${parent}/`)) : this.nasDirectories });
      },
      'POST /api/directories/mkdir': () => handleDirectoryMkdir(req, this.nasDirectories, '/nas/pool0/u10001/data/PCBackups'),
    }, 'pcbackup') as Response;
  }
}
