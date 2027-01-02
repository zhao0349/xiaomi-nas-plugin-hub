import {
  inferDownloadTaskName,
  normalizeDownloadSpeedSchedule,
  resolveDownloadDeleteModalModel,
  type DownloadSpeedSchedule,
  type DownloadTaskItem,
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

export class DownloadMock implements DemoEndpointHandler {
  private readonly providerId: 'qbittorrent' | 'motrix';
  private tasks: DownloadTaskItem[] = [];
  private directories: string[] = [];
  private downloadLimitMib = 80;
  private uploadLimitMib = 20;
  private speedSchedule!: DownloadSpeedSchedule;
  private running = true;
  private exists = true;
  private bridgeNatActive = true;
  private opSeq = 0;
  private readonly onNotify?: (payload: Record<string, unknown>) => void;

  constructor(providerId: 'qbittorrent' | 'motrix', onNotify?: (payload: Record<string, unknown>) => void) {
    this.providerId = providerId;
    this.onNotify = onNotify;
    this.reset();
  }

  reset(): void {
    const isQb = this.providerId === 'qbittorrent';
    this.downloadLimitMib = isQb ? 80 : 120;
    this.uploadLimitMib = isQb ? 20 : 30;
    this.speedSchedule = normalizeDownloadSpeedSchedule(null, this.downloadLimitMib, this.uploadLimitMib);
    this.running = true;
    this.exists = true;
    this.bridgeNatActive = true;
    this.directories = ['/nas/pool0/u10001/data/Downloads', '/nas/pool0/u10001/data/Downloads/ISOs', '/nas/pool0/u10001/data/Media/Movies'];
    this.tasks = isQb
      ? [
          { id: 'qb-task-1', name: 'Ubuntu 24.04.2 LTS ARM64 Server', sourceUri: 'magnet:?xt=urn:btih:demo-ubuntu-2404-arm64', sizeText: '2.64 GiB', downloadedSizeText: '2.43 GiB', downloadSpeedText: '38.4 MiB/s', uploadSpeedText: '6.2 MiB/s', etaText: '剩余 6 秒', percent: 92, serverConfirmedCompleted: false, status: 'transferring', category: 'downloading', savePath: '/nas/pool0/u10001/data/Downloads/ISOs', peersText: '28 个连接节点' },
          { id: 'qb-task-2', name: 'Blender Open Movie 4K HDR Collection', sourceUri: 'magnet:?xt=urn:btih:demo-blender-open-movie', sizeText: '14.8 GiB', downloadedSizeText: '14.8 GiB', downloadSpeedText: '0 B/s', uploadSpeedText: '11.8 MiB/s', etaText: '做种分享中', percent: 100, serverConfirmedCompleted: true, status: 'completed', category: 'completed', savePath: '/nas/pool0/u10001/data/Media/Movies', peersText: '14 个连接节点' },
          { id: 'qb-task-3', name: 'Debian 12 Bookworm Netinst ARM64', sourceUri: 'https://cdimage.debian.org/debian-cd/current/arm64/iso-cd/debian-12-arm64.iso', sizeText: '648 MiB', downloadedSizeText: '312 MiB', downloadSpeedText: '0 B/s', uploadSpeedText: '0 B/s', etaText: '已暂停', percent: 48, serverConfirmedCompleted: false, status: 'paused', category: 'downloading', savePath: '/nas/pool0/u10001/data/Downloads/ISOs', peersText: '0 个连接节点' },
        ]
      : [
          { id: 'mx-task-1', name: 'llama-cpp-b4810-ubuntu-arm64.tar.gz', sourceUri: 'https://github.com/ggml-org/llama.cpp/releases/download/b4810/llama-b4810-arm64.tar.gz', sizeText: '648 MiB', downloadedSizeText: '622 MiB', downloadSpeedText: '52.6 MiB/s', uploadSpeedText: '0 B/s', etaText: '剩余 1 秒', percent: 96, serverConfirmedCompleted: false, status: 'transferring', category: 'downloading', savePath: '/nas/pool0/u10001/data/Downloads', peersText: '16 线程直连' },
          { id: 'mx-task-2', name: 'FFmpeg-6.1-aarch64-static.tar.xz', sourceUri: 'https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-arm64-static.tar.xz', sizeText: '46.2 MiB', downloadedSizeText: '46.2 MiB', downloadSpeedText: '0 B/s', uploadSpeedText: '0 B/s', etaText: '校验完成', percent: 100, serverConfirmedCompleted: true, status: 'completed', category: 'completed', savePath: '/nas/pool0/u10001/data/Downloads', peersText: '已完成' },
        ];
  }

  private makeTask(id: string, name: string, sourceUri: string, savePath?: string): DownloadTaskItem {
    return {
      id, name, sourceUri, sizeText: '1.20 GiB', downloadedSizeText: '120 MiB',
      downloadSpeedText: '24.5 MiB/s', uploadSpeedText: '1.2 MiB/s', etaText: '剩余 44 秒',
      percent: 10, serverConfirmedCompleted: false, status: 'transferring', category: 'downloading',
      savePath: String(savePath || this.directories[0]), peersText: '8 个节点',
    };
  }

  private engineStatusPayload() {
    const isQb = this.providerId === 'qbittorrent';
    const defaultImage = isQb ? 'lscr.io/linuxserver/qbittorrent:5.2.3_v2.0.14-ls474' : 'ghcr.io/agalwood/motrix-server:2.0.0-beta.40';
    return {
      ok: true, providerId: this.providerId, dockerReady: true, dockerVersion: '24.0.9',
      managedEngine: {
        providerId: this.providerId, containerName: `xiaomi-hub-${this.providerId}`, defaultImage, recommendedImages: [defaultImage],
        loopbackBind: isQb ? '127.0.0.1:18088:18088' : '127.0.0.1:16800:16800', port: isQb ? 18088 : 16800,
        memoryLimit: isQb ? '512m' : '384m', pidsLimit: isQb ? '256' : '192', readOnlyRootFs: false,
        configDir: `/data/plugin/${this.providerId}/engine-config`, dataMountLogical: '/nas/pool0/u10001/data/Downloads',
        exists: this.exists, running: this.running, status: !this.exists ? 'not_installed' : this.running ? 'running' : 'exited',
        image: defaultImage, ownershipVerified: true, canStart: this.exists && !this.running, canStop: this.exists && this.running,
        canUninstall: this.exists, metadataPresent: true,
        idleIoHardening: { profileVersion: 'v1', applied: this.exists, needsRedeploy: false, configSynced: this.exists, containerHardened: this.exists, summary: '已启用闲置降唤醒配置' },
      },
      diskSpace: { probePath: '/data', freeBytes: 24 * 1024 ** 3, totalBytes: 40 * 1024 ** 3, freeMiB: 24576, minRequiredMiB: 768, sufficient: true, available: true },
      bridgeNat: { daemonIptablesFalse: true, ipForwardEnabled: true, docker0Cidr: '172.17.0.0/16', masqueradeRuleActive: this.bridgeNatActive, forwardPolicy: 'ACCEPT', persistedEnabled: this.bridgeNatActive, natNeeded: true, stateFilePath: '/data/plugin/xiaomi-docker-bridge-nat.json' },
      operations: [],
    };
  }

  private speedPayload() {
    const mode = this.speedSchedule.enabled ? 'alternative' : 'default';
    const dl = this.speedSchedule.enabled ? this.speedSchedule.altDownloadLimitMib : this.downloadLimitMib;
    const ul = this.speedSchedule.enabled ? this.speedSchedule.altUploadLimitMib : this.uploadLimitMib;
    const limits = { downloadLimitMib: dl, uploadLimitMib: ul };
    return {
      speedSchedule: this.speedSchedule, activeSpeedMode: mode, effectiveSpeedLimits: limits,
      scheduledSpeedMode: mode, scheduledSpeedLimits: limits, speedScheduleSyncStatus: 'synced', speedScheduleError: null,
    };
  }

  handle(req: DemoRequestContext): Response {
    return dispatchRoutes(req, {
      'GET /api/status': () => okResponse({
        providerId: this.providerId, poolReady: true,
        speedLimits: { downloadLimitMib: this.downloadLimitMib, uploadLimitMib: this.uploadLimitMib },
        ...this.speedPayload(), tasks: this.tasks, orphanTasks: [], directories: this.directories, operations: [],
      }),
      'GET /api/engine/status': () => jsonResponse(this.engineStatusPayload()),
      'GET /api/engine/operations': () => okResponse({ operations: [] }),
      'POST /api/engine/deploy': () => {
        this.exists = true;
        this.running = true;
        const label = this.providerId === 'qbittorrent' ? 'qBittorrent' : 'Motrix';
        this.onNotify?.({
          id: `${this.providerId}:op:demo-${Date.now()}-${++this.opSeq}`, ownerPluginId: this.providerId, ownerLabel: label,
          title: `部署受管 ${label} 引擎`, status: 'succeeded', stage: '已完成', progressMode: 'determinate', percent: 100,
          detail: `受管 ${label} 下载引擎容器已部署并启动`, testId: 'download-engine-operation-card',
        });
        return okResponse({ accepted: false, engineStatus: this.engineStatusPayload() });
      },
      'POST /api/engine/action': () => {
        if (this.exists) this.running = req.bodyJson<{ action?: string }>().action !== 'stop';
        return okResponse({ engineStatus: this.engineStatusPayload() });
      },
      'POST /api/engine/uninstall': () => {
        this.exists = false; this.running = false;
        return okResponse({ engineStatus: this.engineStatusPayload() });
      },
      'POST /api/engine/bridge-nat': () => {
        this.bridgeNatActive = Boolean(req.bodyJson<{ enabled?: boolean }>().enabled);
        return okResponse();
      },
      'GET /api/directories': () => okResponse({ directories: this.directories }),
      'POST /api/directories/mkdir': () => handleDirectoryMkdir(req, this.directories, '/nas/pool0/u10001/data/Downloads'),
      'POST /api/limits': () => {
        const b = req.bodyJson<{ downloadLimitMib?: number; uploadLimitMib?: number }>();
        if (typeof b.downloadLimitMib === 'number') this.downloadLimitMib = b.downloadLimitMib;
        if (typeof b.uploadLimitMib === 'number') this.uploadLimitMib = b.uploadLimitMib;
        return okResponse({ speedLimits: { downloadLimitMib: this.downloadLimitMib, uploadLimitMib: this.uploadLimitMib } });
      },
      'POST /api/limits/schedule': () => {
        const b = req.bodyJson<Record<string, unknown>>();
        if (typeof b.enabled !== 'boolean') return errorResponse('enabled must be a boolean', 400);
        this.speedSchedule = normalizeDownloadSpeedSchedule(b, this.downloadLimitMib, this.uploadLimitMib);
        return okResponse(this.speedPayload());
      },
      'POST /api/tasks': () => {
        const b = req.bodyJson<{ sourceUri?: string; uri?: string; url?: string; name?: string; savePath?: string }>();
        const uri = String(b.sourceUri || b.uri || b.url || 'https://example.org/sample.iso');
        const task = this.makeTask(`${this.providerId}-task-${Date.now()}`, String(b.name || inferDownloadTaskName(uri, this.tasks.length + 1)), uri, b.savePath);
        this.tasks.unshift(task);
        return okResponse({ task });
      },
      'POST /api/tasks/batch': () => {
        const b = req.bodyJson<{ sourceUris?: unknown; savePath?: string }>();
        if (!Array.isArray(b.sourceUris) || !b.sourceUris.length) return errorResponse('sourceUris must contain 1..50 entries', 400);
        const created: DownloadTaskItem[] = [];
        const results = b.sourceUris.map((raw, idx) => {
          const uri = typeof raw === 'string' ? raw.trim() : '';
          if (!uri) return { index: idx, sourceUri: '', ok: false, error: '下载链接不能为空', errorCode: 'INVALID_DOWNLOAD_URI' };
          const task = this.makeTask(`${this.providerId}-task-${Date.now()}-${idx}`, inferDownloadTaskName(uri, this.tasks.length + idx + 1), uri, b.savePath);
          this.tasks.unshift(task);
          created.push(task);
          return { index: idx, sourceUri: uri, ok: true, task };
        });
        return okResponse({ createdCount: created.length, failedCount: results.length - created.length, tasks: created, results });
      },
      'POST /api/tasks/torrent': () => {
        const b = req.bodyJson<{ torrents?: unknown; savePath?: string }>();
        if (!Array.isArray(b.torrents) || !b.torrents.length) return errorResponse('torrents must contain 1..50 entries', 400);
        const created: DownloadTaskItem[] = [];
        const results = b.torrents.map((raw, idx) => {
          const entry = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {};
          const filename = typeof entry.filename === 'string' ? entry.filename.trim() : `upload-${idx + 1}.torrent`;
          if (typeof entry.contentBase64 !== 'string' || !entry.contentBase64.trim()) {
            return { index: idx, filename, ok: false, error: '缺少种子文件内容', errorCode: 'INVALID_TORRENT_FILE' };
          }
          const task = this.makeTask(`${this.providerId}-torrent-${Date.now()}-${idx}`, filename.replace(/\.torrent$/i, '') || `torrent-${idx + 1}`, '', b.savePath);
          this.tasks.unshift(task);
          created.push(task);
          return { index: idx, filename, ok: true, task };
        });
        return okResponse({ createdCount: created.length, failedCount: results.length - created.length, tasks: created, results });
      },
      'POST /api/tasks/bulk-action': () => {
        const b = req.bodyJson<{ taskIds?: unknown; action?: string }>();
        if ((b.action !== 'pause' && b.action !== 'resume') || !Array.isArray(b.taskIds) || !b.taskIds.length) {
          return errorResponse('invalid bulk action request', 400);
        }
        const updated: DownloadTaskItem[] = [];
        const results = b.taskIds.map((rawId) => {
          const tid = String(rawId || '');
          const found = this.tasks.find((t) => t.id === tid);
          if (!found) return { taskId: tid, ok: false, error: '下载任务不存在', errorCode: 'TASK_NOT_FOUND' };
          const next: DownloadTaskItem = b.action === 'pause'
            ? { ...found, status: 'paused', category: 'stopped', downloadSpeedText: '0 B/s', etaText: '已暂停' }
            : { ...found, status: 'transferring', category: 'downloading', downloadSpeedText: '31.2 MiB/s', etaText: '下载恢复中' };
          this.tasks = this.tasks.map((t) => (t.id === tid ? next : t));
          updated.push(next);
          return { taskId: tid, ok: true, task: next };
        });
        return okResponse({ action: b.action, succeededCount: updated.length, failedCount: results.length - updated.length, tasks: updated, results });
      },
      'POST /api/tasks/action': () => {
        const b = req.bodyJson<{ taskId?: string; id?: string; action?: string; deleteWithFiles?: unknown; expectedCompleted?: boolean }>();
        const tid = b.taskId ?? b.id;
        if (b.deleteWithFiles !== undefined && typeof b.deleteWithFiles !== 'boolean') {
          return errorResponse('deleteWithFiles must be a boolean', 400);
        }
        if (b.action === 'delete') {
          const task = this.tasks.find(t => t.id === tid);
          if (!task) return errorResponse('下载任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
          if (b.deleteWithFiles && resolveDownloadDeleteModalModel(task).isCompleted !== (b.expectedCompleted ?? false)) {
            return errorResponse('下载状态已变化，请重新打开删除确认', 409, { errorCode: 'DELETE_SCOPE_CHANGED' });
          }
          this.tasks = this.tasks.filter(t => t !== task);
          return okResponse({ deletedTaskId: tid, ...(b.deleteWithFiles && tid === 'qb-task-3' ? { unverifiedFilesKept: 1 } : {}) });
        }
        let updated: DownloadTaskItem | undefined;
        this.tasks = this.tasks.map((t) => {
          if (t.id !== tid) return t;
          if (b.action === 'pause') return (updated = { ...t, status: 'paused', downloadSpeedText: '0 B/s', etaText: '已暂停' });
          if (b.action === 'resume') return (updated = { ...t, status: 'transferring', downloadSpeedText: '31.2 MiB/s', etaText: '下载恢复中' });
          return t;
        });
        return okResponse(updated ? { task: updated } : undefined);
      },
      'POST /api/tasks/orphans/clear': () => {
        const { deleteTempFiles } = req.bodyJson<{ deleteTempFiles?: unknown }>();
        if (deleteTempFiles !== undefined && typeof deleteTempFiles !== 'boolean') return errorResponse('deleteTempFiles must be a boolean');
        return okResponse({ clearedCount: 0, cleanedFilesCount: 0, tempCleanupSkipped: false, orphanTasks: [] });
      },
    }, this.providerId) as Response;
  }
}
