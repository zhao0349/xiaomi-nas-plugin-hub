import type {
  CloudSyncAccountProfile,
  CloudSyncConflictPolicy,
  CloudSyncDirection,
  CloudSyncHistoryEntry,
  CloudSyncTask,
  CloudSyncTaskFilters,
  CloudSyncViewPhase,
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

const DEFAULT_FILTERS: CloudSyncTaskFilters = { excludeGlobs: [], excludeExtensions: [], maxFileSizeBytes: 0 };

function parseFilters(raw: unknown): CloudSyncTaskFilters {
  if (!raw || typeof raw !== 'object') return { ...DEFAULT_FILTERS };
  const obj = raw as Partial<CloudSyncTaskFilters>;
  return {
    excludeGlobs: Array.isArray(obj.excludeGlobs) ? obj.excludeGlobs.map(String).filter(Boolean) : [],
    excludeExtensions: Array.isArray(obj.excludeExtensions) ? obj.excludeExtensions.map(String).filter(Boolean) : [],
    maxFileSizeBytes: Math.max(0, Number(obj.maxFileSizeBytes || 0) || 0),
  };
}

export class CloudSyncMock implements DemoEndpointHandler {
  private readonly providerId: '115sync' | 'aliyundrivesync';
  private phase: CloudSyncViewPhase = 'connected';
  private savedAppId = '';
  private sessionEpoch = 1;
  private activeAccount: CloudSyncAccountProfile | null = null;
  private tasks: CloudSyncTask[] = [];
  private historyByTaskId: Record<string, CloudSyncHistoryEntry[]> = {};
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
          accountId: '115-acct-main', accountName: '115 主账号 (vip-nas)',
          quotaUsedText: '4.18 TB', quotaTotalText: '15.00 TB',
          completedPaths: [{ side: 'NAS', path: '/nas/pool0/u10001/data/Photos' }, { side: 'CLOUD', path: '/115网盘/家庭相册自动归档' }],
        }
      : {
          accountId: 'aliyun-acct-main', accountName: '阿里云盘 · 家庭共享空间',
          quotaUsedText: '1.85 TB', quotaTotalText: '6.00 TB',
          completedPaths: [{ side: 'NAS', path: '/nas/pool0/u10001/data/Media' }, { side: 'CLOUD', path: '/阿里云盘/家庭影音库' }],
        };
    this.tasks = is115
      ? [
          {
            id: 'cs-115-1', accountId: '115-acct-main', name: '家庭相册双向归档', direction: 'bidirectional',
            nasPath: '/nas/pool0/u10001/data/Photos', cloudPath: '/115网盘/家庭相册自动归档', schedule: '6h',
            percent: 100, serverConfirmedCompleted: true, status: 'completed', lastRunText: '22 分钟前已完成双向摘要核验',
            filters: { excludeGlobs: ['.DS_Store', '@eaDir/**'], excludeExtensions: ['.tmp', '.part'], maxFileSizeBytes: 500 * 1024 * 1024 },
            uploadLimitKbps: 2048, downloadLimitKbps: 0, conflictPolicy: 'conflict_copy',
          },
          {
            id: 'cs-115-2', accountId: '115-acct-main', name: '4K 剧集归档同步', direction: 'download',
            nasPath: '/nas/pool0/u10001/data/Media', cloudPath: '/115网盘/待看片库', schedule: '24h',
            percent: 74, serverConfirmedCompleted: false, status: 'transferring', lastRunText: '正在校验第 18 / 24 个大文件分片',
            filters: { excludeGlobs: [], excludeExtensions: ['.nfo'], maxFileSizeBytes: 0 },
            uploadLimitKbps: 0, downloadLimitKbps: 4096, conflictPolicy: 'conflict_copy',
          },
        ]
      : [
          {
            id: 'cs-ali-1', accountId: 'aliyun-acct-main', name: '工作文档双向同步', direction: 'bidirectional',
            nasPath: '/nas/pool0/u10001/data/Documents', cloudPath: '/阿里云盘/Documents', schedule: '1h',
            percent: 100, serverConfirmedCompleted: true, status: 'completed', lastRunText: '10 分钟前完成最近一次增量同步',
            filters: { excludeGlobs: ['~$*', '.DS_Store'], excludeExtensions: ['.tmp', '.bak'], maxFileSizeBytes: 200 * 1024 * 1024 },
            uploadLimitKbps: 1024, downloadLimitKbps: 2048, conflictPolicy: 'conflict_copy',
          },
          {
            id: 'cs-ali-2', accountId: 'aliyun-acct-main', name: '家庭影音库镜相同步', direction: 'upload',
            nasPath: '/nas/pool0/u10001/data/Media', cloudPath: '/阿里云盘/家庭影音库', schedule: '24h',
            percent: 58, serverConfirmedCompleted: false, status: 'transferring', lastRunText: '上传速率 14.6 MB/s · 支持断点续传',
            filters: { ...DEFAULT_FILTERS }, uploadLimitKbps: 0, downloadLimitKbps: 0, conflictPolicy: 'conflict_copy',
          },
        ];
    this.historyByTaskId = is115
      ? {
          'cs-115-1': [
            { id: 'h-115-1', timestamp: 1775989080, path: '2026-04/IMG_4821.HEIC', direction: 'bidirectional', status: 'transferred', bytes: 4_820_112, reason: '双向同步上传完成' },
            { id: 'h-115-2', timestamp: 1775989065, path: '2026-04/album-notes.md', direction: 'bidirectional', status: 'conflicted', bytes: 18_432, reason: '双端均有变更，已生成冲突副本' },
            { id: 'h-115-3', timestamp: 1775989030, path: '.DS_Store', direction: 'bidirectional', status: 'skipped', bytes: 6148, reason: '命中排除规则' },
          ],
          'cs-115-2': [{ id: 'h-115-4', timestamp: 1775987412, path: 'Episode01.mkv', direction: 'download', status: 'transferred', bytes: 2_415_919_104 }],
        }
      : {
          'cs-ali-1': [
            { id: 'h-ali-1', timestamp: 1775989800, path: 'Q2-Plan.docx', direction: 'bidirectional', status: 'transferred', bytes: 524_288 },
            { id: 'h-ali-2', timestamp: 1775989780, path: 'Budget.xlsx', direction: 'bidirectional', status: 'conflicted', bytes: 131_072, reason: '双端均有变更，已生成冲突副本' },
            { id: 'h-ali-3', timestamp: 1775989755, path: 'draft.tmp', direction: 'bidirectional', status: 'skipped', bytes: 6148, reason: '命中排除规则' },
          ],
        };
    this.qrCodeToken = '';
    this.qrUrl = '';
    this.qrPollStep = 0;
  }

  private statusPayload(extra?: Record<string, unknown>) {
    return {
      ok: true, phase: this.phase, savedAppId: this.savedAppId, sessionEpoch: this.sessionEpoch,
      qrCodeToken: this.qrCodeToken, qrUrl: this.qrUrl, qrExpired: false,
      activeAccount: this.activeAccount, tasks: this.tasks, poolReady: true, ...extra,
    };
  }

  handle(req: DemoRequestContext): Response {
    const is115 = this.providerId === '115sync';
    return dispatchRoutes(req, {
      'GET /api/status': () => jsonResponse(this.statusPayload()),
      'GET /api/tasks': () => okResponse({ tasks: this.activeAccount ? this.tasks : [] }),
      'GET /api/tasks/history': () => {
        const taskId = String(req.searchParams.get('taskId') || '').trim();
        const page = Math.max(1, Number(req.searchParams.get('page') || '1') || 1);
        const pageSize = Math.max(1, Math.min(100, Number(req.searchParams.get('pageSize') || '20') || 20));
        const status = req.searchParams.get('status') || '';
        const all = (this.historyByTaskId[taskId] ?? []).filter((e) => !status || e.status === status);
        const totalPages = Math.max(1, Math.ceil(all.length / pageSize));
        return okResponse({
          taskId, entries: all.slice((page - 1) * pageSize, page * pageSize),
          page, pageSize, total: all.length, totalPages, hasMore: page < totalPages,
        });
      },
      'GET /api/directories': () => okResponse({ directories: this.directories }),
      'POST /api/directories/mkdir': () => handleDirectoryMkdir(req, this.directories, '/nas/pool0/u10001/data'),
      'POST /api/appid/verify': () => {
        const appId = String(req.bodyJson<{ appId?: string }>().appId || '').trim();
        if (appId.length < 4) return errorResponse('此 App ID 不可用，请核对后重新输入', 400);
        this.savedAppId = appId;
        this.phase = 'qr_connecting';
        this.activeAccount = null;
        this.qrPollStep = 0;
        this.qrCodeToken = `${this.providerId}-qr-${appId}`;
        this.qrUrl = `https://demo.local/oauth/device?provider=${this.providerId}&appId=${encodeURIComponent(appId)}`;
        return jsonResponse(this.statusPayload());
      },
      'POST /api/auth/qr/start': () => {
        this.phase = 'qr_connecting';
        this.qrPollStep = 0;
        this.qrCodeToken = `${this.providerId}-qr-${Date.now()}`;
        this.qrUrl = `https://demo.local/oauth/device?provider=${this.providerId}&token=${this.qrCodeToken}`;
        return jsonResponse(this.statusPayload());
      },
      'POST /api/auth/qr/poll': () => {
        if (++this.qrPollStep < 2) return jsonResponse(this.statusPayload({ pollStatus: 'pending' }));
        this.phase = 'connected';
        this.sessionEpoch += 1;
        this.activeAccount = {
          accountId: is115 ? '115-acct-main' : 'aliyun-acct-main',
          accountName: is115 ? '115 主账号 (演示扫码已授权)' : '阿里云盘主账号 (演示扫码已授权)',
          quotaUsedText: '1.85 TB', quotaTotalText: '10.00 TB',
          completedPaths: [{ side: 'NAS', path: '/nas/pool0/u10001/data/Photos' }],
        };
        return jsonResponse(this.statusPayload({ pollStatus: 'authorized' }));
      },
      'POST /api/auth/health-check': () => jsonResponse(this.statusPayload()),
      'POST /api/auth/logout': () => {
        const b = req.bodyJson<{ wipeLocalData?: boolean }>();
        this.phase = 'qr_connecting';
        this.activeAccount = null;
        this.sessionEpoch += 1;
        if (b.wipeLocalData) { this.tasks = []; this.historyByTaskId = {}; }
        this.qrCodeToken = `${this.providerId}-qr-${Date.now()}`;
        this.qrUrl = `https://demo.local/oauth/device?provider=${this.providerId}&token=${this.qrCodeToken}`;
        return jsonResponse(this.statusPayload({ cleanupIncomplete: false }));
      },
      'GET /api/auth/reconcile': () => jsonResponse(this.statusPayload({
        reconciliationStatus: this.activeAccount ? 'confirmed_connected' : 'confirmed_logged_out',
      })),
      'POST /api/tasks': () => {
        const b = req.bodyJson<Record<string, unknown>>();
        const task: CloudSyncTask = {
          id: `cs-${this.providerId}-${Date.now()}`, accountId: this.activeAccount?.accountId ?? 'demo-acct',
          name: String(b.name || '增量同步任务').trim(),
          direction: (b.direction as CloudSyncDirection) ?? 'upload',
          nasPath: String(b.nasPath || '/nas/pool0/u10001/data/Photos'),
          cloudPath: String(b.cloudPath || '/Backup'),
          schedule: (b.schedule as CloudSyncTask['schedule']) ?? '6h',
          percent: 0, serverConfirmedCompleted: false, status: 'transferring', lastRunText: '已创建并加入执行队列',
          filters: parseFilters(b.filters),
          uploadLimitKbps: Math.max(0, Number(b.uploadLimitKbps || 0) || 0),
          downloadLimitKbps: Math.max(0, Number(b.downloadLimitKbps || 0) || 0),
          conflictPolicy: (b.conflictPolicy as CloudSyncConflictPolicy) ?? 'conflict_copy',
        };
        this.tasks.unshift(task);
        return okResponse({ task, sessionEpoch: this.sessionEpoch });
      },
      'POST /api/tasks/update': () => {
        const b = req.bodyJson<Record<string, unknown>>();
        const idx = this.tasks.findIndex((t) => t.id === b.taskId);
        if (idx < 0) return errorResponse('未找到对应的同步任务', 404);
        const cur = this.tasks[idx];
        const updated: CloudSyncTask = {
          ...cur,
          name: b.name !== undefined ? String(b.name || '').trim() || cur.name : cur.name,
          direction: (b.direction as CloudSyncDirection) ?? cur.direction,
          nasPath: b.nasPath !== undefined ? String(b.nasPath || '').trim() || cur.nasPath : cur.nasPath,
          cloudPath: b.cloudPath !== undefined ? String(b.cloudPath || '').trim() || cur.cloudPath : cur.cloudPath,
          schedule: (b.schedule as CloudSyncTask['schedule']) ?? cur.schedule,
          filters: b.filters !== undefined ? parseFilters(b.filters) : cur.filters,
          uploadLimitKbps: b.uploadLimitKbps !== undefined ? Math.max(0, Number(b.uploadLimitKbps) || 0) : cur.uploadLimitKbps,
          downloadLimitKbps: b.downloadLimitKbps !== undefined ? Math.max(0, Number(b.downloadLimitKbps) || 0) : cur.downloadLimitKbps,
          conflictPolicy: (b.conflictPolicy as CloudSyncConflictPolicy) ?? cur.conflictPolicy,
        };
        if (updated.direction !== cur.direction || updated.nasPath !== cur.nasPath || updated.cloudPath !== cur.cloudPath) {
          updated.percent = 0;
          updated.serverConfirmedCompleted = false;
          updated.status = 'transferring';
          updated.lastRunText = '同步路径或方向已变更，等待重新同步';
        }
        this.tasks[idx] = updated;
        return okResponse({ task: updated, sessionEpoch: this.sessionEpoch });
      },
      'POST /api/tasks/action': () => {
        const b = req.bodyJson<{ taskId?: string; action?: string }>();
        if (b.action === 'delete') {
          this.tasks = this.tasks.filter((t) => t.id !== b.taskId);
          if (b.taskId) delete this.historyByTaskId[b.taskId];
        } else {
          this.tasks = this.tasks.map((t) => {
            if (t.id !== b.taskId) return t;
            if (b.action === 'pause') return { ...t, status: 'paused', lastRunText: '已暂停（断点已保留）' };
            if (b.action === 'resume') return { ...t, status: 'transferring', lastRunText: '已恢复断点续传' };
            if (b.action === 'run_now') return { ...t, percent: 100, serverConfirmedCompleted: true, status: 'completed', lastRunText: '刚刚已完成立即同步' };
            return t;
          });
        }
        return okResponse({ sessionEpoch: this.sessionEpoch });
      },
    }, this.providerId) as Response;
  }
}
