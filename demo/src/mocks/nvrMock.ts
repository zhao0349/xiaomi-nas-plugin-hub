import {
  DEFAULT_NVR_ALERTS_CONFIG,
  type NvrAlertsConfig,
  type NvrCameraItem,
  type NvrEngineState,
  type NvrRecordingRule,
  type NvrStatePayload,
  type NvrTimelineSegment,
} from '../../../adapters/nvr/frontend/lib/nvrState';
import {
  errorResponse,
  jsonResponse,
  validateDemoCreateSubfolder,
  type DemoEndpointHandler,
  type DemoRequestContext,
} from './types';

function okJson(payload: Record<string, unknown> = {}): Response {
  return jsonResponse({ ok: true, ...payload });
}

function parseIpv4ToInt(raw: string): number | null {
  const parts = raw.split('.');
  if (parts.length !== 4) return null;
  let num = 0;
  for (const part of parts) {
    if (!/^\d{1,3}$/.test(part)) return null;
    const val = Number(part);
    if (val < 0 || val > 255) return null;
    num = num * 256 + val;
  }
  return num;
}

function isDemoRfc1918Int(ipInt: number): boolean {
  const a = Math.floor(ipInt / 16_777_216) & 255;
  const b = Math.floor(ipInt / 65_536) & 255;
  if (a === 10) return true;
  if (a === 172 && b >= 16 && b <= 31) return true;
  if (a === 192 && b === 168) return true;
  return false;
}

function validateDemoRfc1918Range(
  raw: string,
): { ok: true; count: number } | { ok: false; status: number; code: string; message: string } {
  if (!raw) {
    return { ok: false, status: 400, code: 'INVALID_INPUT', message: '请输入有效的局域网 IPv4 地址或网段' };
  }
  if (raw.includes('/')) {
    const [ipPart, prefixPart] = raw.split('/');
    const base = parseIpv4ToInt(ipPart);
    const prefix = Number(prefixPart);
    if (base === null || !Number.isInteger(prefix) || prefix < 0 || prefix > 32) {
      return { ok: false, status: 400, code: 'INVALID_INPUT', message: 'IP 网段格式无效，例如 192.168.31.0/24' };
    }
    const mask = prefix === 0 ? 0 : (0xffffffff << (32 - prefix)) >>> 0;
    const net = (base & mask) >>> 0;
    const bcast = (net | (~mask >>> 0)) >>> 0;
    if (!isDemoRfc1918Int(net) || !isDemoRfc1918Int(bcast)) {
      return { ok: false, status: 403, code: 'RTSP_HOST_DENIED', message: '仅允许扫描局域网 RFC1918 私有 IPv4 地址段' };
    }
    const total = Math.pow(2, 32 - prefix);
    const count = prefix >= 31 ? total : Math.max(0, total - 2);
    if (count > 254) {
      return { ok: false, status: 400, code: 'ONVIF_RANGE_TOO_LARGE', message: '单次 IP 段扫描最多支持 254 个主机，请缩小范围' };
    }
    return { ok: true, count };
  }
  if (raw.includes('-')) {
    const [left, right] = raw.split('-').map((s) => s.trim());
    const startInt = parseIpv4ToInt(left);
    if (startInt === null) {
      return { ok: false, status: 400, code: 'INVALID_INPUT', message: '起始 IPv4 地址无效' };
    }
    let endInt: number | null = null;
    if (/^\d{1,3}$/.test(right)) {
      const oct = Number(right);
      if (oct >= 0 && oct <= 255) {
        const prefix = left.split('.').slice(0, 3).join('.');
        endInt = parseIpv4ToInt(`${prefix}.${oct}`);
      }
    } else {
      endInt = parseIpv4ToInt(right);
    }
    if (endInt === null) {
      return { ok: false, status: 400, code: 'INVALID_INPUT', message: '结束 IPv4 地址无效' };
    }
    if (!isDemoRfc1918Int(startInt) || !isDemoRfc1918Int(endInt)) {
      return { ok: false, status: 403, code: 'RTSP_HOST_DENIED', message: '仅允许扫描局域网 RFC1918 私有 IPv4 地址段' };
    }
    if (endInt < startInt) {
      return { ok: false, status: 400, code: 'INVALID_INPUT', message: '结束 IP 地址不能小于起始 IP 地址' };
    }
    const count = endInt - startInt + 1;
    if (count > 254) {
      return { ok: false, status: 400, code: 'ONVIF_RANGE_TOO_LARGE', message: '单次 IP 段扫描最多支持 254 个主机，请缩小范围' };
    }
    return { ok: true, count };
  }
  const single = parseIpv4ToInt(raw);
  if (single === null) {
    return { ok: false, status: 400, code: 'INVALID_INPUT', message: 'IP 地址格式无效，请输入私有 IPv4 地址、范围或 CIDR 网段' };
  }
  if (!isDemoRfc1918Int(single)) {
    return { ok: false, status: 403, code: 'RTSP_HOST_DENIED', message: '仅允许扫描局域网 RFC1918 私有 IPv4 地址' };
  }
  return { ok: true, count: 1 };
}

function shanghaiTodayDate(): string {
  try {
    return new Intl.DateTimeFormat('en-CA', {
      timeZone: 'Asia/Shanghai',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
    }).format(new Date());
  } catch {
    return new Date().toISOString().slice(0, 10);
  }
}

function shiftCalendarDate(dateStr: string, deltaDays: number): string {
  return new Date(Date.parse(`${dateStr}T00:00:00Z`) + deltaDays * 86_400_000).toISOString().slice(0, 10);
}

function makeDaySegments(cameraId: string, date: string, audioCodec: string): NvrTimelineSegment[] {
  const slots: Array<[string, string, number]> = [
    ['08:00:00', '08:30:00', 268 * 1024 * 1024],
    ['08:30:00', '09:00:00', 252 * 1024 * 1024],
    ['12:00:00', '12:30:00', 240 * 1024 * 1024],
    ['18:00:00', '18:30:00', 290 * 1024 * 1024],
    ['21:30:00', '22:00:00', 274 * 1024 * 1024],
  ];
  return slots.map(([s, e, size], idx) => ({
    id: `${cameraId}-${date}-seg-${idx + 1}`,
    cameraId,
    startTime: `${date}T${s}+08:00`,
    endTime: `${date}T${e}+08:00`,
    durationSec: 1800,
    fileSize: size,
    videoCodec: cameraId === 'cam-entrance' ? 'hevc' : 'h264',
    audioCodec,
    audioSampleRate: audioCodec === 'aac' ? 16000 : 8000,
    audioChannels: 1,
    finalized: true,
    displayName: `${s.replace(/:/g, '').slice(0, 4)}_${e.replace(/:/g, '').slice(0, 4)}.mp4`,
    playUrl: `recordings/${cameraId}-${date}-seg-${idx + 1}/file?download=0`,
    aacHlsUrl: `recordings/${cameraId}-${date}-seg-${idx + 1}/aac/index.m3u8`,
    downloadUrl: `recordings/${cameraId}-${date}-seg-${idx + 1}/file?download=1`,
  }));
}

export class NvrMock implements DemoEndpointHandler {
  private state!: NvrStatePayload;
  private directories: string[] = [];
  private segmentsByKey = new Map<string, NvrTimelineSegment[]>();
  private removedCount = 2;
  private cleanupSeq = 0;
  private cleanupJob: { id: string; status: 'completed'; scanned: number; removed: number } | null = null;
  private cleanupNotice: { id: string; removed: number; runs: number } | null = null;
  private pendingDeleteConfirmation: { cameraId: string; id: string } | null = null;
  private bulkDeletePreviewCount = 0;
  private readonly onNotify?: (payload: Record<string, unknown>) => void;

  constructor(onNotify?: (payload: Record<string, unknown>) => void) {
    this.onNotify = onNotify;
    this.reset();
  }

  reset(): void {
    this.directories = [
      '/nas/pool0/u10001/data/NVR_Recordings',
      '/nas/pool0/u10001/data/Media',
      '/nas/pool0/u10001/data/Backups',
    ];
    const today = shanghaiTodayDate();
    const yesterday = shiftCalendarDate(today, -1);
    const cameras: NvrCameraItem[] = [
      {
        id: 'cam-entrance',
        name: '玄关门口',
        enabled: true,
        recordingEnabled: true,
        recordingMode: 'continuous',
        motionSensitivity: 'medium',
        recordingRules: [{ id: 'rule-day', name: '全天看护', weekdays: [1, 2, 3, 4, 5, 6, 7], start: '00:00', end: '24:00' }],
        online: true,
        recording: true,
        archiveChannel: 1,
        archiveDirectory: '/nas/pool0/u10001/data/NVR_Recordings/ch01_玄关门口',
        archiveLayoutAvailable: true,
        mainUrlMasked: 'rtsp://192.168.31.120:554/***',
        subUrlMasked: 'rtsp://192.168.31.120:554/***',
        hasMainCredentials: true,
        hasSubCredentials: true,
        audioEnabled: true,
        probed: {
          probedAt: '2026-12-01T08:00:00Z',
          main: { available: true, videoCodec: 'hevc', width: 2560, height: 1440, fps: 20, audioCodec: 'pcm_alaw', audioSampleRate: 8000, audioChannels: 1, error: null },
          sub: { available: true, videoCodec: 'h264', width: 640, height: 360, fps: 15, audioCodec: 'pcm_alaw', audioSampleRate: 8000, audioChannels: 1, error: null },
          error: null,
        },
      },
      {
        id: 'cam-living',
        name: '客厅全景',
        enabled: true,
        recordingEnabled: true,
        recordingMode: 'motion',
        motionSensitivity: 'high',
        motionListening: true,
        retentionDays: 14,
        online: true,
        recording: false,
        archiveChannel: 2,
        archiveDirectory: '/nas/pool0/u10001/data/NVR_Recordings/ch02_客厅全景',
        archiveLayoutAvailable: true,
        mainUrlMasked: 'rtsp://192.168.31.121:554/***',
        subUrlMasked: 'rtsp://192.168.31.121:554/***',
        hasMainCredentials: true,
        hasSubCredentials: true,
        audioEnabled: true,
        probed: {
          probedAt: '2026-12-01T08:00:00Z',
          main: { available: true, videoCodec: 'h264', width: 1920, height: 1080, fps: 25, audioCodec: 'aac', audioSampleRate: 16000, audioChannels: 1, error: null },
          sub: { available: true, videoCodec: 'h264', width: 640, height: 360, fps: 15, audioCodec: 'aac', audioSampleRate: 16000, audioChannels: 1, error: null },
          error: null,
        },
      },
      {
        id: 'cam-yard',
        name: '车库北院',
        enabled: true,
        recordingEnabled: true,
        recordingMode: 'continuous',
        online: true,
        recording: true,
        archiveChannel: 3,
        archiveDirectory: '/nas/pool0/u10001/data/NVR_Recordings/ch03_车库北院',
        archiveLayoutAvailable: true,
        mainUrlMasked: 'rtsp://192.168.31.122:554/***',
        subUrlMasked: '',
        hasMainCredentials: true,
        hasSubCredentials: false,
        audioEnabled: false,
        probed: {
          probedAt: '2026-12-01T08:00:00Z',
          main: { available: true, videoCodec: 'h264', width: 2560, height: 1440, fps: 20, audioCodec: null, audioSampleRate: null, audioChannels: null, error: null },
          sub: { available: false, videoCodec: null, width: null, height: null, fps: null, audioCodec: null, audioSampleRate: null, audioChannels: null, error: null },
          error: null,
        },
      },
    ];

    this.state = {
      deviceTimeZone: 'Asia/Shanghai',
      engine: {
        status: 'running',
        pid: 24810,
        uptimeSec: 5 * 86400 + 3600 * 4,
        version: 'v0.15.0-xmhub',
        rssBytes: 68 * 1024 * 1024,
        cpuPercent: 4.6,
        lastError: '',
        poolReady: true,
        storageConfigured: true,
        recordingCount: 30,
        activeCameraCount: 3,
      },
      storage: {
        recordingDir: '/nas/pool0/u10001/data/NVR_Recordings',
        poolRoot: '/nas/pool0/u10001/data',
        poolReady: true,
        poolTotalBytes: 16 * 1024 * 1024 * 1024 * 1024,
        poolFreeBytes: 8.2 * 1024 * 1024 * 1024 * 1024,
        recordingsBytes: 412 * 1024 * 1024 * 1024,
        retentionDays: 30,
        maxArchiveGb: 500,
        diskThresholdPercent: 85,
        diskThresholdNotice: '录像超过保留天数或数据池达到使用阈值时，引擎会清理专用录像库内的录像。',
        deviceTimeZone: 'Asia/Shanghai',
        segmentSeconds: 60,
        archiveLayoutAvailable: true,
      },
      alerts: { ...DEFAULT_NVR_ALERTS_CONFIG },
      cameras,
      capabilities: {
        hasFfmpeg: true,
        ffmpegVersion: '6.1.1',
        mediaBasePath: '/demo/nvr/media/',
        downloadBridge: {
          androidNormalDownload: false,
          windowsMicroApp: false,
          browserHttp: true,
        },
        officialIpcNotice: '仅管理机主添加的 RTSP 摄像机，米家摄像机由原厂应用管理。',
      },
      legacyShm: {
        count: 0,
        files: [],
      },
    };

    this.segmentsByKey.clear();
    for (const cam of cameras) {
      const codec = cam.id === 'cam-entrance' ? 'pcm_alaw' : 'aac';
      this.segmentsByKey.set(`${cam.id}|${today}`, makeDaySegments(cam.id, today, codec));
      this.segmentsByKey.set(`${cam.id}|${yesterday}`, makeDaySegments(cam.id, yesterday, codec));
    }
    this.removedCount = 2;
    this.cleanupSeq = 0;
    this.cleanupJob = null;
    this.cleanupNotice = null;
    this.pendingDeleteConfirmation = null;
    this.bulkDeletePreviewCount = 0;
  }

  private getCameraSegments(cameraId: string): NvrTimelineSegment[] {
    const all: NvrTimelineSegment[] = [];
    for (const [key, segs] of this.segmentsByKey.entries()) {
      if (key.startsWith(`${cameraId}|`)) {
        all.push(...segs);
      }
    }
    return all.sort((a, b) => Date.parse(a.startTime) - Date.parse(b.startTime));
  }

  handle(req: DemoRequestContext): Response {
    const p = req.path;
    if (p === '/api/state' && req.method === 'GET') {
      return okJson({ ...this.state });
    }
    if (p === '/api/media/session' && req.method === 'POST') {
      return okJson({
        expiresAt: Math.floor(Date.now() / 1000) + 900,
        ttlSec: 900,
        mediaBasePath: '/demo/nvr/media/',
      });
    }
    if (p === '/api/storage/time-zones' && req.method === 'GET') {
      return okJson({
        timeZones: ['Asia/Shanghai', 'Asia/Hong_Kong', 'Asia/Tokyo', 'Europe/London', 'America/New_York', 'UTC'],
      });
    }
    if (p === '/api/storage/legacy-shm/clear' && req.method === 'POST') {
      const nextLegacyShm = { count: 0, files: [] };
      this.state = { ...this.state, legacyShm: nextLegacyShm };
      return okJson({ cleared: 0, legacyShm: nextLegacyShm });
    }
    if (p === '/api/storage/dirs') {
      if (req.method === 'GET') {
        return okJson({ directories: this.directories });
      }
      if (req.method === 'POST') {
        const body = req.bodyJson<{ parent?: string; parentPath?: string; name?: unknown }>();
        const parent =
          String(body.parentPath || body.parent || '/nas/pool0/u10001/data').replace(/\/+$/, '') ||
          '/nas/pool0/u10001/data';
        const validated = validateDemoCreateSubfolder(parent, body.name, this.directories);
        if (!validated.ok) return validated.response;
        const created = validated.nextPath;
        if (!this.directories.includes(created)) {
          this.directories = [created, ...this.directories];
        }
        return okJson({ path: created, directories: this.directories });
      }
    }
    if (p === '/api/storage/config' && req.method === 'POST') {
      const body = req.bodyJson<Record<string, unknown>>();
      const rawMaxGb = body.maxArchiveGb;
      const nextMaxGb =
        rawMaxGb === undefined
          ? this.state.storage.maxArchiveGb ?? null
          : rawMaxGb === null || Number(rawMaxGb) === 0
            ? null
            : Number(rawMaxGb);
      this.state.storage = {
        ...this.state.storage,
        recordingDir: String(body.recordingDir ?? this.state.storage.recordingDir),
        retentionDays: Number(body.retentionDays ?? this.state.storage.retentionDays),
        maxArchiveGb: nextMaxGb,
        diskThresholdPercent: Number(body.diskThresholdPercent ?? this.state.storage.diskThresholdPercent),
        segmentSeconds: Number(body.segmentSeconds ?? this.state.storage.segmentSeconds),
        deviceTimeZone: String(body.deviceTimeZone ?? this.state.storage.deviceTimeZone),
      };
      this.state.deviceTimeZone = this.state.storage.deviceTimeZone;
      return okJson({ storage: this.state.storage });
    }
    if (p === '/api/alerts/config') {
      if (req.method === 'GET') {
        return okJson({ alerts: this.state.alerts ?? { ...DEFAULT_NVR_ALERTS_CONFIG } });
      }
      if (req.method === 'POST') {
        const body = req.bodyJson<Partial<NvrAlertsConfig>>();
        const prev = this.state.alerts ?? { ...DEFAULT_NVR_ALERTS_CONFIG };
        const webhookUrl = String(body.webhookUrl ?? prev.webhookUrl ?? '').trim();
        if (webhookUrl) {
          try {
            const parsed = new URL(webhookUrl);
            const host = parsed.hostname.toLowerCase();
            if (
              (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') ||
              host === 'localhost' ||
              host === '127.0.0.1' ||
              host === '::1' ||
              host === '169.254.169.254' ||
              host.endsWith('.internal')
            ) {
              return errorResponse('Webhook 地址不安全或不被支持（禁止回环、链路本地及元数据地址）', 400);
            }
          } catch {
            return errorResponse('Webhook 地址格式无效', 400);
          }
        }
        const nextAlerts: NvrAlertsConfig = {
          enabled: body.enabled ?? prev.enabled,
          engineExit: body.engineExit ?? prev.engineExit,
          cameraOffline: body.cameraOffline ?? prev.cameraOffline,
          motionDetected: body.motionDetected ?? prev.motionDetected,
          storageQuota: body.storageQuota ?? prev.storageQuota,
          cooldownMinutes: Number(body.cooldownMinutes ?? prev.cooldownMinutes) || 5,
          webhookUrl,
        };
        this.state.alerts = nextAlerts;
        return okJson({ alerts: nextAlerts });
      }
    }
    if (p === '/api/engine/action' && req.method === 'POST') {
      const body = req.bodyJson<{ action?: 'start' | 'restart' | 'stop' }>();
      const action = body.action ?? 'restart';
      const nextEngine: NvrEngineState = {
        ...this.state.engine,
        status: action === 'stop' ? 'stopped' : 'running',
        pid: action === 'stop' ? null : 24810,
        activeCameraCount: action === 'stop' ? 0 : this.state.cameras.filter((c) => c.enabled).length,
      };
      this.state.engine = nextEngine;
      this.state.cameras = this.state.cameras.map((cam) => {
        const online = action !== 'stop' && cam.enabled;
        return { ...cam, online, recording: online && cam.recordingEnabled && cam.recordingMode !== 'motion' };
      });
      return okJson({ engine: this.state.engine });
    }
    if (p === '/api/cameras/discover' && req.method === 'POST') {
      const body = req.bodyJson<{ mode?: 'lan' | 'range' | 'auto'; ipRange?: string }>();
      const mode = body.mode ?? 'lan';
      if (mode !== 'lan' && mode !== 'range' && mode !== 'auto') {
        return errorResponse('发现模式须为 lan、range 或 auto', 400, { errorCode: 'INVALID_INPUT' });
      }
      let scannedHosts = 0;
      if (mode === 'range' || (body.ipRange && body.ipRange.trim())) {
        const raw = String(body.ipRange ?? '').trim();
        const checked = validateDemoRfc1918Range(raw);
        if (!checked.ok) {
          return errorResponse(checked.message, checked.status, { errorCode: checked.code });
        }
        scannedHosts = checked.count;
      }
      const existingByIp = new Map<string, NvrCameraItem>();
      for (const cam of this.state.cameras) {
        const m = cam.mainUrlMasked.match(/^rtsps?:\/\/([0-9.]+)/);
        if (m) existingByIp.set(m[1], cam);
      }
      const source = mode === 'range' ? 'ip-scan' : 'ws-discovery';
      const catalog = [
        {
          id: 'urn:uuid:demo-onvif-120',
          ip: '192.168.31.120',
          port: 80,
          xaddr: 'http://192.168.31.120:80/onvif/device_service',
          name: 'Hikvision DS-2CD2143G2',
          manufacturer: 'Hikvision',
          model: 'DS-2CD2143G2',
          hardware: 'DS-2CD2143G2',
        },
        {
          id: 'urn:uuid:demo-onvif-126',
          ip: '192.168.31.126',
          port: 8000,
          xaddr: 'http://192.168.31.126:8000/onvif/device_service',
          name: 'TP-LINK IPC44AW',
          manufacturer: 'TP-LINK',
          model: 'IPC44AW',
          hardware: 'IPC44AW',
        },
        {
          id: 'urn:uuid:demo-onvif-128',
          ip: '192.168.31.128',
          port: 80,
          xaddr: 'http://192.168.31.128:80/onvif/device_service',
          name: 'Dahua IPC-HDW2449T',
          manufacturer: 'Dahua',
          model: 'IPC-HDW2449T',
          hardware: 'IPC-HDW2449T',
        },
      ];
      const devices = catalog.map((item) => {
        const existing = existingByIp.get(item.ip);
        return {
          ...item,
          source,
          alreadyAdded: Boolean(existing),
          existingCameraId: existing?.id ?? null,
          existingCameraName: existing?.name ?? null,
        };
      });
      return okJson({ mode, scannedHosts, devices });
    }
    if (p === '/api/cameras/onvif-resolve' && req.method === 'POST') {
      const body = req.bodyJson<{ xaddr?: string; username?: string; password?: string }>();
      const xaddr = String(body.xaddr ?? '').trim();
      const match = xaddr.match(/^https?:\/\/([0-9.]+)(?::(\d+))?/);
      if (!match) {
        return errorResponse('请输入有效的 ONVIF HTTP 或 HTTPS 服务地址', 400, { errorCode: 'INVALID_INPUT' });
      }
      const ip = match[1];
      const port = Number(match[2] || (xaddr.startsWith('https://') ? 443 : 80));
      const ipCheck = validateDemoRfc1918Range(ip);
      if (!ipCheck.ok) {
        return errorResponse(ipCheck.message, ipCheck.status, { errorCode: ipCheck.code });
      }
      if (body.password === 'wrong') {
        return errorResponse('摄像机认证失败，请检查 ONVIF 用户名或密码是否正确', 401, { errorCode: 'ONVIF_AUTH_FAILED' });
      }
      const modelMap: Record<string, { manufacturer: string; model: string; mainPath: string; subPath: string }> = {
        '192.168.31.120': {
          manufacturer: 'Hikvision',
          model: 'DS-2CD2143G2',
          mainPath: '/Streaming/Channels/101',
          subPath: '/Streaming/Channels/102',
        },
        '192.168.31.126': {
          manufacturer: 'TP-LINK',
          model: 'IPC44AW',
          mainPath: '/stream1',
          subPath: '/stream2',
        },
        '192.168.31.128': {
          manufacturer: 'Dahua',
          model: 'IPC-HDW2449T',
          mainPath: '/cam/realmonitor?channel=1&subtype=0',
          subPath: '/cam/realmonitor?channel=1&subtype=1',
        },
      };
      const meta = modelMap[ip] ?? {
        manufacturer: 'ONVIF',
        model: `Camera-${ip.split('.').at(-1)}`,
        mainPath: '/stream1',
        subPath: '/stream2',
      };
      return okJson({
        device: {
          ip,
          port,
          xaddr,
          manufacturer: meta.manufacturer,
          model: meta.model,
          firmwareVersion: 'V5.7.13',
          serialNumber: `DEMO-${ip.replace(/\./g, '')}`,
          suggestedName: `${meta.manufacturer} ${meta.model}`,
        },
        mainUrl: `rtsp://${ip}:554${meta.mainPath}`,
        subUrl: `rtsp://${ip}:554${meta.subPath}`,
        profiles: [
          { token: 'Profile_1', name: 'mainStream', videoCodec: 'h265', width: 2560, height: 1440, fps: 20, role: 'main' },
          { token: 'Profile_2', name: 'subStream', videoCodec: 'h264', width: 640, height: 360, fps: 15, role: 'sub' },
        ],
      });
    }
    if (p === '/api/cameras/probe' && req.method === 'POST') {
      return okJson({
        probed: {
          probedAt: new Date().toISOString(),
          main: { available: true, videoCodec: 'h264', width: 2560, height: 1440, fps: 20, audioCodec: 'aac', audioSampleRate: 16000, audioChannels: 1, error: null },
          sub: { available: true, videoCodec: 'h264', width: 640, height: 360, fps: 15, audioCodec: 'aac', audioSampleRate: 16000, audioChannels: 1, error: null },
          error: null,
        },
      });
    }
    if (p === '/api/cameras/save' && req.method === 'POST') {
      const body = req.bodyJson<Record<string, unknown>>();
      const existing = body.id ? this.state.cameras.find((c) => c.id === body.id) : undefined;
      const nextRetentionDays =
        body.retentionDays === undefined
          ? existing?.retentionDays ?? null
          : body.retentionDays === null || body.retentionDays === ''
            ? null
            : Number(body.retentionDays);
      const saved: NvrCameraItem = existing
        ? {
            ...existing,
            name: String(body.name ?? existing.name),
            enabled: body.enabled !== undefined ? Boolean(body.enabled) : existing.enabled,
            recordingEnabled: body.recordingEnabled !== undefined ? Boolean(body.recordingEnabled) : existing.recordingEnabled,
            audioEnabled: body.audioEnabled !== undefined ? Boolean(body.audioEnabled) : existing.audioEnabled,
            retentionDays: nextRetentionDays,
          }
        : {
            id: `cam-${Date.now()}`,
            name: String(body.name || '新添摄像机'),
            enabled: body.enabled !== false,
            recordingEnabled: body.recordingEnabled !== false,
            audioEnabled: body.audioEnabled !== false,
            retentionDays: nextRetentionDays,
            online: this.state.engine.status === 'running' && body.enabled !== false,
            recording: this.state.engine.status === 'running' && body.recordingEnabled !== false,
            mainUrlMasked: (() => {
              const m = String(body.mainUrl || '').match(/^(rtsps?:\/\/[^/]+)/);
              return m ? `${m[1]}/***` : 'rtsp://192.168.31.188:554/***';
            })(),
            subUrlMasked: body.subUrl
              ? (() => {
                  const m = String(body.subUrl).match(/^(rtsps?:\/\/[^/]+)/);
                  return m ? `${m[1]}/***` : 'rtsp://192.168.31.188:554/***';
                })()
              : '',
            hasMainCredentials: true,
            hasSubCredentials: false,
            probed: {
              probedAt: new Date().toISOString(),
              main: { available: true, videoCodec: 'h264', width: 1920, height: 1080, fps: 20, audioCodec: 'aac', audioSampleRate: 16000, audioChannels: 1, error: null },
              sub: { available: false, videoCodec: null, width: null, height: null, fps: null, audioCodec: null, audioSampleRate: null, audioChannels: null, error: null },
              error: null,
            },
          };
      if (existing) {
        this.state.cameras = this.state.cameras.map((c) => (c.id === saved.id ? saved : c));
      } else {
        this.state.cameras.push(saved);
      }
      return okJson({ camera: saved });
    }
    if (p === '/api/cameras/toggle' && req.method === 'POST') {
      const body = req.bodyJson<{ id?: string; recordingEnabled?: boolean; audioEnabled?: boolean }>();
      const cam = this.state.cameras.find((c) => c.id === body.id);
      if (!cam) return errorResponse('摄像机不存在', 404);
      if (body.recordingEnabled !== undefined) cam.recordingEnabled = body.recordingEnabled;
      if (body.audioEnabled !== undefined) cam.audioEnabled = body.audioEnabled;
      cam.recording = this.state.engine.status === 'running' && cam.online && cam.recordingEnabled;
      return okJson({ camera: cam });
    }
    if (p === '/api/cameras/reprobe' && req.method === 'POST') {
      const body = req.bodyJson<{ id?: string }>();
      const cam = this.state.cameras.find((c) => c.id === body.id);
      if (!cam) return errorResponse('摄像机不存在', 404);
      cam.probed = { ...cam.probed, probedAt: new Date().toISOString() };
      return okJson({ camera: cam });
    }
    if (p === '/api/cameras/delete' && req.method === 'POST') {
      const body = req.bodyJson<{ id?: string }>();
      this.state.cameras = this.state.cameras.filter((c) => c.id !== body.id);
      return okJson({ id: body.id });
    }
    if (p === '/api/cameras/recording-mode' && req.method === 'POST') {
      const body = req.bodyJson<{ cameraId?: string; recordingMode?: 'continuous' | 'motion'; motionSensitivity?: 'low' | 'medium' | 'high' }>();
      const cam = this.state.cameras.find((c) => c.id === body.cameraId);
      if (!cam) return errorResponse('摄像机不存在', 404);
      if (body.recordingMode) cam.recordingMode = body.recordingMode;
      if (body.motionSensitivity) cam.motionSensitivity = body.motionSensitivity;
      return okJson({ camera: cam });
    }
    if (p.startsWith('/api/cameras/recording-rules/') && req.method === 'POST') {
      const action = p.endsWith('/delete') ? 'delete' : 'save';
      const body = req.bodyJson<{ cameraId?: string; id?: string; name?: string; weekdays?: number[]; start?: string; end?: string }>();
      const cam = this.state.cameras.find((c) => c.id === body.cameraId);
      if (!cam) return errorResponse('摄像机不存在', 404);
      const existing = cam.recordingRules ?? [];
      if (action === 'delete') {
        cam.recordingRules = existing.filter((r) => r.id !== body.id);
      } else {
        const nextRule: NvrRecordingRule = {
          id: body.id || `rule-${Date.now()}`,
          name: String(body.name || '规则'),
          weekdays: Array.isArray(body.weekdays) ? body.weekdays : [1, 2, 3, 4, 5],
          start: String(body.start || '00:00'),
          end: String(body.end || '24:00'),
        };
        cam.recordingRules = body.id ? existing.map((r) => (r.id === body.id ? nextRule : r)) : [...existing, nextRule];
      }
      return okJson({ camera: cam });
    }
    if (p === '/api/recordings/bounds' && req.method === 'GET') {
      const cameraId = req.searchParams.get('cameraId') ?? '';
      const segs = this.getCameraSegments(cameraId);
      const today = shanghaiTodayDate();
      return okJson({
        firstStart: segs[0]?.startTime ?? null,
        lastEnd: segs.at(-1)?.endTime ?? null,
        deviceToday: today,
        deviceTimeZone: this.state.deviceTimeZone || 'Asia/Shanghai',
        deviceUtcOffsetMinutes: 480,
      });
    }
    if (p === '/api/recordings/days' && req.method === 'GET') {
      const cameraId = req.searchParams.get('cameraId') ?? '';
      const month = req.searchParams.get('month') ?? '';
      const today = shanghaiTodayDate();
      const days: string[] = [];
      for (const [key, segs] of this.segmentsByKey.entries()) {
        if (!segs.length || !key.startsWith(`${cameraId}|`)) continue;
        const day = key.split('|')[1];
        if (!month || day.startsWith(month)) days.push(day);
      }
      return okJson({
        cameraId,
        month,
        days: days.sort(),
        deviceToday: today,
        deviceTimeZone: 'Asia/Shanghai',
        deviceUtcOffsetMinutes: 480,
      });
    }
    if (p === '/api/recordings/coverage' && req.method === 'GET') {
      const cameraId = req.searchParams.get('cameraId') ?? '';
      const fromMs = Date.parse(req.searchParams.get('from') ?? '') || 0;
      const toMs = Date.parse(req.searchParams.get('to') ?? '') || Number.MAX_SAFE_INTEGER;
      const segs = this.getCameraSegments(cameraId).filter(
        (s) => Date.parse(s.endTime) > fromMs && Date.parse(s.startTime) < toMs,
      );
      const cam = this.state.cameras.find((c) => c.id === cameraId);
      const motionEvents =
        cam?.recordingMode === 'motion'
          ? segs.map((s) => ({
              startTime: s.startTime,
              endTime: new Date(Math.min(Date.parse(s.endTime), Date.parse(s.startTime) + 5 * 60_000)).toISOString(),
            }))
          : [];
      return okJson({
        coverage: segs.map((s) => ({ startTime: s.startTime, endTime: s.endTime })),
        motionEvents,
      });
    }
    if (p === '/api/recordings/locate' && req.method === 'GET') {
      const cameraId = req.searchParams.get('cameraId') ?? '';
      const fromMs = Date.parse(req.searchParams.get('from') ?? '') || 0;
      const hit = this.getCameraSegments(cameraId).find((s) => Date.parse(s.endTime) > fromMs) ?? null;
      return okJson({ segment: hit });
    }
    if (p === '/api/recordings/list' && req.method === 'GET') {
      const cameraId = req.searchParams.get('cameraId') ?? '';
      const date = req.searchParams.get('date') || shanghaiTodayDate();
      const page = Math.max(1, Number(req.searchParams.get('page') ?? '1'));
      const pageSize = Math.max(1, Number(req.searchParams.get('pageSize') ?? '20'));
      const hour = req.searchParams.get('hour');
      const minute = req.searchParams.get('minute');
      const raw = this.segmentsByKey.get(`${cameraId}|${date}`) ?? [];
      const filtered = raw.filter((seg) => {
        const hhmm = seg.startTime.slice(11, 16);
        if (hour && hhmm.slice(0, 2) !== hour.padStart(2, '0')) return false;
        if (minute && hhmm.slice(3, 5) !== minute.padStart(2, '0')) return false;
        return true;
      });
      return okJson({
        segments: filtered.slice((page - 1) * pageSize, page * pageSize),
        total: filtered.length,
        page,
        totalPages: Math.max(1, Math.ceil(filtered.length / pageSize)),
        from: `${date}T00:00:00+08:00`,
        to: `${date}T23:59:59+08:00`,
        deviceTimeZone: 'Asia/Shanghai',
      });
    }
    if (p === '/api/recordings/prepare-playback' && req.method === 'POST') {
      const body = req.bodyJson<{ cameraId?: string; from?: string }>();
      const cameraId = body.cameraId ?? 'cam-entrance';
      const fromMs = Date.parse(body.from ?? '') || 0;
      const seg = this.getCameraSegments(cameraId).find((s) => Date.parse(s.endTime) > fromMs);
      if (!seg) return errorResponse('该时段无录像', 404);
      const jobId = `vod-${Date.now()}`;
      return okJson({
        jobId,
        state: 'ready',
        mediaUrl: seg.aacHlsUrl || seg.playUrl,
        entries: [{ recordingId: seg.id, startTime: seg.startTime, endTime: seg.endTime, mediaStartSec: 0, mediaEndSec: seg.durationSec }],
        resumeFrom: seg.endTime,
      });
    }
    if (p === '/api/recordings/prepare-export' && req.method === 'POST') {
      const body = req.bodyJson<{ from?: string; to?: string }>();
      return okJson({
        jobId: `exp-${Date.now()}`,
        state: 'ready',
        actualRange: { from: body.from ?? '', to: body.to ?? '' },
        gaps: [],
        overlaps: [],
        download: {
          fileServicePath: '/nas/pool0/u10001/data/NVR_Recordings/export.mp4',
          filename: `nvr-export-${shanghaiTodayDate()}.mp4`,
          size: 48_000_000,
          mtime: Date.now(),
          mimeType: 'video/mp4',
          browserDownloadUrl: '/demo/nvr/media/export.mp4',
        },
      });
    }
    if (p === '/api/recordings/prepare-download' && req.method === 'POST') {
      const body = req.bodyJson<{ recordingId?: string }>();
      return okJson({
        fileServicePath: `/nas/pool0/u10001/data/NVR_Recordings/${body.recordingId ?? 'rec'}.mp4`,
        filename: `${body.recordingId ?? 'recording'}.mp4`,
        size: 256_000_000,
        mtime: Date.now(),
        mimeType: 'video/mp4',
        browserDownloadUrl: `/demo/nvr/media/recordings/${encodeURIComponent(body.recordingId ?? 'rec')}/file?download=1`,
      });
    }
    if (p === '/api/recordings/cancel-preparation' && req.method === 'POST') {
      return okJson();
    }
    if (p === '/api/recordings/delete-request' && req.method === 'POST') {
      const body = req.bodyJson<{ cameraId?: string; recordingId?: string }>();
      this.pendingDeleteConfirmation = { cameraId: body.cameraId ?? '', id: body.recordingId ?? '' };
      return okJson({ confirmationId: `del-${Date.now()}` });
    }
    if (p === '/api/recordings/delete-confirm' && req.method === 'POST') {
      const target = this.pendingDeleteConfirmation;
      if (target) {
        for (const [k, segs] of this.segmentsByKey.entries()) {
          if (k.startsWith(`${target.cameraId}|`)) {
            this.segmentsByKey.set(
              k,
              segs.filter((s) => s.id !== target.id),
            );
          }
        }
        this.pendingDeleteConfirmation = null;
      }
      return okJson({ deleted: true });
    }
    if (p === '/api/recordings/bulk-delete/count' || p === '/api/recordings/bulk-delete/init') {
      const body = req.bodyJson<{ cameraId?: string; date?: string }>();
      const list = this.segmentsByKey.get(`${body.cameraId ?? ''}|${body.date ?? ''}`) ?? [];
      this.bulkDeletePreviewCount = list.length;
      return okJson({
        count: list.length,
        challenge: p.endsWith('/init')
          ? { challengeId: `bulk-${Date.now()}`, nonce: 'n', issuedAtMs: Date.now(), minDelaySec: 3, ttlSec: 300 }
          : undefined,
      });
    }
    if (p === '/api/recordings/bulk-delete/confirm') {
      return okJson({ confirmed: true });
    }
    if (p === '/api/recordings/bulk-delete/submit') {
      return okJson({ count: this.bulkDeletePreviewCount });
    }
    if (p === '/api/recordings/bulk-delete/cancel') {
      return okJson();
    }
    if (p === '/api/snapshots/prepare-download' && req.method === 'POST') {
      const rawName = (req.searchParams.get('filename') || 'nvr-snapshot.png')
        // eslint-disable-next-line no-control-regex -- sanitize ASCII control characters in filenames
        .replace(/[<>:"/\\|?*\x00-\x1f]/g, '_')
        .trim();
      const base = rawName.toLowerCase().endsWith('.png') ? rawName : `${rawName || 'nvr-snapshot'}.png`;
      return okJson({
        fileServicePath: `/pool0/data/PluginHub-Exports/nvr-snapshots/${base}`,
        filename: base,
        size: Math.max(1024, req.bodyBytesLength || 0),
        mtime: Math.floor(Date.now() / 1000),
        mimeType: 'image/png',
        browserDownloadUrl: '',
      });
    }
    if (p === '/api/recordings/missing-cleanup/status' && req.method === 'GET') {
      return okJson({ job: this.cleanupJob, notice: this.cleanupNotice });
    }
    if (p === '/api/recordings/missing-cleanup/start' && req.method === 'POST') {
      const body = req.bodyJson<{ confirmed?: unknown }>();
      if (body.confirmed !== true) {
        return errorResponse('请先确认清理失效记录', 400);
      }
      const cleanupId = `cl-${Date.now()}-${++this.cleanupSeq}`;
      const prev = this.cleanupNotice;
      this.cleanupJob = { id: cleanupId, status: 'completed', scanned: 24, removed: this.removedCount };
      this.cleanupNotice = {
        id: cleanupId,
        removed: (prev?.removed ?? 0) + this.removedCount,
        runs: (prev?.runs ?? 0) + 1,
      };
      this.onNotify?.({
        id: `nvr:missing-cleanup:${cleanupId}`,
        ownerPluginId: 'nvr',
        ownerLabel: '摄像头录像',
        title: '清理失效录像记录',
        status: 'succeeded',
        stage: '已完成',
        progressMode: 'determinate',
        percent: 100,
        detail: `已清除 ${this.removedCount} 条失效录像记录`,
        testId: 'nvr-missing-notice',
      });
      return okJson({
        job: this.cleanupJob,
        notice: this.cleanupNotice,
      });
    }
    if (p === '/api/recordings/missing-cleanup/dismiss' && req.method === 'POST') {
      const { jobId } = req.bodyJson<{ jobId?: unknown }>();
      if (typeof jobId !== 'string' || !jobId.trim()) {
        return errorResponse('需要清理任务编号', 400);
      }
      if (this.cleanupNotice?.id === jobId) {
        this.cleanupNotice = null;
      }
      if (this.cleanupJob?.id === jobId) {
        this.cleanupJob = null;
      }
      return okJson({ job: this.cleanupJob, notice: this.cleanupNotice });
    }
    return errorResponse(`Unsupported nvr endpoint: ${req.method} ${p}`, 404);
  }
}
