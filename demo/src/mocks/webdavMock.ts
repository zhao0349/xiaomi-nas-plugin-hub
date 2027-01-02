import { deriveImmediateChildDirectories } from '../../../frontend/src/lib/folderBrowserState';
import type { WebdavConnection, WebdavDirection } from '../../../frontend/src/lib/pluginWorkbenches';
import {
  dispatchRoutes,
  errorResponse,
  handleDirectoryMkdir,
  okResponse,
  validateDemoCreateSubfolder,
  type DemoEndpointHandler,
  type DemoRequestContext,
} from './types';

const SCHEDULE_LABELS: Record<string, string> = {
  manual: '仅手动触发',
  '15m': '每 15 分钟',
  '1h': '每 1 小时',
  '6h': '每 6 小时',
  '24h': '每 24 小时',
};

const CLOUD_SITES: Record<string, string> = {
  drive: 'https://drive.google.com',
  onedrive: 'https://onedrive.live.com',
  huaweidrive: 'https://cloud.huawei.com',
  pikpak: 'https://mypikpak.com',
};

const DEMO_CERT = '-----BEGIN CERTIFICATE-----\nDEMOSELFSIGNEDCERT\n-----END CERTIFICATE-----';
const DEMO_CA = '-----BEGIN CERTIFICATE-----\nDEMOSELFSIGNEDCACERT\n-----END CERTIFICATE-----';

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

export class WebdavMock implements DemoEndpointHandler {
  private readonly defaultNasRoot = '/nas/pool0/u10001/data';
  private connections: WebdavConnection[] = [];
  private tasks: DemoWebdavTask[] = [];
  private nasDirectories: string[] = [];
  private share: Record<string, unknown> = {};
  private remote: Record<string, unknown> = {};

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
    this.connections = [
      {
        id: 'conn-home', provider: 'openlist', name: '家庭 OpenList 主库',
        url: 'https://openlist.home.arpa:5244/dav', username: 'family', hasPassword: true,
        directories: ['/Backup', '/Backup/Photos', '/MediaLibrary'],
      },
      {
        id: 'conn-work', provider: 'webdav', name: '工作室 WebDAV 归档',
        url: 'https://dav.studio.example.net/dav', username: 'studio', hasPassword: true,
        directories: ['/Archive', '/Deliverables'],
      },
    ];
    this.tasks = [
      {
        id: 'wd-task-1', name: '家庭相册夜间加密备份', direction: 'upload', connectionId: 'conn-home',
        nasPath: '/nas/pool0/u10001/data/Photos', remotePath: '/Backup/Photos', scheduleLabel: '每 6 小时',
        routeSummaryText: 'NAS (/nas/pool0/u10001/data/Photos) -> 家庭 OpenList 主库 (/Backup/Photos)',
        status: 'completed', lastRunText: '18 分钟前已完成增量对比 · 已校验 4,820 个对象',
      },
      {
        id: 'wd-task-2', name: '工作交付素材回传至 NAS', direction: 'download', connectionId: 'conn-work',
        nasPath: '/nas/pool0/u10001/data/Documents', remotePath: '/Deliverables', scheduleLabel: '每 1 小时',
        routeSummaryText: '工作室 WebDAV 归档 (/Deliverables) -> NAS (/nas/pool0/u10001/data/Documents)',
        status: 'completed', lastRunText: '正在待命 · 距下次自动调度约 42 分钟',
      },
    ];
    this.share = {
      enabled: true, running: true, error: '', directory: '/nas/pool0/u10001/data/Media',
      username: 'davuser', readOnly: true, port: 5006, address: 'https://192.168.31.10:5006/dav',
      sandboxRoot: this.defaultNasRoot, certificateMode: 'selfSigned',
      certificatePem: DEMO_CERT, trustCertificatePem: DEMO_CA, hasPassword: true,
    };
    this.remote = {
      mode: 'ddns', publicHost: 'nas-home.example.duckdns.org', publicPort: 5006,
      provider: 'duckdns', family: 'ipv6', zoneId: '', serverHost: '', serverPort: 7000,
      hasToken: true, status: 'published',
      message: '已更新 AAAA 记录（2409:8a00::12），外部客户端可通过 HTTPS + 基础认证访问。',
      url: 'https://nas-home.example.duckdns.org:5006/dav', updatedAt: Date.now() - 120_000,
    };
  }

  handle(req: DemoRequestContext): Response {
    return dispatchRoutes(req, {
      'GET /api/status': () => okResponse({ poolReady: true, connections: this.connections, tasks: this.tasks, nasDirectories: this.nasDirectories }),
      'GET /api/connections': () => okResponse({ connections: this.connections }),
      'GET /api/tasks': () => okResponse({ tasks: this.tasks }),
      'POST /api/tasks': () => {
        const b = req.bodyJson<Record<string, unknown>>();
        const conn = this.connections.find((c) => c.id === b.connectionId) ?? this.connections[0];
        const direction: WebdavDirection = b.direction === 'download' ? 'download' : 'upload';
        const nasPath = String(b.nasPath || '/nas/pool0/u10001/data/Photos');
        const remotePath = String(b.remotePath || '/Backup');
        const task: DemoWebdavTask = {
          id: `wd-task-${Date.now()}`, name: String(b.name || 'WebDAV 同步任务').trim(),
          direction, connectionId: conn?.id ?? '', nasPath, remotePath,
          scheduleLabel: SCHEDULE_LABELS[String(b.schedule || '6h')] ?? String(b.scheduleLabel || '每 6 小时'),
          routeSummaryText: direction === 'upload'
            ? `NAS (${nasPath}) -> ${conn?.name ?? '远程'} (${remotePath})`
            : `${conn?.name ?? '远程'} (${remotePath}) -> NAS (${nasPath})`,
          status: b.runImmediately ? 'completed' : 'idle',
          lastRunText: b.runImmediately ? '已完成首次同步校验' : '已创建 · 等待下次触发',
        };
        this.tasks.unshift(task);
        return okResponse({ task });
      },
      'POST /api/tasks/action': () => {
        const b = req.bodyJson<{ taskId?: string; action?: string }>();
        if (b.action === 'delete') this.tasks = this.tasks.filter((t) => t.id !== b.taskId);
        else if (b.action === 'run_now') {
          this.tasks = this.tasks.map((t) => (t.id === b.taskId ? { ...t, status: 'completed', lastRunText: '刚刚已完成立即同步' } : t));
        }
        return okResponse();
      },
      'POST /api/connections': () => {
        const b = req.bodyJson<Record<string, unknown>>();
        const id = String(b.id || `conn-${Date.now()}`);
        const prev = this.connections.find((c) => c.id === id);
        const provider = (b.provider as WebdavConnection['provider']) ?? prev?.provider ?? 'webdav';
        const url = CLOUD_SITES[provider] ?? (b.url !== undefined ? String(b.url).trim() : (prev?.url ?? ''));
        if (!url) return errorResponse('请填写远程 WebDAV 服务地址', 400);
        const conn: WebdavConnection = {
          id, provider, name: String(b.name || prev?.name || '新 WebDAV 存储').trim(), url,
          username: b.username !== undefined ? String(b.username).trim() : (prev?.username ?? ''),
          hasPassword: true, directories: prev?.directories ?? ['/'],
        };
        this.connections = prev ? this.connections.map((c) => (c.id === id ? conn : c)) : [...this.connections, conn];
        return okResponse({ connection: conn });
      },
      'POST /api/connections/delete': () => {
        const b = req.bodyJson<{ id?: string; connectionId?: string }>();
        const id = b.id ?? b.connectionId;
        if (this.tasks.some((t) => t.connectionId === id)) {
          return errorResponse('仍有同步任务引用该远程 WebDAV 连接，请先删除关联任务', 409, { errorCode: 'CONNECTION_IN_USE' });
        }
        const prevLen = this.connections.length;
        this.connections = this.connections.filter((c) => c.id !== id);
        return this.connections.length === prevLen
          ? errorResponse('连接不存在', 404, { errorCode: 'CONNECTION_NOT_FOUND' })
          : okResponse();
      },
      'GET /api/directories': () => {
        const target = req.searchParams.get('target') ?? 'nas';
        if (target === 'remote') {
          const conn = this.connections.find((c) => c.id === (req.searchParams.get('connectionId') ?? ''));
          return okResponse({ directories: conn?.directories ?? ['/', '/Backup', '/Archive'] });
        }
        const targetDir = (req.searchParams.get('parent') ?? '').trim().replace(/\/+$/, '') || this.defaultNasRoot;
        if (targetDir !== this.defaultNasRoot && !this.nasDirectories.includes(targetDir)) return okResponse({ directories: [] });
        const children = deriveImmediateChildDirectories(targetDir, this.nasDirectories).map((c) => c.path);
        return okResponse({ directories: [targetDir, ...children] });
      },
      'POST /api/directories/mkdir': () => {
        const b = req.bodyJson<{ target?: string; connectionId?: string; parentPath?: string; parent?: string; name?: unknown }>();
        if (b.target !== 'remote') return handleDirectoryMkdir(req, this.nasDirectories, this.defaultNasRoot);
        const conn = this.connections.find((c) => c.id === b.connectionId);
        const parent = String(b.parentPath || b.parent || '/').replace(/\/+$/, '') || '/';
        const check = validateDemoCreateSubfolder(parent, b.name, conn?.directories ?? []);
        if (!check.ok) return check.response;
        if (conn && !conn.directories.includes(check.nextPath)) conn.directories.push(check.nextPath);
        return okResponse({ path: check.nextPath, directories: conn?.directories ?? [check.nextPath] });
      },
      'GET /api/entries': () => {
        const parent = req.searchParams.get('parent') ?? '/';
        const entries = parent === '/'
          ? [
              { path: '/Backup', name: 'Backup', isDir: true, size: 0 },
              { path: '/Deliverables', name: 'Deliverables', isDir: true, size: 0 },
              { path: '/readme-sync.txt', name: 'readme-sync.txt', isDir: false, size: 1280 },
            ]
          : [
              { path: `${parent}/2026-12`, name: '2026-12', isDir: true, size: 0 },
              { path: `${parent}/archive-index.json`, name: 'archive-index.json', isDir: false, size: 4260 },
            ];
        return okResponse({ entries });
      },
      'GET /api/share': () => okResponse({ share: this.share }),
      'POST /api/share/configure': () => {
        const b = req.bodyJson<Record<string, unknown>>();
        if (!b.enabled) {
          this.share = { ...this.share, enabled: false, running: false, address: '', error: '' };
          return okResponse({ share: this.share });
        }
        const port = Number(b.port ?? this.share.port);
        if (!Number.isInteger(port) || port < 1024 || port > 65535) return errorResponse('请输入 1024 到 65535 之间的端口');
        const certificateMode = b.certificateMode ?? this.share.certificateMode;
        const cert = String(b.certificatePem || '').trim();
        const keyProvided = Boolean(String(b.privateKeyPem || '').trim());
        if (certificateMode === 'custom' && (Boolean(cert) !== keyProvided || (!cert && this.share.certificateMode !== 'custom'))) {
          return errorResponse('请同时填写证书链和私钥');
        }
        this.share = {
          ...this.share,
          enabled: true, running: true, error: '', port,
          directory: String(b.directory ?? this.share.directory),
          username: String(b.username ?? this.share.username),
          readOnly: b.readOnly !== undefined ? Boolean(b.readOnly) : this.share.readOnly,
          address: `https://192.168.31.10:${port}/dav`,
          certificateMode,
          certificatePem: certificateMode === 'custom' ? cert || this.share.certificatePem : DEMO_CERT,
          trustCertificatePem: certificateMode === 'selfSigned' ? DEMO_CA : '',
          hasPassword: true,
        };
        return okResponse({ share: this.share });
      },
      'GET /api/remote': () => okResponse({ remote: this.remote }),
      'POST /api/remote': () => {
        const b = req.bodyJson<Record<string, unknown>>();
        const mode = String(b.mode ?? this.remote.mode);
        this.remote = {
          ...this.remote, ...b, mode,
          status: mode === 'off' ? 'off' : mode === 'frp' ? 'connected' : 'published',
          message: mode === 'off' ? '已关闭外网穿透 / DDNS 发布' : '演示模式：已更新远程访问入口配置',
          updatedAt: Date.now(),
        };
        return okResponse({ remote: this.remote });
      },
    }, 'webdav') as Response;
  }
}
