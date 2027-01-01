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
  errorResponse,
  jsonResponse,
  validateDemoCreateSubfolder,
  type DemoEndpointHandler,
  type DemoRequestContext,
} from './types';

function normalizeDemoDirection(raw: unknown): CloudSyncDirection {
  if (raw === 'download' || raw === 'bidirectional') return raw;
  return 'upload';
}

const DEMO_DOWNLOAD_CONFLICT_POLICIES = ['keep_both', 'skip', 'overwrite'] as const;
const DEMO_BIDIRECTIONAL_CONFLICT_POLICIES = ['conflict_copy', 'prefer_local', 'prefer_remote'] as const;

function allowedDemoConflictPolicies(direction: CloudSyncDirection): readonly CloudSyncConflictPolicy[] {
  return direction === 'download' ? DEMO_DOWNLOAD_CONFLICT_POLICIES : DEMO_BIDIRECTIONAL_CONFLICT_POLICIES;
}

function defaultDemoConflictPolicy(direction: CloudSyncDirection): CloudSyncConflictPolicy {
  return direction === 'download' ? 'keep_both' : 'conflict_copy';
}

function isValidDemoConflictPolicyForDirection(
  raw: unknown,
  direction: CloudSyncDirection,
): raw is CloudSyncConflictPolicy {
  if (typeof raw !== 'string') return false;
  const cleaned = raw.trim();
  return (allowedDemoConflictPolicies(direction) as readonly string[]).includes(cleaned);
}

function invalidDemoConflictPolicyMessage(direction: CloudSyncDirection): string {
  const allowed = allowedDemoConflictPolicies(direction).join(', ');
  if (direction === 'download') {
    return `下载任务冲突策略仅支持 ${allowed}`;
  }
  if (direction === 'bidirectional') {
    return `双向同步冲突策略仅支持 ${allowed}`;
  }
  return `上传任务冲突策略仅支持 ${allowed}`;
}

function resolveDemoConflictPolicyForDirection(
  raw: unknown,
  direction: CloudSyncDirection,
): CloudSyncConflictPolicy {
  if (isValidDemoConflictPolicyForDirection(raw, direction)) {
    return raw.trim() as CloudSyncConflictPolicy;
  }
  return defaultDemoConflictPolicy(direction);
}

function normalizeDemoFilters(raw: unknown): CloudSyncTaskFilters {
  const obj = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {};
  const excludeGlobs = Array.isArray(obj.excludeGlobs)
    ? obj.excludeGlobs.filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
    : [];
  const excludeExtensions = Array.isArray(obj.excludeExtensions)
    ? obj.excludeExtensions.filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
    : [];
  const maxFileSizeBytes =
    typeof obj.maxFileSizeBytes === 'number' && Number.isFinite(obj.maxFileSizeBytes) && obj.maxFileSizeBytes > 0
      ? Math.round(obj.maxFileSizeBytes)
      : 0;
  return { excludeGlobs, excludeExtensions, maxFileSizeBytes };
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
            name: '家庭相册双向归档',
            direction: 'bidirectional',
            nasPath: '/nas/pool0/u10001/data/Photos',
            cloudPath: '/115网盘/家庭相册自动归档',
            schedule: '6h',
            percent: 100,
            serverConfirmedCompleted: true,
            status: 'completed',
            lastRunText: '22 分钟前已完成双向摘要核验',
            filters: {
              excludeGlobs: ['.DS_Store', '@eaDir/**'],
              excludeExtensions: ['.tmp', '.part'],
              maxFileSizeBytes: 500 * 1024 * 1024,
            },
            uploadLimitKbps: 2048,
            downloadLimitKbps: 0,
            conflictPolicy: 'conflict_copy',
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
            filters: {
              excludeGlobs: [],
              excludeExtensions: ['.nfo'],
              maxFileSizeBytes: 0,
            },
            uploadLimitKbps: 0,
            downloadLimitKbps: 4096,
          },
        ]
      : [
          {
            id: 'cs-ali-1',
            accountId: 'aliyun-acct-main',
            name: '工作文档双向同步',
            direction: 'bidirectional',
            nasPath: '/nas/pool0/u10001/data/Documents',
            cloudPath: '/阿里云盘/Documents',
            schedule: '1h',
            percent: 100,
            serverConfirmedCompleted: true,
            status: 'completed',
            lastRunText: '10 分钟前完成最近一次增量同步',
            filters: {
              excludeGlobs: ['~$*', '.DS_Store'],
              excludeExtensions: ['.tmp', '.bak'],
              maxFileSizeBytes: 200 * 1024 * 1024,
            },
            uploadLimitKbps: 1024,
            downloadLimitKbps: 2048,
            conflictPolicy: 'conflict_copy',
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
            filters: {
              excludeGlobs: [],
              excludeExtensions: [],
              maxFileSizeBytes: 0,
            },
            uploadLimitKbps: 0,
            downloadLimitKbps: 0,
            conflictPolicy: 'conflict_copy',
          },
        ];
    this.historyByTaskId = is115
      ? {
          'cs-115-1': [
            {
              id: 'h-115-1',
              timestamp: 1775989080,
              path: '2026-04/IMG_4821.HEIC',
              direction: 'bidirectional',
              status: 'transferred',
              bytes: 4_820_112,
              reason: '双向同步上传完成',
            },
            {
              id: 'h-115-2',
              timestamp: 1775989065,
              path: '2026-04/album-notes.md',
              direction: 'bidirectional',
              status: 'conflicted',
              bytes: 18_432,
              reason: '双端均有变更，已生成冲突副本 2026-04/album-notes.conflict-20260412-101745-local.md',
            },
            {
              id: 'h-115-3',
              timestamp: 1775989030,
              path: '.DS_Store',
              direction: 'bidirectional',
              status: 'skipped',
              bytes: 6_148,
              reason: '命中排除 Glob 规则 (.DS_Store)',
            },
          ],
          'cs-115-2': [
            {
              id: 'h-115-4',
              timestamp: 1775987412,
              path: 'Episode01.mkv',
              direction: 'download',
              status: 'transferred',
              bytes: 2_415_919_104,
            },
            {
              id: 'h-115-5',
              timestamp: 1775987340,
              path: 'Episode01.nfo',
              direction: 'download',
              status: 'skipped',
              bytes: 4_096,
              reason: '命中排除扩展名 (.nfo)',
            },
          ],
        }
      : {
          'cs-ali-1': [
            {
              id: 'h-ali-1',
              timestamp: 1775989800,
              path: 'Q2-Plan.docx',
              direction: 'bidirectional',
              status: 'transferred',
              bytes: 524_288,
            },
            {
              id: 'h-ali-2',
              timestamp: 1775989780,
              path: 'Budget.xlsx',
              direction: 'bidirectional',
              status: 'conflicted',
              bytes: 131_072,
              reason: '双端均有变更，已生成冲突副本 Budget.conflict-20260412-102940-remote.xlsx',
            },
            {
              id: 'h-ali-3',
              timestamp: 1775989755,
              path: 'draft.tmp',
              direction: 'bidirectional',
              status: 'skipped',
              bytes: 12_288,
              reason: '命中排除扩展名 (.tmp)',
            },
          ],
        };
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
    if (p === '/api/tasks/history' && req.method === 'GET') {
      const taskId = String(req.searchParams.get('taskId') || '').trim();
      const page = Math.max(1, Number(req.searchParams.get('page') || '1') || 1);
      const pageSize = Math.max(1, Math.min(100, Number(req.searchParams.get('pageSize') || '20') || 20));
      const statusFilter = String(req.searchParams.get('status') || '').trim();
      const allEntries = (this.historyByTaskId[taskId] ?? []).filter(
        (entry) => !statusFilter || entry.status === statusFilter,
      );
      const total = allEntries.length;
      const totalPages = Math.max(1, Math.ceil(total / pageSize));
      const start = (page - 1) * pageSize;
      return jsonResponse({
        ok: true,
        taskId,
        entries: allEntries.slice(start, start + pageSize),
        page,
        pageSize,
        total,
        totalPages,
        hasMore: page < totalPages,
      });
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
      if (body.wipeLocalData) {
        this.tasks = [];
        this.historyByTaskId = {};
      }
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
      const direction = normalizeDemoDirection(body.direction);
      let conflictPolicy: CloudSyncConflictPolicy = defaultDemoConflictPolicy(direction);
      if (body.conflictPolicy !== undefined && body.conflictPolicy !== null) {
        if (!isValidDemoConflictPolicyForDirection(body.conflictPolicy, direction)) {
          return errorResponse(invalidDemoConflictPolicyMessage(direction), 400, {
            errorCode: 'INVALID_CONFLICT_POLICY',
          });
        }
        conflictPolicy = body.conflictPolicy.trim() as CloudSyncConflictPolicy;
      }
      const task: CloudSyncTask = {
        id: `cs-${this.providerId}-${Date.now()}`,
        accountId: this.activeAccount?.accountId ?? 'demo-acct',
        name: String(body.name || '增量同步任务').trim(),
        direction,
        nasPath: String(body.nasPath || '/nas/pool0/u10001/data/Photos'),
        cloudPath: String(body.cloudPath || '/Backup'),
        schedule: (body.schedule as CloudSyncTask['schedule']) ?? '6h',
        percent: 0,
        serverConfirmedCompleted: false,
        status: 'transferring',
        lastRunText: '已创建并加入执行队列',
        filters: normalizeDemoFilters(body.filters),
        uploadLimitKbps: Math.max(0, Math.round(Number(body.uploadLimitKbps || 0) || 0)),
        downloadLimitKbps: Math.max(0, Math.round(Number(body.downloadLimitKbps || 0) || 0)),
        conflictPolicy,
      };
      this.tasks.unshift(task);
      return jsonResponse({ ok: true, task, sessionEpoch: this.sessionEpoch });
    }
    if (p === '/api/tasks/update' && req.method === 'POST') {
      const body = req.bodyJson<Record<string, unknown>>();
      const taskId = String(body.taskId || '').trim();
      const idx = this.tasks.findIndex((t) => t.id === taskId);
      if (idx < 0) {
        return errorResponse('未找到对应的同步任务', 404);
      }
      const existing = this.tasks[idx];
      const nextDirection =
        body.direction !== undefined ? normalizeDemoDirection(body.direction) : existing.direction;
      const nextNasPath =
        body.nasPath !== undefined ? String(body.nasPath || '').trim() || existing.nasPath : existing.nasPath;
      const nextCloudPath =
        body.cloudPath !== undefined ? String(body.cloudPath || '').trim() || existing.cloudPath : existing.cloudPath;
      const resetNeeded =
        nextDirection !== existing.direction ||
        nextNasPath !== existing.nasPath ||
        nextCloudPath !== existing.cloudPath;
      let nextConflictPolicy: CloudSyncConflictPolicy;
      if (body.conflictPolicy !== undefined && body.conflictPolicy !== null) {
        if (!isValidDemoConflictPolicyForDirection(body.conflictPolicy, nextDirection)) {
          return errorResponse(invalidDemoConflictPolicyMessage(nextDirection), 400, {
            errorCode: 'INVALID_CONFLICT_POLICY',
          });
        }
        nextConflictPolicy = body.conflictPolicy.trim() as CloudSyncConflictPolicy;
      } else if (nextDirection !== existing.direction) {
        nextConflictPolicy = defaultDemoConflictPolicy(nextDirection);
      } else {
        nextConflictPolicy = resolveDemoConflictPolicyForDirection(existing.conflictPolicy, nextDirection);
      }
      const updated: CloudSyncTask = {
        ...existing,
        name: body.name !== undefined ? String(body.name || '').trim() || existing.name : existing.name,
        direction: nextDirection,
        nasPath: nextNasPath,
        cloudPath: nextCloudPath,
        schedule: (body.schedule as CloudSyncTask['schedule']) ?? existing.schedule,
        filters: body.filters !== undefined ? normalizeDemoFilters(body.filters) : existing.filters,
        uploadLimitKbps:
          body.uploadLimitKbps !== undefined
            ? Math.max(0, Math.round(Number(body.uploadLimitKbps || 0) || 0))
            : existing.uploadLimitKbps,
        downloadLimitKbps:
          body.downloadLimitKbps !== undefined
            ? Math.max(0, Math.round(Number(body.downloadLimitKbps || 0) || 0))
            : existing.downloadLimitKbps,
        conflictPolicy: nextConflictPolicy,
        ...(resetNeeded
          ? {
              percent: 0,
              serverConfirmedCompleted: false,
              status: 'transferring' as const,
              lastRunText: '同步路径或方向已变更，等待重新同步',
            }
          : {}),
      };
      this.tasks[idx] = updated;
      return jsonResponse({ ok: true, task: updated, sessionEpoch: this.sessionEpoch });
    }
    if (p === '/api/tasks/action' && req.method === 'POST') {
      const body = req.bodyJson<{ taskId?: string; action?: string }>();
      if (body.action === 'delete') {
        this.tasks = this.tasks.filter((t) => t.id !== body.taskId);
        if (body.taskId) {
          delete this.historyByTaskId[body.taskId];
        }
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
