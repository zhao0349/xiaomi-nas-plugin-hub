import type {
  CloudSyncAccountProfile,
  CloudSyncConflictPolicy,
  CloudSyncTask,
  CloudSyncViewPhase,
} from '../../../frontend/src/lib/pluginWorkbenches';
import {
  errorResponse,
  jsonResponse,
  validateDemoCreateSubfolder,
  type DemoEndpointHandler,
  type DemoRequestContext,
} from './types';

export class CloudSyncMock implements DemoEndpointHandler {
  private readonly providerId: '115sync' | 'aliyundrivesync';
  private phase: CloudSyncViewPhase = 'connected';
  private savedAppId = '';
  private sessionEpoch = 1;
  private activeAccount: CloudSyncAccountProfile | null = null;
  private tasks: CloudSyncTask[] = [];
  private directories: string[] = [];
  private qrCodeToken = '';
  private qrUrl = '';
  private qrPollStep = 0;

  constructor(providerId: '115sync' | 'aliyundrivesync') {
    this.providerId = providerId;
    this.reset();
  }

  reset(): void {
    const is115 = this.providerId === '115sync';
    this.phase = 'connected';
    this.sessionEpoch = 1;
    this.savedAppId = is115 ? '115-open-992014' : 'aliyun-open-884120';
    this.directories = [
      '/nas/pool0/u10001/data/Photos',
      '/nas/pool0/u10001/data/Media',
      '/nas/pool0/u10001/data/Documents',
      '/nas/pool0/u10001/data/Backups',
    ];
    this.activeAccount = is115
      ? {
          accountId: '115-acct-main',
          accountName: '115 主账号 (vip-nas)',
          quotaUsedText: '4.18 TB',
          quotaTotalText: '15.00 TB',
          completedPaths: [
            { side: 'NAS', path: '/nas/pool0/u10001/data/Photos' },
            { side: 'CLOUD', path: '/115网盘/家庭相册自动归档' },
          ],
        }
      : {
          accountId: 'aliyun-acct-main',
          accountName: '阿里云盘 · 家庭共享空间',
          quotaUsedText: '1.85 TB',
          quotaTotalText: '6.00 TB',
          completedPaths: [
            { side: 'NAS', path: '/nas/pool0/u10001/data/Media' },
            { side: 'CLOUD', path: '/阿里云盘/家庭影音库' },
          ],
        };
    this.tasks = is115
      ? [
          {
            id: 'cs-115-1',
            accountId: '115-acct-main',
            name: '家庭相册加密上云',
            direction: 'upload',
            nasPath: '/nas/pool0/u10001/data/Photos',
            cloudPath: '/115网盘/家庭相册自动归档',
            schedule: '6h',
            percent: 100,
            serverConfirmedCompleted: true,
            status: 'completed',
            lastRunText: '22 分钟前已完成双向摘要核验',
          },
          {
            id: 'cs-115-2',
            accountId: '115-acct-main',
            name: '4K 剧集归档同步',
            direction: 'download',
            nasPath: '/nas/pool0/u10001/data/Media',
            cloudPath: '/115网盘/待看片库',
            schedule: '24h',
            conflictPolicy: 'keep_both',
            percent: 74,
            serverConfirmedCompleted: false,
            status: 'transferring',
            lastRunText: '正在校验第 18 / 24 个大文件分片',
          },
        ]
      : [
          {
            id: 'cs-ali-1',
            accountId: 'aliyun-acct-main',
            name: '工作文档即时备份',
            direction: 'upload',
            nasPath: '/nas/pool0/u10001/data/Documents',
            cloudPath: '/阿里云盘/Documents',
            schedule: '1h',
            percent: 100,
            serverConfirmedCompleted: true,
            status: 'completed',
            lastRunText: '10 分钟前完成最近一次增量同步',
          },
          {
            id: 'cs-ali-2',
            accountId: 'aliyun-acct-main',
            name: '家庭影音库镜相同步',
            direction: 'upload',
            nasPath: '/nas/pool0/u10001/data/Media',
            cloudPath: '/阿里云盘/家庭影音库',
            schedule: '24h',
            percent: 58,
            serverConfirmedCompleted: false,
            status: 'transferring',
            lastRunText: '上传速率 14.6 MB/s · 支持断点续传',
          },
        ];
    this.qrCodeToken = '';
    this.qrUrl = '';
    this.qrPollStep = 0;
  }

  private statusPayload(extra?: Record<string, unknown>) {
    return {
      ok: true,
      phase: this.phase,
      savedAppId: this.savedAppId,
      sessionEpoch: this.sessionEpoch,
      qrCodeToken: this.qrCodeToken,
      qrUrl: this.qrUrl,
      qrExpired: false,
      activeAccount: this.activeAccount,
      tasks: this.tasks,
      poolReady: true,
      ...extra,
    };
  }

  handle(req: DemoRequestContext): Response {
    const p = req.path;
    const is115 = this.providerId === '115sync';
    if (p === '/api/status' && req.method === 'GET') {
      return jsonResponse(this.statusPayload());
    }
    if (p === '/api/tasks' && req.method === 'GET') {
      return jsonResponse({ ok: true, tasks: this.activeAccount ? this.tasks : [] });
    }
    if (p === '/api/directories' && req.method === 'GET') {
      return jsonResponse({ ok: true, directories: this.directories });
    }
    if (p === '/api/directories/mkdir' && req.method === 'POST') {
      const body = req.bodyJson<{ parentPath?: string; parent?: string; name?: unknown }>();
      const parent =
        String(body.parentPath || body.parent || '/nas/pool0/u10001/data').replace(/\/+$/, '') ||
        '/nas/pool0/u10001/data';
      const validated = validateDemoCreateSubfolder(parent, body.name, this.directories);
      if (!validated.ok) return validated.response;
      const next = validated.nextPath;
      if (!this.directories.includes(next)) this.directories.push(next);
      return jsonResponse({ ok: true, path: next, directories: this.directories });
    }
    if (p === '/api/appid/verify' && req.method === 'POST') {
      const body = req.bodyJson<{ appId?: string }>();
      const appId = String(body.appId || '').trim();
      if (appId.length < 4) {
        return errorResponse('此 App ID 不可用，请核对后重新输入', 400);
      }
      this.savedAppId = appId;
      this.phase = 'qr_connecting';
      this.activeAccount = null;
      this.qrPollStep = 0;
      this.qrCodeToken = `${this.providerId}-qr-${appId}`;
      this.qrUrl = `https://demo.local/oauth/device?provider=${this.providerId}&appId=${encodeURIComponent(appId)}`;
      return jsonResponse(this.statusPayload());
    }
    if (p === '/api/auth/qr/start' && req.method === 'POST') {
      this.phase = 'qr_connecting';
      this.qrPollStep = 0;
      this.qrCodeToken = `${this.providerId}-qr-${Date.now()}`;
      this.qrUrl = `https://demo.local/oauth/device?provider=${this.providerId}&token=${this.qrCodeToken}`;
      return jsonResponse(this.statusPayload());
    }
    if (p === '/api/auth/qr/poll' && req.method === 'POST') {
      this.qrPollStep += 1;
      if (this.qrPollStep < 2) {
        return jsonResponse(this.statusPayload({ pollStatus: 'pending' }));
      }
      this.phase = 'connected';
      this.sessionEpoch += 1;
      this.activeAccount = {
        accountId: is115 ? '115-acct-main' : 'aliyun-acct-main',
        accountName: is115 ? '115 主账号 (演示扫码已授权)' : '阿里云盘主账号 (演示扫码已授权)',
        quotaUsedText: '1.85 TB',
        quotaTotalText: '10.00 TB',
        completedPaths: [{ side: 'NAS', path: '/nas/pool0/u10001/data/Photos' }],
      };
      return jsonResponse(this.statusPayload({ pollStatus: 'authorized' }));
    }
    if (p === '/api/auth/health-check' && req.method === 'POST') {
      return jsonResponse(this.statusPayload());
    }
    if (p === '/api/auth/logout' && req.method === 'POST') {
      const body = req.bodyJson<{ wipeLocalData?: boolean }>();
      this.phase = 'qr_connecting';
      this.activeAccount = null;
      this.sessionEpoch += 1;
      if (body.wipeLocalData) this.tasks = [];
      this.qrCodeToken = `${this.providerId}-qr-${Date.now()}`;
      this.qrUrl = `https://demo.local/oauth/device?provider=${this.providerId}&token=${this.qrCodeToken}`;
      return jsonResponse(this.statusPayload({ cleanupIncomplete: false }));
    }
    if (p === '/api/auth/reconcile' && req.method === 'GET') {
      return jsonResponse(
        this.statusPayload({
          reconciliationStatus: this.activeAccount ? 'confirmed_connected' : 'confirmed_logged_out',
        }),
      );
    }
    if (p === '/api/tasks' && req.method === 'POST') {
      const body = req.bodyJson<Record<string, unknown>>();
      const direction = body.direction === 'download' ? 'download' : 'upload';
      let conflictPolicy: CloudSyncConflictPolicy | undefined;
      if (body.conflictPolicy !== undefined && body.conflictPolicy !== null) {
        if (
          body.conflictPolicy !== 'keep_both' &&
          body.conflictPolicy !== 'skip' &&
          body.conflictPolicy !== 'overwrite'
        ) {
          return errorResponse('冲突处理策略仅支持 keep_both、skip 或 overwrite', 400);
        }
        if (direction === 'download') {
          conflictPolicy = body.conflictPolicy;
        }
      } else if (direction === 'download') {
        conflictPolicy = 'keep_both';
      }
      const task: CloudSyncTask = {
        id: `cs-${this.providerId}-${Date.now()}`,
        accountId: this.activeAccount?.accountId ?? 'demo-acct',
        name: String(body.name || '增量同步任务').trim(),
        direction,
        nasPath: String(body.nasPath || '/nas/pool0/u10001/data/Photos'),
        cloudPath: String(body.cloudPath || '/Backup'),
        schedule: (body.schedule as CloudSyncTask['schedule']) ?? '6h',
        ...(conflictPolicy ? { conflictPolicy } : {}),
        percent: 0,
        serverConfirmedCompleted: false,
        status: 'transferring',
        lastRunText: '已创建并加入执行队列',
      };
      this.tasks.unshift(task);
      return jsonResponse({ ok: true, task, sessionEpoch: this.sessionEpoch });
    }
    if (p === '/api/tasks/action' && req.method === 'POST') {
      const body = req.bodyJson<{ taskId?: string; action?: string }>();
      if (body.action === 'delete') {
        this.tasks = this.tasks.filter((t) => t.id !== body.taskId);
      } else {
        this.tasks = this.tasks.map((t) => {
          if (t.id !== body.taskId) return t;
          if (body.action === 'pause') return { ...t, status: 'paused', lastRunText: '已暂停（断点已保留）' };
          if (body.action === 'resume') return { ...t, status: 'transferring', lastRunText: '已恢复断点续传' };
          if (body.action === 'run_now') return { ...t, percent: 100, serverConfirmedCompleted: true, status: 'completed', lastRunText: '刚刚已完成立即同步' };
          return t;
        });
      }
      return jsonResponse({ ok: true, sessionEpoch: this.sessionEpoch });
    }
    return errorResponse(`Unsupported ${this.providerId} endpoint: ${req.method} ${p}`, 404);
  }
}
