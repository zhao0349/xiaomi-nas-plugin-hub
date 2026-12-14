import type { WebdavConnection, WebdavDirection } from '../../../frontend/src/lib/pluginWorkbenches';
import {
  errorResponse,
  jsonResponse,
  validateDemoCreateSubfolder,
  type DemoEndpointHandler,
  type DemoRequestContext,
} from './types';

interface DemoWebdavTask {
  id: string;
  name: string;
  direction: WebdavDirection;
  connectionId: string;
  nasPath: string;
  remotePath: string;
  scheduleLabel: string;
  routeSummaryText: string;
  status: string;
  lastRunText: string;
}

interface DemoWebdavShare {
  enabled: boolean;
  running: boolean;
  error: string;
  directory: string;
  username: string;
  readOnly: boolean;
  port: number;
  address: string;
  sandboxRoot: string;
  certificateMode: 'selfSigned' | 'custom';
  certificatePem: string;
  trustCertificatePem: string;
  hasPassword: boolean;
}

interface DemoWebdavRemote {
  mode: 'off' | 'ddns' | 'frp';
  publicHost: string;
  publicPort: number;
  provider: 'duckdns' | 'cloudflare';
  family: 'ipv4' | 'ipv6';
  zoneId: string;
  serverHost: string;
  serverPort: number;
  hasToken: boolean;
  status: string;
  message: string;
  url: string;
  updatedAt: number;
}

export class WebdavMock implements DemoEndpointHandler {
  private connections: WebdavConnection[] = [];
  private tasks: DemoWebdavTask[] = [];
  private nasDirectories: string[] = [];
  private share!: DemoWebdavShare;
  private remote!: DemoWebdavRemote;

  constructor() {
    this.reset();
  }

  reset(): void {
    this.nasDirectories = [
      '/nas/pool0/u10001/data/Photos',
      '/nas/pool0/u10001/data/Photos/2026',
      '/nas/pool0/u10001/data/Documents',
      '/nas/pool0/u10001/data/Media',
    ];
    this.connections = [
      {
        id: 'conn-home',
        provider: 'openlist',
        name: '家庭 OpenList 主库',
        url: 'https://openlist.home.arpa:5244/dav',
        username: 'family',
        hasPassword: true,
        directories: ['/Backup', '/Backup/Photos', '/MediaLibrary'],
      },
      {
        id: 'conn-work',
        provider: 'webdav',
        name: '工作室 WebDAV 归档',
        url: 'https://dav.studio.example.net/dav',
        username: 'studio',
        hasPassword: true,
        directories: ['/Archive', '/Deliverables'],
      },
    ];
    this.tasks = [
      {
        id: 'wd-task-1',
        name: '家庭相册夜间加密备份',
        direction: 'upload',
        connectionId: 'conn-home',
        nasPath: '/nas/pool0/u10001/data/Photos',
        remotePath: '/Backup/Photos',
        scheduleLabel: '每 6 小时',
        routeSummaryText: 'NAS (/nas/pool0/u10001/data/Photos) -> 家庭 OpenList 主库 (/Backup/Photos)',
        status: 'completed',
        lastRunText: '18 分钟前已完成增量对比 · 已校验 4,820 个对象',
      },
      {
        id: 'wd-task-2',
        name: '工作交付素材回传至 NAS',
        direction: 'download',
        connectionId: 'conn-work',
        nasPath: '/nas/pool0/u10001/data/Documents',
        remotePath: '/Deliverables',
        scheduleLabel: '每 1 小时',
        routeSummaryText: '工作室 WebDAV 归档 (/Deliverables) -> NAS (/nas/pool0/u10001/data/Documents)',
        status: 'completed',
        lastRunText: '正在待命 · 距下次自动调度约 42 分钟',
      },
    ];
    this.share = {
      enabled: true,
      running: true,
      error: '',
      directory: '/nas/pool0/u10001/data/Media',
      username: 'davuser',
      readOnly: true,
      port: 5006,
      address: 'https://192.168.31.10:5006/dav',
      sandboxRoot: '/nas/pool0/u10001/data/Media',
      certificateMode: 'selfSigned',
      certificatePem: '-----BEGIN CERTIFICATE-----\nDEMO-SELF-SIGNED-CERT\n-----END CERTIFICATE-----',
      trustCertificatePem: '-----BEGIN CERTIFICATE-----\nDEMO-SELF-SIGNED-CERT\n-----END CERTIFICATE-----',
      hasPassword: true,
    };
    this.remote = {
      mode: 'ddns',
      publicHost: 'nas-home.example.duckdns.org',
      publicPort: 5006,
      provider: 'duckdns',
      family: 'ipv6',
      zoneId: '',
      serverHost: '',
      serverPort: 7000,
      hasToken: true,
      status: 'published',
      message: '已更新 AAAA 记录（2409:8a00::12），外部客户端可通过 HTTPS + 基础认证访问。',
      url: 'https://nas-home.example.duckdns.org:5006/dav',
      updatedAt: Date.now() - 120_000,
    };
  }

  handle(req: DemoRequestContext): Response {
    const p = req.path;
    if (p === '/api/status' && req.method === 'GET') {
      return jsonResponse({
        ok: true,
        poolReady: true,
        settings: { httpsEnabled: true, readOnlyGuest: true },
        connections: this.connections,
        tasks: this.tasks,
        nasDirectories: this.nasDirectories,
      });
    }
    if (p === '/api/tasks' && req.method === 'POST') {
      const body = req.bodyJson<Record<string, unknown>>();
      const conn = this.connections.find((c) => c.id === body.connectionId) ?? this.connections[0];
      const direction: WebdavDirection = body.direction === 'download' ? 'download' : 'upload';
      const nasPath = String(body.nasPath || '/nas/pool0/u10001/data/Photos');
      const remotePath = String(body.remotePath || '/Backup');
      const task: DemoWebdavTask = {
        id: `wd-task-${Date.now()}`,
        name: String(body.name || 'WebDAV 同步任务').trim(),
        direction,
        connectionId: conn?.id ?? '',
        nasPath,
        remotePath,
        scheduleLabel: String(body.scheduleLabel || body.schedule || '每 6 小时'),
        routeSummaryText:
          direction === 'upload'
            ? `NAS (${nasPath}) -> ${conn?.name ?? '远程'} (${remotePath})`
            : `${conn?.name ?? '远程'} (${remotePath}) -> NAS (${nasPath})`,
        status: body.runImmediately ? 'completed' : 'idle',
        lastRunText: body.runImmediately ? '已完成首次同步校验' : '已创建 · 等待下次触发',
      };
      this.tasks.unshift(task);
      return jsonResponse({ ok: true, task });
    }
    if (p === '/api/tasks/action' && req.method === 'POST') {
      const body = req.bodyJson<{ taskId?: string; action?: string }>();
      if (body.action === 'delete') {
        this.tasks = this.tasks.filter((t) => t.id !== body.taskId);
      } else if (body.action === 'run_now') {
        this.tasks = this.tasks.map((t) =>
          t.id === body.taskId ? { ...t, status: 'completed', lastRunText: '刚刚已完成立即同步' } : t,
        );
      }
      return jsonResponse({ ok: true });
    }
    if (p === '/api/connections' && req.method === 'POST') {
      const body = req.bodyJson<Record<string, unknown>>();
      const id = String(body.id || `conn-${Date.now()}`);
      const conn: WebdavConnection = {
        id,
        provider: (body.provider as WebdavConnection['provider']) ?? 'webdav',
        name: String(body.name || '新 WebDAV 存储').trim(),
        url: String(body.url || 'https://dav.example.com/dav').trim(),
        username: String(body.username || ''),
        hasPassword: true,
        directories: ['/'],
      };
      const exists = this.connections.some((c) => c.id === id);
      this.connections = exists
        ? this.connections.map((c) => (c.id === id ? conn : c))
        : [...this.connections, conn];
      return jsonResponse({ ok: true, connection: conn });
    }
    if (p === '/api/connections/delete' && req.method === 'POST') {
      const body = req.bodyJson<{ id?: string; connectionId?: string }>();
      const id = body.id ?? body.connectionId;
      this.connections = this.connections.filter((c) => c.id !== id);
      return jsonResponse({ ok: true });
    }
    if (p === '/api/directories' && req.method === 'GET') {
      const target = req.searchParams.get('target') ?? 'nas';
      const parent = req.searchParams.get('parent') ?? '';
      if (target === 'remote') {
        const connId = req.searchParams.get('connectionId') ?? '';
        const conn = this.connections.find((c) => c.id === connId);
        return jsonResponse({ ok: true, directories: conn?.directories ?? ['/', '/Backup', '/Archive'] });
      }
      const list = parent
        ? [parent, ...this.nasDirectories.filter((d) => d.startsWith(`${parent}/`))]
        : this.nasDirectories;
      return jsonResponse({ ok: true, directories: [...new Set(list)] });
    }
    if (p === '/api/directories/mkdir' && req.method === 'POST') {
      const body = req.bodyJson<{
        target?: string;
        connectionId?: string;
        parentPath?: string;
        parent?: string;
        name?: unknown;
      }>();
      const isRemote = body.target === 'remote';
      const defaultParent = isRemote ? '/' : '/nas/pool0/u10001/data';
      const parent =
        String(body.parentPath || body.parent || defaultParent).replace(/\/+$/, '') ||
        defaultParent;
      const conn = isRemote ? this.connections.find((c) => c.id === body.connectionId) : undefined;
      const existingDirs = isRemote ? (conn?.directories ?? []) : this.nasDirectories;
      const validated = validateDemoCreateSubfolder(parent, body.name, existingDirs);
      if (!validated.ok) return validated.response;
      const created = validated.nextPath;
      if (isRemote) {
        if (conn && !conn.directories.includes(created)) conn.directories.push(created);
        return jsonResponse({ ok: true, path: created, directories: conn?.directories ?? [created] });
      }
      if (!this.nasDirectories.includes(created)) this.nasDirectories.push(created);
      return jsonResponse({ ok: true, path: created, directories: this.nasDirectories });
    }
    if (p === '/api/entries' && req.method === 'GET') {
      const parent = req.searchParams.get('parent') ?? '/';
      const entries =
        parent === '/'
          ? [
              { path: '/Backup', name: 'Backup', isDir: true, size: 0 },
              { path: '/Deliverables', name: 'Deliverables', isDir: true, size: 0 },
              { path: '/readme-sync.txt', name: 'readme-sync.txt', isDir: false, size: 1280 },
            ]
          : [
              { path: `${parent}/2026-12`, name: '2026-12', isDir: true, size: 0 },
              { path: `${parent}/archive-index.json`, name: 'archive-index.json', isDir: false, size: 4260 },
            ];
      return jsonResponse({ ok: true, entries });
    }
    if (p === '/api/share' && req.method === 'GET') {
      return jsonResponse({ ok: true, share: this.share });
    }
    if (p === '/api/share/configure' && req.method === 'POST') {
      const body = req.bodyJson<Record<string, unknown>>();
      const enabled = Boolean(body.enabled);
      this.share = {
        ...this.share,
        enabled,
        running: enabled,
        directory: String(body.directory ?? this.share.directory),
        username: String(body.username ?? this.share.username),
        readOnly: body.readOnly !== undefined ? Boolean(body.readOnly) : this.share.readOnly,
        port: Number(body.port ?? this.share.port),
      };
      return jsonResponse({ ok: true, share: this.share });
    }
    if (p === '/api/remote') {
      if (req.method === 'GET') {
        return jsonResponse({ ok: true, remote: this.remote });
      }
      if (req.method === 'POST') {
        const body = req.bodyJson<Partial<DemoWebdavRemote>>();
        const mode = body.mode ?? this.remote.mode;
        this.remote = {
          ...this.remote,
          ...body,
          mode,
          status: mode === 'off' ? 'off' : mode === 'frp' ? 'connected' : 'published',
          message: mode === 'off' ? '已关闭外网穿透 / DDNS 发布' : '演示模式：已更新远程访问入口配置',
          updatedAt: Date.now(),
        };
        return jsonResponse({ ok: true, remote: this.remote });
      }
    }
    return errorResponse(`Unsupported webdav endpoint: ${req.method} ${p}`, 404);
  }
}
