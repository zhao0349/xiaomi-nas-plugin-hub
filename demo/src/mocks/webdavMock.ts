import { deriveImmediateChildDirectories } from '../../../frontend/src/lib/folderBrowserState';
import type { WebdavConnection, WebdavDirection } from '../../../frontend/src/workbenches/webdav/model';
import {
  errorResponse,
  jsonResponse,
  validateDemoCreateSubfolder,
  type DemoEndpointHandler,
  type DemoRequestContext,
} from './types';

const WEBDAV_SCHEDULE_LABELS: Record<string, string> = {
  manual: '仅手动触发',
  '15m': '每 15 分钟',
  '1h': '每 1 小时',
  '6h': '每 6 小时',
  '24h': '每 24 小时',
};

const WEBDAV_CLOUD_SITES: Record<string, string> = {
  drive: 'https://drive.google.com',
  onedrive: 'https://onedrive.live.com',
  huaweidrive: 'https://cloud.huawei.com',
  pikpak: 'https://mypikpak.com',
};

const DEMO_SELF_SIGNED_CERT_PEM = '-----BEGIN CERTIFICATE-----\nDEMOSELFSIGNEDCERT\n-----END CERTIFICATE-----';
const DEMO_SELF_SIGNED_CA_PEM = '-----BEGIN CERTIFICATE-----\nDEMOSELFSIGNEDCACERT\n-----END CERTIFICATE-----';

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
  private readonly defaultNasRoot = '/nas/pool0/u10001/data';
  private connections: WebdavConnection[] = [];
  private tasks: DemoWebdavTask[] = [];
  private nasDirectories: string[] = [];
  private share!: DemoWebdavShare;
  private remote!: DemoWebdavRemote;
  private customCertPem = '';
  private customKeyPem = '';

  constructor() {
    this.reset();
  }

  reset(): void {
    this.nasDirectories = [
      '/nas/pool0/u10001/data/Photos',
      '/nas/pool0/u10001/data/Photos/2026',
      '/nas/pool0/u10001/data/Documents',
      '/nas/pool0/u10001/data/Media',
      '/nas/pool0/u10001/data/Media/Movies',
      '/nas/pool0/u10001/data/Media/Music',
    ];
    this.customCertPem = '';
    this.customKeyPem = '';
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
      sandboxRoot: this.defaultNasRoot,
      certificateMode: 'selfSigned',
      certificatePem: DEMO_SELF_SIGNED_CERT_PEM,
      trustCertificatePem: DEMO_SELF_SIGNED_CA_PEM,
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
        connections: this.connections,
        tasks: this.tasks,
        nasDirectories: this.nasDirectories,
      });
    }
    if (p === '/api/connections' && req.method === 'GET') {
      return jsonResponse({ ok: true, connections: this.connections });
    }
    if (p === '/api/tasks' && req.method === 'GET') {
      return jsonResponse({ ok: true, tasks: this.tasks });
    }
    if (p === '/api/tasks' && req.method === 'POST') {
      const body = req.bodyJson<Record<string, unknown>>();
      const conn = this.connections.find((c) => c.id === body.connectionId) ?? this.connections[0];
      const direction: WebdavDirection = body.direction === 'download' ? 'download' : 'upload';
      const nasPath = String(body.nasPath || '/nas/pool0/u10001/data/Photos');
      const remotePath = String(body.remotePath || '/Backup');
      const schedule = String(body.schedule || '6h');
      const scheduleLabel =
        WEBDAV_SCHEDULE_LABELS[schedule] ?? String(body.scheduleLabel || '每 6 小时');
      const task: DemoWebdavTask = {
        id: `wd-task-${Date.now()}`,
        name: String(body.name || 'WebDAV 同步任务').trim(),
        direction,
        connectionId: conn?.id ?? '',
        nasPath,
        remotePath,
        scheduleLabel,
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
      const prevConn = this.connections.find((c) => c.id === id);
      const provider = ((body.provider as WebdavConnection['provider']) ?? prevConn?.provider ?? 'webdav');
      const isCloudSite = Object.prototype.hasOwnProperty.call(WEBDAV_CLOUD_SITES, provider);
      let resolvedUrl = '';
      if (isCloudSite) {
        resolvedUrl = WEBDAV_CLOUD_SITES[provider];
      } else {
        const rawUrl = body.url !== undefined ? String(body.url).trim() : (prevConn?.url ?? '');
        if (!rawUrl) {
          return errorResponse('请填写远程 WebDAV 服务地址', 400);
        }
        resolvedUrl = rawUrl;
      }
      const conn: WebdavConnection = {
        id,
        provider,
        name: String(body.name || prevConn?.name || '新 WebDAV 存储').trim(),
        url: resolvedUrl,
        username: body.username !== undefined ? String(body.username).trim() : (prevConn?.username ?? ''),
        hasPassword: true,
        directories: prevConn?.directories ?? ['/'],
      };
      this.connections = prevConn
        ? this.connections.map((c) => (c.id === id ? conn : c))
        : [...this.connections, conn];
      return jsonResponse({ ok: true, connection: conn });
    }
    if (p === '/api/connections/delete' && req.method === 'POST') {
      const body = req.bodyJson<{ id?: string; connectionId?: string }>();
      const id = body.id ?? body.connectionId;
      if (this.tasks.some((t) => t.connectionId === id)) {
        return errorResponse('仍有同步任务引用该远程 WebDAV 连接，请先删除关联任务', 409, {
          errorCode: 'CONNECTION_IN_USE',
        });
      }
      const prevLen = this.connections.length;
      this.connections = this.connections.filter((c) => c.id !== id);
      if (this.connections.length === prevLen) {
        return errorResponse('连接不存在', 404, { errorCode: 'CONNECTION_NOT_FOUND' });
      }
      return jsonResponse({ ok: true });
    }
    if (p === '/api/directories' && req.method === 'GET') {
      const target = req.searchParams.get('target') ?? 'nas';
      const parent = (req.searchParams.get('parent') ?? '').trim().replace(/\/+$/, '');
      if (target === 'remote') {
        const connId = req.searchParams.get('connectionId') ?? '';
        const conn = this.connections.find((c) => c.id === connId);
        return jsonResponse({ ok: true, directories: conn?.directories ?? ['/', '/Backup', '/Archive'] });
      }
      const targetDir = parent || this.defaultNasRoot;
      if (targetDir !== this.defaultNasRoot && !this.nasDirectories.includes(targetDir)) {
        return jsonResponse({ ok: true, directories: [] });
      }
      const children = deriveImmediateChildDirectories(targetDir, this.nasDirectories).map(
        (child) => child.path,
      );
      return jsonResponse({ ok: true, directories: [targetDir, ...children] });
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
      if (!enabled) {
        this.share = {
          ...this.share,
          enabled: false,
          running: false,
          address: '',
          error: '',
        };
        return jsonResponse({ ok: true, share: this.share });
      }

      const port = body.port !== undefined ? Number(body.port) : this.share.port;
      if (!Number.isInteger(port) || port < 1024 || port > 65535) {
        return errorResponse('端口必须是 1024 到 65535 之间的整数。', 400);
      }
      const directory = String(body.directory ?? this.share.directory).trim().replace(/\/+$/, '');
      if (
        !directory ||
        directory === this.share.sandboxRoot ||
        !directory.startsWith(`${this.share.sandboxRoot}/`)
      ) {
        return errorResponse('请选择机主数据区内的子目录。', 400);
      }
      const username = String(body.username ?? this.share.username).trim();
      if (!username || username.includes(':')) {
        return errorResponse('请输入有效的 WebDAV 用户名，不能包含冒号或控制字符。', 400);
      }
      const certificateMode = String(body.certificateMode ?? this.share.certificateMode);
      if (certificateMode !== 'selfSigned' && certificateMode !== 'custom') {
        return errorResponse('请选择自动生成证书或导入域名证书。', 400);
      }

      const certIn = typeof body.certificatePem === 'string' ? body.certificatePem.trim() : '';
      const keyIn = typeof body.privateKeyPem === 'string' ? body.privateKeyPem.trim() : '';
      if (certIn || keyIn) {
        const validCert =
          certIn.includes('-----BEGIN CERTIFICATE-----') && certIn.includes('-----END CERTIFICATE-----');
        const validKey =
          keyIn.includes('-----BEGIN') && keyIn.includes('PRIVATE KEY-----') && keyIn.includes('-----END');
        if (!certIn || !keyIn || !validCert || !validKey) {
          return errorResponse('请同时填写 PEM 格式的证书链和未加密的私钥。', 400);
        }
        this.customCertPem = certIn;
        this.customKeyPem = keyIn;
      }
      if (certificateMode === 'custom' && (!this.customCertPem || !this.customKeyPem)) {
        return errorResponse('请导入与访问域名匹配的证书链和私钥。', 400);
      }

      const passwordProvided = typeof body.password === 'string' && body.password.length > 0;
      const readOnly = body.readOnly !== undefined ? Boolean(body.readOnly) : this.share.readOnly;
      this.share = {
        ...this.share,
        enabled: true,
        running: true,
        error: '',
        directory,
        username,
        readOnly,
        port,
        address: `https://192.168.31.10:${port}/dav`,
        certificateMode,
        certificatePem: certificateMode === 'custom' ? this.customCertPem : DEMO_SELF_SIGNED_CERT_PEM,
        trustCertificatePem: certificateMode === 'selfSigned' ? DEMO_SELF_SIGNED_CA_PEM : '',
        hasPassword: Boolean(passwordProvided || this.share.hasPassword),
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
