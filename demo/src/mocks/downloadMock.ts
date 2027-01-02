import {
  inferDownloadTaskName,
  type DownloadTaskItem,
} from '../../../frontend/src/workbenches/download/model';
import {
  normalizeDownloadSpeedSchedule,
  type DownloadSpeedMode,
  type DownloadSpeedSchedule,
} from '../../../frontend/src/workbenches/download/speedScheduleModel';
import {
  errorResponse,
  jsonResponse,
  validateDemoCreateSubfolder,
  type DemoEndpointHandler,
  type DemoRequestContext,
} from './types';

export class DownloadMock implements DemoEndpointHandler {
  private readonly providerId: 'qbittorrent' | 'motrix';
  private tasks: DownloadTaskItem[] = [];
  private directories: string[] = [];
  private downloadLimitMib = 80;
  private uploadLimitMib = 20;
  private speedSchedule: DownloadSpeedSchedule = {
    enabled: false,
    altDownloadLimitMib: 40,
    altUploadLimitMib: 10,
    windows: [],
  };
  private running = true;
  private exists = true;
  private bridgeNatActive = true;
  private opSeq = 0;
  private readonly onNotify?: (payload: Record<string, unknown>) => void;

  constructor(
    providerId: 'qbittorrent' | 'motrix',
    onNotify?: (payload: Record<string, unknown>) => void,
  ) {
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
    this.directories = [
      '/nas/pool0/u10001/data/Downloads',
      '/nas/pool0/u10001/data/Downloads/ISOs',
      '/nas/pool0/u10001/data/Media/Movies',
    ];
    this.tasks = isQb
      ? [
          {
            id: 'qb-task-1',
            name: 'Ubuntu 24.04.2 LTS ARM64 Server',
            sourceUri: 'magnet:?xt=urn:btih:demo-ubuntu-2404-arm64',
            sizeText: '2.64 GiB',
            downloadedSizeText: '2.43 GiB',
            downloadSpeedText: '38.4 MiB/s',
            uploadSpeedText: '6.2 MiB/s',
            etaText: '剩余 6 秒',
            percent: 92,
            serverConfirmedCompleted: false,
            status: 'transferring',
            category: 'downloading',
            savePath: '/nas/pool0/u10001/data/Downloads/ISOs',
            peersText: '28 个连接节点',
          },
          {
            id: 'qb-task-2',
            name: 'Blender Open Movie 4K HDR Collection',
            sourceUri: 'magnet:?xt=urn:btih:demo-blender-open-movie',
            sizeText: '14.8 GiB',
            downloadedSizeText: '14.8 GiB',
            downloadSpeedText: '0 B/s',
            uploadSpeedText: '11.8 MiB/s',
            etaText: '做种分享中',
            percent: 100,
            serverConfirmedCompleted: true,
            status: 'completed',
            category: 'completed',
            savePath: '/nas/pool0/u10001/data/Media/Movies',
            peersText: '14 个连接节点',
          },
          {
            id: 'qb-task-3',
            name: 'Debian 12 Bookworm Netinst ARM64',
            sourceUri: 'https://cdimage.debian.org/debian-cd/current/arm64/iso-cd/debian-12-arm64.iso',
            sizeText: '648 MiB',
            downloadedSizeText: '312 MiB',
            downloadSpeedText: '0 B/s',
            uploadSpeedText: '0 B/s',
            etaText: '已暂停',
            percent: 48,
            serverConfirmedCompleted: false,
            status: 'paused',
            category: 'downloading',
            savePath: '/nas/pool0/u10001/data/Downloads/ISOs',
            peersText: '0 个连接节点',
          },
        ]
      : [
          {
            id: 'mx-task-1',
            name: 'llama-cpp-b4810-ubuntu-arm64.tar.gz',
            sourceUri: 'https://github.com/ggml-org/llama.cpp/releases/download/b4810/llama-b4810-arm64.tar.gz',
            sizeText: '648 MiB',
            downloadedSizeText: '622 MiB',
            downloadSpeedText: '52.6 MiB/s',
            uploadSpeedText: '0 B/s',
            etaText: '剩余 1 秒',
            percent: 96,
            serverConfirmedCompleted: false,
            status: 'transferring',
            category: 'downloading',
            savePath: '/nas/pool0/u10001/data/Downloads',
            peersText: '16 线程直连',
          },
          {
            id: 'mx-task-2',
            name: 'FFmpeg-6.1-aarch64-static.tar.xz',
            sourceUri: 'https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-arm64-static.tar.xz',
            sizeText: '46.2 MiB',
            downloadedSizeText: '46.2 MiB',
            downloadSpeedText: '0 B/s',
            uploadSpeedText: '0 B/s',
            etaText: '校验完成',
            percent: 100,
            serverConfirmedCompleted: true,
            status: 'completed',
            category: 'completed',
            savePath: '/nas/pool0/u10001/data/Downloads',
            peersText: '已完成',
          },
        ];
  }

  private engineStatusPayload() {
    const isQb = this.providerId === 'qbittorrent';
    const defaultImage = isQb
      ? 'lscr.io/linuxserver/qbittorrent:5.2.3_v2.0.14-ls474'
      : 'ghcr.io/agalwood/motrix-server:2.0.0-beta.40';
    return {
      ok: true,
      providerId: this.providerId,
      dockerReady: true,
      dockerVersion: '24.0.9',
      managedEngine: {
        providerId: this.providerId,
        containerName: `xiaomi-hub-${this.providerId}`,
        defaultImage,
        recommendedImages: [defaultImage],
        loopbackBind: isQb ? '127.0.0.1:18088:18088' : '127.0.0.1:16800:16800',
        port: isQb ? 18088 : 16800,
        memoryLimit: isQb ? '512m' : '384m',
        pidsLimit: isQb ? '256' : '192',
        readOnlyRootFs: false,
        configDir: `/data/plugin/${this.providerId}/engine-config`,
        dataMountLogical: '/nas/pool0/u10001/data/Downloads',
        exists: this.exists,
        running: this.running,
        status: !this.exists ? 'not_installed' : this.running ? 'running' : 'exited',
        image: defaultImage,
        ownershipVerified: true,
        canStart: this.exists && !this.running,
        canStop: this.exists && this.running,
        canUninstall: this.exists,
        metadataPresent: true,
        idleIoHardening: {
          profileVersion: 'v1',
          applied: this.exists,
          needsRedeploy: false,
          configSynced: this.exists,
          containerHardened: this.exists,
          summary: isQb
            ? '已启用闲置降唤醒（空 tmpfs 默认路径 + 关闭统计周期写盘）'
            : '已启用闲置减写盘（aria2 会话保存间隔 3600 秒，保留任务切换与停机刷盘）',
        },
      },
      diskSpace: {
        probePath: '/data',
        freeBytes: 24 * 1024 * 1024 * 1024,
        totalBytes: 40 * 1024 * 1024 * 1024,
        freeMiB: 24576,
        minRequiredMiB: 768,
        sufficient: true,
        available: true,
      },
      bridgeNat: {
        daemonIptablesFalse: true,
        ipForwardEnabled: true,
        docker0Cidr: '172.17.0.0/16',
        masqueradeRuleActive: this.bridgeNatActive,
        forwardPolicy: 'ACCEPT',
        persistedEnabled: this.bridgeNatActive,
        natNeeded: true,
        stateFilePath: '/data/plugin/xiaomi-docker-bridge-nat.json',
      },
      operations: [],
    };
  }

  private evaluateActiveSpeedMode(): { mode: DownloadSpeedMode; dl: number; ul: number } {
    if (!this.speedSchedule.enabled) {
      return { mode: 'default', dl: this.downloadLimitMib, ul: this.uploadLimitMib };
    }
    const now = new Date();
    const wday = (now.getDay() + 6) % 7; // Mon=0..Sun=6
    const hour = now.getHours();
    const matched = this.speedSchedule.windows.some(
      (w) => w.day === wday && w.startHour <= hour && hour < w.endHour,
    );
    if (matched) {
      return {
        mode: 'alternative',
        dl: this.speedSchedule.altDownloadLimitMib,
        ul: this.speedSchedule.altUploadLimitMib,
      };
    }
    return { mode: 'default', dl: this.downloadLimitMib, ul: this.uploadLimitMib };
  }

  handle(req: DemoRequestContext): Response {
    const p = req.path;
    if (p === '/api/status' && req.method === 'GET') {
      const eff = this.evaluateActiveSpeedMode();
      return jsonResponse({
        ok: true,
        providerId: this.providerId,
        poolReady: true,
        speedLimits: {
          downloadLimitMib: this.downloadLimitMib,
          uploadLimitMib: this.uploadLimitMib,
        },
        speedSchedule: this.speedSchedule,
        activeSpeedMode: eff.mode,
        effectiveSpeedLimits: {
          downloadLimitMib: eff.dl,
          uploadLimitMib: eff.ul,
        },
        scheduledSpeedMode: eff.mode,
        scheduledSpeedLimits: {
          downloadLimitMib: eff.dl,
          uploadLimitMib: eff.ul,
        },
        speedScheduleSyncStatus: 'synced',
        speedScheduleError: null,
        tasks: this.tasks,
        orphanTasks: [],
        directories: this.directories,
        operations: [],
      });
    }
    if (p === '/api/engine/status' && req.method === 'GET') {
      return jsonResponse(this.engineStatusPayload());
    }
    if (p === '/api/engine/operations' && req.method === 'GET') {
      return jsonResponse({ ok: true, operations: [] });
    }
    if (p === '/api/engine/deploy' && req.method === 'POST') {
      this.exists = true;
      this.running = true;
      const engineLabel = this.providerId === 'qbittorrent' ? 'qBittorrent' : 'Motrix';
      const opId = `demo-dl-op-${Date.now()}-${++this.opSeq}`;
      this.onNotify?.({
        id: `${this.providerId}:op:${opId}`,
        ownerPluginId: this.providerId,
        ownerLabel: engineLabel,
        title: `部署受管 ${engineLabel} 引擎`,
        status: 'succeeded',
        stage: '已完成',
        progressMode: 'determinate',
        percent: 100,
        detail: `受管 ${engineLabel} 下载引擎容器已部署并启动`,
        testId: 'download-engine-operation-card',
      });
      return jsonResponse({ ok: true, accepted: false, engineStatus: this.engineStatusPayload() });
    }
    if (p === '/api/engine/action' && req.method === 'POST') {
      const body = req.bodyJson<{ action?: 'start' | 'stop' }>();
      if (this.exists) {
        this.running = body.action !== 'stop';
      }
      return jsonResponse({ ok: true, engineStatus: this.engineStatusPayload() });
    }
    if (p === '/api/engine/uninstall' && req.method === 'POST') {
      this.exists = false;
      this.running = false;
      return jsonResponse({ ok: true, engineStatus: this.engineStatusPayload() });
    }
    if (p === '/api/engine/bridge-nat' && req.method === 'POST') {
      const body = req.bodyJson<{ enabled?: boolean }>();
      this.bridgeNatActive = Boolean(body.enabled);
      return jsonResponse({ ok: true });
    }
    if (p === '/api/directories' && req.method === 'GET') {
      return jsonResponse({ ok: true, directories: this.directories });
    }
    if (p === '/api/directories/mkdir' && req.method === 'POST') {
      const body = req.bodyJson<{ parentPath?: string; parent?: string; name?: unknown }>();
      const parent =
        String(
          body.parentPath || body.parent || '/nas/pool0/u10001/data/Downloads',
        ).replace(/\/+$/, '') || '/nas/pool0/u10001/data/Downloads';
      const validated = validateDemoCreateSubfolder(parent, body.name, this.directories);
      if (!validated.ok) return validated.response;
      const next = validated.nextPath;
      if (!this.directories.includes(next)) this.directories.push(next);
      return jsonResponse({ ok: true, path: next, directories: this.directories });
    }
    if (p === '/api/limits' && req.method === 'POST') {
      const body = req.bodyJson<{ downloadLimitMib?: number; uploadLimitMib?: number }>();
      if (typeof body.downloadLimitMib === 'number') this.downloadLimitMib = body.downloadLimitMib;
      if (typeof body.uploadLimitMib === 'number') this.uploadLimitMib = body.uploadLimitMib;
      return jsonResponse({
        ok: true,
        speedLimits: {
          downloadLimitMib: this.downloadLimitMib,
          uploadLimitMib: this.uploadLimitMib,
        },
      });
    }
    if (p === '/api/limits/schedule' && req.method === 'POST') {
      const body = req.bodyJson<{
        enabled?: unknown;
        altDownloadLimitMib?: unknown;
        altUploadLimitMib?: unknown;
        windows?: unknown;
      }>();
      if (typeof body.enabled !== 'boolean') {
        return errorResponse('enabled must be a boolean', 400);
      }
      this.speedSchedule = normalizeDownloadSpeedSchedule(body, this.downloadLimitMib, this.uploadLimitMib);
      const eff = this.evaluateActiveSpeedMode();
      return jsonResponse({
        ok: true,
        speedSchedule: this.speedSchedule,
        activeSpeedMode: eff.mode,
        effectiveSpeedLimits: {
          downloadLimitMib: eff.dl,
          uploadLimitMib: eff.ul,
        },
        scheduledSpeedMode: eff.mode,
        scheduledSpeedLimits: {
          downloadLimitMib: eff.dl,
          uploadLimitMib: eff.ul,
        },
        speedScheduleSyncStatus: 'synced',
        speedScheduleError: null,
      });
    }
    if (p === '/api/tasks/batch' && req.method === 'POST') {
      const body = req.bodyJson<{ sourceUris?: unknown; savePath?: string }>();
      if (!Array.isArray(body.sourceUris) || body.sourceUris.length === 0 || body.sourceUris.length > 50) {
        return errorResponse('sourceUris must contain 1..50 entries', 400);
      }
      const created: DownloadTaskItem[] = [];
      const results = body.sourceUris.map((raw, idx) => {
        const uri = typeof raw === 'string' ? raw.trim() : '';
        if (!uri) {
          return { index: idx, sourceUri: '', ok: false, error: '下载链接不能为空', errorCode: 'INVALID_DOWNLOAD_URI' };
        }
        const task: DownloadTaskItem = {
          id: `${this.providerId}-task-${Date.now()}-${idx}`,
          name: inferDownloadTaskName(uri, this.tasks.length + idx + 1),
          sourceUri: uri,
          sizeText: '1.20 GiB',
          downloadedSizeText: '120 MiB',
          downloadSpeedText: '24.5 MiB/s',
          uploadSpeedText: '1.2 MiB/s',
          etaText: '剩余 44 秒',
          percent: 10,
          serverConfirmedCompleted: false,
          status: 'transferring',
          category: 'downloading',
          savePath: String(body.savePath || this.directories[0]),
          peersText: '8 个节点',
        };
        this.tasks.unshift(task);
        created.push(task);
        return { index: idx, sourceUri: uri, ok: true, task };
      });
      return jsonResponse({
        ok: true,
        createdCount: created.length,
        failedCount: results.length - created.length,
        tasks: created,
        results,
      });
    }
    if (p === '/api/tasks/torrent' && req.method === 'POST') {
      const body = req.bodyJson<{ torrents?: unknown; savePath?: string }>();
      if (!Array.isArray(body.torrents) || body.torrents.length === 0 || body.torrents.length > 50) {
        return errorResponse('torrents must contain 1..50 entries', 400);
      }
      const created: DownloadTaskItem[] = [];
      const results = body.torrents.map((raw, idx) => {
        const entry = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {};
        const filename = typeof entry.filename === 'string' ? entry.filename.trim() : `upload-${idx + 1}.torrent`;
        const b64 = typeof entry.contentBase64 === 'string' ? entry.contentBase64.trim() : '';
        if (!b64) {
          return { index: idx, filename, ok: false, error: '缺少种子文件内容', errorCode: 'INVALID_TORRENT_FILE' };
        }
        const task: DownloadTaskItem = {
          id: `${this.providerId}-torrent-${Date.now()}-${idx}`,
          name: filename.replace(/\.torrent$/i, '') || `torrent-${idx + 1}`,
          sourceUri: '',
          sizeText: '820 MiB',
          downloadedSizeText: '0 B',
          downloadSpeedText: '18.2 MiB/s',
          uploadSpeedText: '0.8 MiB/s',
          etaText: '种子文件已提交 · 正在连接节点',
          percent: 5,
          serverConfirmedCompleted: false,
          status: 'transferring',
          category: 'downloading',
          savePath: String(body.savePath || this.directories[0]),
          peersText: '6 个节点',
        };
        this.tasks.unshift(task);
        created.push(task);
        return { index: idx, filename, ok: true, task };
      });
      return jsonResponse({
        ok: true,
        createdCount: created.length,
        failedCount: results.length - created.length,
        tasks: created,
        results,
      });
    }
    if (p === '/api/tasks/bulk-action' && req.method === 'POST') {
      const body = req.bodyJson<{ taskIds?: unknown; action?: string }>();
      if (body.action !== 'pause' && body.action !== 'resume') {
        return errorResponse('bulk action must be pause or resume', 400);
      }
      if (!Array.isArray(body.taskIds) || body.taskIds.length === 0 || body.taskIds.length > 50) {
        return errorResponse('taskIds must contain 1..50 entries', 400);
      }
      const updatedTasks: DownloadTaskItem[] = [];
      const results = body.taskIds.map((rawId) => {
        const tid = typeof rawId === 'string' ? rawId : '';
        const found = this.tasks.find((t) => t.id === tid);
        if (!found) {
          return { taskId: tid, ok: false, error: '下载任务不存在', errorCode: 'TASK_NOT_FOUND' };
        }
        const next: DownloadTaskItem =
          body.action === 'pause'
            ? { ...found, status: 'paused', category: 'stopped', downloadSpeedText: '0 B/s', etaText: '已暂停' }
            : { ...found, status: 'transferring', category: 'downloading', downloadSpeedText: '31.2 MiB/s', etaText: '下载恢复中' };
        this.tasks = this.tasks.map((t) => (t.id === tid ? next : t));
        updatedTasks.push(next);
        return { taskId: tid, ok: true, task: next };
      });
      return jsonResponse({
        ok: true,
        action: body.action,
        succeededCount: updatedTasks.length,
        failedCount: results.length - updatedTasks.length,
        tasks: updatedTasks,
        results,
      });
    }
    if (p === '/api/tasks' && req.method === 'POST') {
      const body = req.bodyJson<{
        sourceUri?: string;
        uri?: string;
        url?: string;
        name?: string;
        savePath?: string;
      }>();
      const sourceUri = String(
        body.sourceUri || body.uri || body.url || 'https://example.org/sample.iso',
      );
      const task: DownloadTaskItem = {
        id: `${this.providerId}-task-${Date.now()}`,
        name: String(body.name || 'New-Download-Item.iso'),
        sourceUri,
        sizeText: '1.20 GiB',
        downloadedSizeText: '120 MiB',
        downloadSpeedText: '24.5 MiB/s',
        uploadSpeedText: '1.2 MiB/s',
        etaText: '剩余 44 秒',
        percent: 10,
        serverConfirmedCompleted: false,
        status: 'transferring',
        category: 'downloading',
        savePath: String(body.savePath || this.directories[0]),
        peersText: '8 个节点',
      };
      this.tasks.unshift(task);
      return jsonResponse({ ok: true, task });
    }
    if (p === '/api/tasks/action' && req.method === 'POST') {
      const body = req.bodyJson<{
        taskId?: string;
        id?: string;
        action?: string;
        deleteWithFiles?: unknown;
        expectedCompleted?: unknown;
      }>();
      const tid = body.taskId ?? body.id;
      if (body.deleteWithFiles !== undefined && typeof body.deleteWithFiles !== 'boolean') {
        return errorResponse('deleteWithFiles must be a boolean', 400);
      }
      if (body.expectedCompleted !== undefined && typeof body.expectedCompleted !== 'boolean') {
        return errorResponse('expectedCompleted must be a boolean', 400);
      }
      if (body.action === 'delete') {
        const task = this.tasks.find(t => t.id === tid);
        if (task && body.deleteWithFiles && task.serverConfirmedCompleted !== (body.expectedCompleted ?? false)) {
          return errorResponse('下载状态已变化，请重新确认要清理的文件', 409, { errorCode: 'DELETE_SCOPE_CHANGED' });
        }
        this.tasks = this.tasks.filter((t) => t.id !== tid);
        // 预置的 Debian 任务模拟暂停后本地文件发生变化。
        const kept = task?.id === 'qb-task-3' && body.deleteWithFiles;
        return jsonResponse({ ok: true, deletedTaskId: tid, ...(kept ? { unverifiedFilesKept: 1 } : {}) });
      }
      let updatedTask: DownloadTaskItem | undefined;
      this.tasks = this.tasks.map((t) => {
        if (t.id !== tid) return t;
        if (body.action === 'pause') {
          updatedTask = { ...t, status: 'paused', downloadSpeedText: '0 B/s', etaText: '已暂停' };
          return updatedTask;
        }
        if (body.action === 'resume') {
          updatedTask = {
            ...t,
            status: 'transferring',
            downloadSpeedText: '31.2 MiB/s',
            etaText: '下载恢复中',
          };
          return updatedTask;
        }
        return t;
      });
      return jsonResponse(updatedTask ? { ok: true, task: updatedTask } : { ok: true });
    }
    if (p === '/api/tasks/orphans/clear' && req.method === 'POST') {
      const body = req.bodyJson<{ deleteTempFiles?: unknown }>();
      if (body.deleteTempFiles !== undefined && typeof body.deleteTempFiles !== 'boolean') {
        return errorResponse('deleteTempFiles must be a boolean', 400);
      }
      return jsonResponse({
        ok: true,
        clearedCount: 0,
        cleanedFilesCount: 0,
        tempCleanupSkipped: false,
        orphanTasks: [],
      });
    }
    return errorResponse(`Unsupported ${this.providerId} endpoint: ${req.method} ${p}`, 404);
  }
}
