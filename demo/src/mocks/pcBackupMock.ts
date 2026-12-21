import type {
  PcBackupCompanionReleaseInfo,
  PcBackupDeviceItem,
  PcBackupJobItem,
} from '../../../frontend/src/lib/pluginWorkbenches';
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

export class PcBackupMock implements DemoEndpointHandler {
  private devices: PcBackupDeviceItem[] = [];
  private jobs: PcBackupJobItem[] = [];
  private nasDirectories: string[] = [];
  private companionRelease!: PcBackupCompanionReleaseInfo;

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
      return jsonResponse({ ok: true, job });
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
