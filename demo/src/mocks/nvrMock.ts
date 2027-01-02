import {
  DEFAULT_NVR_ALERTS_CONFIG,
  type NvrAlertsConfig,
  type NvrCameraItem,
  type NvrRecordingRule,
  type NvrStatePayload,
  type NvrTimelineSegment,
} from '../../../frontend/src/lib/nvrState';
import {
  dispatchRoutes,
  errorResponse,
  handleDirectoryMkdir,
  okResponse,
  type DemoEndpointHandler,
  type DemoRequestContext,
} from './types';

function shanghaiToday(): string {
  try {
    return new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit' }).format(new Date());
  } catch {
    return new Date().toISOString().slice(0, 10);
  }
}

function makeDaySegments(cameraId: string, date: string, audioCodec: string): NvrTimelineSegment[] {
  return [
    ['08:00:00', '08:30:00', 268],
    ['12:00:00', '12:30:00', 240],
    ['18:00:00', '18:30:00', 290],
    ['21:30:00', '22:00:00', 274],
  ].map(([s, e, mb], idx) => ({
    id: `${cameraId}-${date}-seg-${idx + 1}`, cameraId,
    startTime: `${date}T${s}+08:00`, endTime: `${date}T${e}+08:00`, durationSec: 1800,
    fileSize: Number(mb) * 1024 * 1024, videoCodec: cameraId === 'cam-entrance' ? 'hevc' : 'h264',
    audioCodec, audioSampleRate: audioCodec === 'aac' ? 16000 : 8000, audioChannels: 1, finalized: true,
    displayName: `${String(s).replace(/:/g, '').slice(0, 4)}_${String(e).replace(/:/g, '').slice(0, 4)}.mp4`,
    playUrl: `recordings/${cameraId}-${date}-seg-${idx + 1}/file?download=0`,
    aacHlsUrl: `recordings/${cameraId}-${date}-seg-${idx + 1}/aac/index.m3u8`,
    downloadUrl: `recordings/${cameraId}-${date}-seg-${idx + 1}/file?download=1`,
  }));
}

const ONVIF_CATALOG = [
  { id: 'urn:uuid:demo-onvif-120', ip: '192.168.31.120', port: 80, xaddr: 'http://192.168.31.120:80/onvif/device_service', name: 'Hikvision DS-2CD2143G2', manufacturer: 'Hikvision', model: 'DS-2CD2143G2', hardware: 'DS-2CD2143G2' },
  { id: 'urn:uuid:demo-onvif-126', ip: '192.168.31.126', port: 8000, xaddr: 'http://192.168.31.126:8000/onvif/device_service', name: 'TP-LINK IPC44AW', manufacturer: 'TP-LINK', model: 'IPC44AW', hardware: 'IPC44AW' },
];

export class NvrMock implements DemoEndpointHandler {
  private state!: NvrStatePayload;
  private directories: string[] = [];
  private segmentsByKey = new Map<string, NvrTimelineSegment[]>();
  private cleanupSeq = 0;
  private cleanupJob: { id: string; status: 'completed'; scanned: number; removed: number } | null = null;
  private cleanupNotice: { id: string; removed: number; runs: number } | null = null;
  private pendingDelete: { cameraId: string; id: string } | null = null;
  private bulkCount = 0;
  private readonly onNotify?: (payload: Record<string, unknown>) => void;

  constructor(onNotify?: (payload: Record<string, unknown>) => void) {
    this.onNotify = onNotify;
    this.reset();
  }

  reset(): void {
    this.directories = ['/nas/pool0/u10001/data/NVR_Recordings', '/nas/pool0/u10001/data/Media', '/nas/pool0/u10001/data/Backups'];
    const today = shanghaiToday();
    const yesterday = new Date(Date.parse(`${today}T00:00:00Z`) - 86_400_000).toISOString().slice(0, 10);
    const cameras: NvrCameraItem[] = [
      {
        id: 'cam-entrance', name: '玄关门口', enabled: true, recordingEnabled: true, recordingMode: 'continuous',
        motionSensitivity: 'medium', recordingRules: [{ id: 'rule-day', name: '全天看护', weekdays: [1, 2, 3, 4, 5, 6, 7], start: '00:00', end: '24:00' }],
        online: true, recording: true, archiveChannel: 1, archiveDirectory: '/nas/pool0/u10001/data/NVR_Recordings/ch01_玄关门口',
        archiveLayoutAvailable: true, mainUrlMasked: 'rtsp://192.168.31.120:554/***', subUrlMasked: 'rtsp://192.168.31.120:554/***',
        hasMainCredentials: true, hasSubCredentials: true, audioEnabled: true,
        probed: { probedAt: '2026-12-01T08:00:00Z', main: { available: true, videoCodec: 'hevc', width: 2560, height: 1440, fps: 20, audioCodec: 'pcm_alaw', audioSampleRate: 8000, audioChannels: 1, error: null }, sub: { available: true, videoCodec: 'h264', width: 640, height: 360, fps: 15, audioCodec: 'pcm_alaw', audioSampleRate: 8000, audioChannels: 1, error: null }, error: null },
      },
      {
        id: 'cam-living', name: '客厅全景', enabled: true, recordingEnabled: true, recordingMode: 'motion',
        motionSensitivity: 'high', motionListening: true, retentionDays: 14, online: true, recording: false,
        archiveChannel: 2, archiveDirectory: '/nas/pool0/u10001/data/NVR_Recordings/ch02_客厅全景',
        archiveLayoutAvailable: true, mainUrlMasked: 'rtsp://192.168.31.121:554/***', subUrlMasked: 'rtsp://192.168.31.121:554/***',
        hasMainCredentials: true, hasSubCredentials: true, audioEnabled: true,
        probed: { probedAt: '2026-12-01T08:00:00Z', main: { available: true, videoCodec: 'h264', width: 1920, height: 1080, fps: 25, audioCodec: 'aac', audioSampleRate: 16000, audioChannels: 1, error: null }, sub: { available: true, videoCodec: 'h264', width: 640, height: 360, fps: 15, audioCodec: 'aac', audioSampleRate: 16000, audioChannels: 1, error: null }, error: null },
      },
    ];
    this.state = {
      deviceTimeZone: 'Asia/Shanghai',
      engine: { status: 'running', pid: 24810, uptimeSec: 5 * 86400 + 14400, version: 'v0.15.0-xmhub', rssBytes: 68 * 1024 * 1024, cpuPercent: 4.6, lastError: '', poolReady: true, storageConfigured: true, recordingCount: 16, activeCameraCount: 2 },
      storage: { recordingDir: '/nas/pool0/u10001/data/NVR_Recordings', poolRoot: '/nas/pool0/u10001/data', poolReady: true, poolTotalBytes: 16 * 1024 ** 4, poolFreeBytes: 8.2 * 1024 ** 4, recordingsBytes: 412 * 1024 ** 3, retentionDays: 30, maxArchiveGb: 500, diskThresholdPercent: 85, diskThresholdNotice: '录像超过保留天数或数据池达到使用阈值时，引擎会清理专用录像库内的录像。', deviceTimeZone: 'Asia/Shanghai', segmentSeconds: 60, archiveLayoutAvailable: true },
      alerts: { ...DEFAULT_NVR_ALERTS_CONFIG },
      cameras,
      capabilities: { hasFfmpeg: true, ffmpegVersion: '6.1.1', mediaBasePath: '/demo/nvr/media/', downloadBridge: { androidNormalDownload: false, windowsMicroApp: false, browserHttp: true }, officialIpcNotice: '仅管理机主添加的 RTSP 摄像机，米家摄像机由原厂应用管理。' },
      legacyShm: { count: 0, files: [] },
    };
    this.segmentsByKey.clear();
    for (const cam of cameras) {
      const codec = cam.id === 'cam-entrance' ? 'pcm_alaw' : 'aac';
      this.segmentsByKey.set(`${cam.id}|${today}`, makeDaySegments(cam.id, today, codec));
      this.segmentsByKey.set(`${cam.id}|${yesterday}`, makeDaySegments(cam.id, yesterday, codec));
    }
    this.cleanupSeq = 0; this.cleanupJob = null; this.cleanupNotice = null; this.pendingDelete = null; this.bulkCount = 0;
  }

  private cameraSegments(cameraId: string, from?: string | null, to?: string | null): NvrTimelineSegment[] {
    const start = from ? Date.parse(from) : -Infinity;
    const end = to ? Date.parse(to) : Infinity;
    const out: NvrTimelineSegment[] = [];
    for (const [k, segs] of this.segmentsByKey) if (k.startsWith(`${cameraId}|`)) out.push(...segs);
    return out.filter(s => Date.parse(s.endTime) > start && Date.parse(s.startTime) < end)
      .sort((a, b) => Date.parse(a.startTime) - Date.parse(b.startTime));
  }

  handle(req: DemoRequestContext): Response {
    if (req.method === 'POST' && req.path.startsWith('/api/cameras/recording-rules/')) {
      const b = req.bodyJson<{ cameraId?: string; id?: string; name?: string; weekdays?: number[]; start?: string; end?: string }>();
      const cam = this.state.cameras.find((c) => c.id === b.cameraId);
      if (!cam) return errorResponse('摄像机不存在', 404);
      const existing = cam.recordingRules ?? [];
      if (req.path.endsWith('/delete')) {
        cam.recordingRules = existing.filter((r) => r.id !== b.id);
      } else {
        const rule: NvrRecordingRule = { id: b.id || `rule-${Date.now()}`, name: String(b.name || '规则'), weekdays: Array.isArray(b.weekdays) ? b.weekdays : [1, 2, 3, 4, 5], start: String(b.start || '00:00'), end: String(b.end || '24:00') };
        cam.recordingRules = b.id ? existing.map((r) => (r.id === b.id ? rule : r)) : [...existing, rule];
      }
      return okResponse({ camera: cam });
    }
    return dispatchRoutes(req, {
      'GET /api/state': () => okResponse({ ...this.state }),
      'POST /api/media/session': () => okResponse({ expiresAt: Math.floor(Date.now() / 1000) + 900, ttlSec: 900, mediaBasePath: '/demo/nvr/media/' }),
      'GET /api/storage/time-zones': () => okResponse({ timeZones: ['Asia/Shanghai', 'Asia/Hong_Kong', 'Asia/Tokyo', 'Europe/London', 'America/New_York', 'UTC'] }),
      'POST /api/storage/legacy-shm/clear': () => { this.state.legacyShm = { count: 0, files: [] }; return okResponse({ cleared: 0, legacyShm: this.state.legacyShm }); },
      'GET /api/storage/dirs': () => okResponse({ directories: this.directories }),
      'POST /api/storage/dirs': () => handleDirectoryMkdir(req, this.directories, '/nas/pool0/u10001/data'),
      'POST /api/storage/config': () => {
        const b = req.bodyJson<Record<string, unknown>>();
        this.state.storage = {
          ...this.state.storage,
          recordingDir: String(b.recordingDir ?? this.state.storage.recordingDir),
          retentionDays: Number(b.retentionDays ?? this.state.storage.retentionDays),
          maxArchiveGb: b.maxArchiveGb === undefined ? this.state.storage.maxArchiveGb : (b.maxArchiveGb ? Number(b.maxArchiveGb) : null),
          diskThresholdPercent: Number(b.diskThresholdPercent ?? this.state.storage.diskThresholdPercent),
          segmentSeconds: Number(b.segmentSeconds ?? this.state.storage.segmentSeconds),
          deviceTimeZone: String(b.deviceTimeZone ?? this.state.storage.deviceTimeZone),
        };
        this.state.deviceTimeZone = this.state.storage.deviceTimeZone;
        return okResponse({ storage: this.state.storage });
      },
      'GET /api/alerts/config': () => okResponse({ alerts: this.state.alerts ?? { ...DEFAULT_NVR_ALERTS_CONFIG } }),
      'POST /api/alerts/config': () => {
        const b = req.bodyJson<Partial<NvrAlertsConfig>>();
        const prev = this.state.alerts ?? { ...DEFAULT_NVR_ALERTS_CONFIG };
        const webhookUrl = String(b.webhookUrl ?? prev.webhookUrl ?? '').trim();
        if (webhookUrl) {
          let url: URL;
          try { url = new URL(webhookUrl); } catch { return errorResponse('Webhook 地址格式无效'); }
          if (!['http:', 'https:'].includes(url.protocol) || /^(localhost$|127\.|169\.254\.|\[::1\]$)|\.internal$/.test(url.hostname)) {
            return errorResponse('不支持此 Webhook 地址');
          }
        }
        this.state.alerts = {
          enabled: b.enabled ?? prev.enabled, engineExit: b.engineExit ?? prev.engineExit,
          cameraOffline: b.cameraOffline ?? prev.cameraOffline, motionDetected: b.motionDetected ?? prev.motionDetected,
          storageQuota: b.storageQuota ?? prev.storageQuota, cooldownMinutes: Number(b.cooldownMinutes ?? prev.cooldownMinutes) || 5,
          webhookUrl,
        };
        return okResponse({ alerts: this.state.alerts });
      },
      'POST /api/engine/action': () => {
        const stop = req.bodyJson<{ action?: string }>().action === 'stop';
        this.state.engine = { ...this.state.engine, status: stop ? 'stopped' : 'running', pid: stop ? null : 24810, activeCameraCount: stop ? 0 : this.state.cameras.filter((c) => c.enabled).length };
        this.state.cameras = this.state.cameras.map((cam) => ({ ...cam, online: !stop && cam.enabled, recording: !stop && cam.enabled && cam.recordingEnabled && cam.recordingMode !== 'motion' }));
        return okResponse({ engine: this.state.engine });
      },
      'POST /api/cameras/discover': () => {
        const { mode = 'lan', ipRange = '' } = req.bodyJson<{ mode?: string; ipRange?: string }>();
        const source = mode === 'range' ? 'ip-scan' : 'ws-discovery';
        let scannedHosts = 0;
        let fixtures = ONVIF_CATALOG;
        // Range input only filters the local camera fixtures.
        if (mode === 'range') {
          const range = ipRange.trim().match(/^(\d+\.\d+\.\d+\.)(\d+)(?:\/(\d+)|-(?:(\d+\.\d+\.\d+\.))?(\d+))?$/);
          if (!range || range[4] && range[4] !== range[1] || ipRange.split(/[./-]/).some(n => Number(n) > 255)) {
            return errorResponse('请输入有效的 IPv4 地址或同一网段内的范围');
          }
          const [, subnet, first, prefix, , last] = range;
          if (!/^(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)/.test(subnet)) {
            return errorResponse('仅支持局域网私有地址', 403, { errorCode: 'RTSP_HOST_DENIED' });
          }
          const size = prefix ? 2 ** (32 - Number(prefix)) : 1;
          const start = Math.floor(Number(first) / size) * size;
          const end = last ? Number(last) : start + size - 1;
          scannedHosts = end - start + 1 - (size > 2 ? 2 : 0);
          if (size < 1 || scannedHosts < 1 || scannedHosts > 254) return errorResponse('请将范围限制在 1 至 254 个地址内');
          fixtures = fixtures.filter(({ ip }) => {
            const octet = Number(ip.split('.').pop());
            return ip.startsWith(subnet) && octet >= start && octet <= end;
          });
        }
        const devices = fixtures.map((item) => {
          const existing = this.state.cameras.find((c) => c.mainUrlMasked.includes(item.ip));
          return { ...item, source, alreadyAdded: Boolean(existing), existingCameraId: existing?.id ?? null, existingCameraName: existing?.name ?? null };
        });
        return okResponse({ mode, scannedHosts, devices });
      },
      'POST /api/cameras/onvif-resolve': () => {
        const b = req.bodyJson<{ xaddr?: string; password?: string }>();
        if (b.password === 'wrong') return errorResponse('摄像机认证失败，请检查 ONVIF 用户名或密码', 401, { errorCode: 'ONVIF_AUTH_FAILED' });
        const xaddr = String(b.xaddr ?? 'http://192.168.31.126:8000/onvif/device_service');
        const ip = xaddr.match(/^https?:\/\/([0-9.]+)/)?.[1] ?? '192.168.31.126';
        return okResponse({
          device: { ip, port: 8000, xaddr, manufacturer: 'TP-LINK', model: 'IPC44AW', firmwareVersion: 'V5.7.13', serialNumber: `DEMO-${ip.replace(/\./g, '')}`, suggestedName: 'TP-LINK IPC44AW' },
          mainUrl: `rtsp://${ip}:554/stream1`, subUrl: `rtsp://${ip}:554/stream2`,
          profiles: [
            { token: 'Profile_1', name: 'mainStream', videoCodec: 'h265', width: 2560, height: 1440, fps: 20, role: 'main' },
            { token: 'Profile_2', name: 'subStream', videoCodec: 'h264', width: 640, height: 360, fps: 15, role: 'sub' },
          ],
        });
      },
      'POST /api/cameras/probe': () => okResponse({
        probed: { probedAt: new Date().toISOString(), main: { available: true, videoCodec: 'h264', width: 2560, height: 1440, fps: 20, audioCodec: 'aac', audioSampleRate: 16000, audioChannels: 1, error: null }, sub: { available: true, videoCodec: 'h264', width: 640, height: 360, fps: 15, audioCodec: 'aac', audioSampleRate: 16000, audioChannels: 1, error: null }, error: null },
      }),
      'POST /api/cameras/save': () => {
        const b = req.bodyJson<Record<string, unknown>>();
        const existing = b.id ? this.state.cameras.find((c) => c.id === b.id) : undefined;
        const retentionDays = b.retentionDays === undefined ? (existing?.retentionDays ?? null) : (b.retentionDays ? Number(b.retentionDays) : null);
        const saved: NvrCameraItem = existing
          ? { ...existing, name: String(b.name ?? existing.name), enabled: b.enabled !== undefined ? Boolean(b.enabled) : existing.enabled, recordingEnabled: b.recordingEnabled !== undefined ? Boolean(b.recordingEnabled) : existing.recordingEnabled, audioEnabled: b.audioEnabled !== undefined ? Boolean(b.audioEnabled) : existing.audioEnabled, retentionDays }
          : {
              id: `cam-${Date.now()}`, name: String(b.name || '新添摄像机'), enabled: b.enabled !== false, recordingEnabled: b.recordingEnabled !== false, audioEnabled: b.audioEnabled !== false, retentionDays,
              online: this.state.engine.status === 'running', recording: this.state.engine.status === 'running',
              mainUrlMasked: '', subUrlMasked: '',
              hasMainCredentials: true, hasSubCredentials: false,
              probed: { probedAt: new Date().toISOString(), main: { available: true, videoCodec: 'h264', width: 1920, height: 1080, fps: 20, audioCodec: 'aac', audioSampleRate: 16000, audioChannels: 1, error: null }, sub: { available: false, videoCodec: null, width: null, height: null, fps: null, audioCodec: null, audioSampleRate: null, audioChannels: null, error: null }, error: null },
            };
        for (const field of ['mainUrl', 'subUrl'] as const) {
          if (typeof b[field] !== 'string' || !b[field]) continue;
          try { saved[`${field}Masked`] = `rtsp://${new URL(b[field]).host}/***`; }
          catch { return errorResponse('请输入有效的摄像机地址'); }
        }
        saved.online = this.state.engine.status === 'running' && saved.enabled;
        saved.recording = saved.online && saved.recordingEnabled && saved.recordingMode !== 'motion';
        this.state.cameras = existing ? this.state.cameras.map((c) => (c.id === saved.id ? saved : c)) : [...this.state.cameras, saved];
        return okResponse({ camera: saved });
      },
      'POST /api/cameras/toggle': () => {
        const b = req.bodyJson<{ id?: string; recordingEnabled?: boolean; audioEnabled?: boolean }>();
        const cam = this.state.cameras.find((c) => c.id === b.id);
        if (!cam) return errorResponse('摄像机不存在', 404);
        if (b.recordingEnabled !== undefined) cam.recordingEnabled = b.recordingEnabled;
        if (b.audioEnabled !== undefined) cam.audioEnabled = b.audioEnabled;
        cam.recording = this.state.engine.status === 'running' && cam.online && cam.recordingEnabled;
        return okResponse({ camera: cam });
      },
      'POST /api/cameras/reprobe': () => {
        const cam = this.state.cameras.find((c) => c.id === req.bodyJson<{ id?: string }>().id);
        if (!cam) return errorResponse('摄像机不存在', 404);
        cam.probed = { ...cam.probed, probedAt: new Date().toISOString() };
        return okResponse({ camera: cam });
      },
      'POST /api/cameras/delete': () => {
        const id = req.bodyJson<{ id?: string }>().id;
        this.state.cameras = this.state.cameras.filter((c) => c.id !== id);
        return okResponse({ id });
      },
      'POST /api/cameras/recording-mode': () => {
        const b = req.bodyJson<{ cameraId?: string; recordingMode?: 'continuous' | 'motion'; motionSensitivity?: 'low' | 'medium' | 'high' }>();
        const cam = this.state.cameras.find((c) => c.id === b.cameraId);
        if (!cam) return errorResponse('摄像机不存在', 404);
        if (b.recordingMode) cam.recordingMode = b.recordingMode;
        if (b.motionSensitivity) cam.motionSensitivity = b.motionSensitivity;
        return okResponse({ camera: cam });
      },
      'GET /api/recordings/bounds': () => {
        const segs = this.cameraSegments(req.searchParams.get('cameraId') ?? '');
        return okResponse({ firstStart: segs[0]?.startTime ?? null, lastEnd: segs.at(-1)?.endTime ?? null, deviceToday: shanghaiToday(), deviceTimeZone: this.state.deviceTimeZone || 'Asia/Shanghai', deviceUtcOffsetMinutes: 480 });
      },
      'GET /api/recordings/days': () => {
        const cameraId = req.searchParams.get('cameraId') ?? '';
        const month = req.searchParams.get('month') ?? '';
        const days = [...this.segmentsByKey.entries()]
          .filter(([k, segs]) => segs.length > 0 && k.startsWith(`${cameraId}|`))
          .map(([k]) => k.split('|')[1])
          .filter((d) => !month || d.startsWith(month))
          .sort();
        return okResponse({ cameraId, month, days, deviceToday: shanghaiToday(), deviceTimeZone: 'Asia/Shanghai', deviceUtcOffsetMinutes: 480 });
      },
      'GET /api/recordings/coverage': () => {
        const cameraId = req.searchParams.get('cameraId') ?? '';
        const segs = this.cameraSegments(cameraId, req.searchParams.get('from'), req.searchParams.get('to'));
        const cam = this.state.cameras.find((c) => c.id === cameraId);
        const motionEvents = cam?.recordingMode === 'motion'
          ? segs.map((s) => ({ startTime: s.startTime, endTime: new Date(Date.parse(s.startTime) + 300_000).toISOString() }))
          : [];
        return okResponse({ coverage: segs.map((s) => ({ startTime: s.startTime, endTime: s.endTime })), motionEvents });
      },
      'GET /api/recordings/locate': () => {
        const segs = this.cameraSegments(req.searchParams.get('cameraId') ?? '', req.searchParams.get('from'));
        return okResponse({ segment: segs[0] ?? null });
      },
      'GET /api/recordings/list': () => {
        const cameraId = req.searchParams.get('cameraId') ?? '';
        const date = req.searchParams.get('date') || shanghaiToday();
        const page = Math.max(1, Number(req.searchParams.get('page')) || 1);
        const pageSize = Math.max(1, Number(req.searchParams.get('pageSize')) || 20);
        const hour = req.searchParams.get('hour');
        const minute = req.searchParams.get('minute');
        const segs = (this.segmentsByKey.get(`${cameraId}|${date}`) ?? []).filter(s =>
          (!hour || s.startTime.slice(11, 13) === hour.padStart(2, '0')) &&
          (!minute || s.startTime.slice(14, 16) === minute.padStart(2, '0')));
        return okResponse({
          segments: segs.slice((page - 1) * pageSize, page * pageSize),
          total: segs.length, page, totalPages: Math.max(1, Math.ceil(segs.length / pageSize)),
          from: `${date}T00:00:00+08:00`, to: `${date}T23:59:59+08:00`, deviceTimeZone: 'Asia/Shanghai',
        });
      },
      'POST /api/recordings/prepare-playback': () => {
        const b = req.bodyJson<{ cameraId?: string; from?: string; to?: string }>();
        const seg = this.cameraSegments(b.cameraId ?? 'cam-entrance', b.from, b.to)[0];
        if (!seg) return errorResponse('该时段无录像', 404);
        return okResponse({ jobId: `vod-${Date.now()}`, state: 'ready', mediaUrl: seg.aacHlsUrl || seg.playUrl, entries: [{ recordingId: seg.id, startTime: seg.startTime, endTime: seg.endTime, mediaStartSec: 0, mediaEndSec: seg.durationSec }], resumeFrom: seg.endTime });
      },
      'POST /api/recordings/prepare-export': () => {
        const b = req.bodyJson<{ from?: string; to?: string }>();
        return okResponse({ jobId: `exp-${Date.now()}`, state: 'ready', actualRange: { from: b.from ?? '', to: b.to ?? '' }, gaps: [], overlaps: [], download: { fileServicePath: '/nas/pool0/u10001/data/NVR_Recordings/export.mp4', filename: `nvr-export-${shanghaiToday()}.mp4`, size: 48_000_000, mtime: Date.now(), mimeType: 'video/mp4', browserDownloadUrl: '/demo/nvr/media/export.mp4' } });
      },
      'POST /api/recordings/prepare-download': () => {
        const id = req.bodyJson<{ recordingId?: string }>().recordingId ?? 'rec';
        return okResponse({ fileServicePath: `/nas/pool0/u10001/data/NVR_Recordings/${id}.mp4`, filename: `${id}.mp4`, size: 256_000_000, mtime: Date.now(), mimeType: 'video/mp4', browserDownloadUrl: `/demo/nvr/media/recordings/${encodeURIComponent(id)}/file?download=1` });
      },
      'POST /api/recordings/cancel-preparation': () => okResponse(),
      'POST /api/recordings/delete-request': () => {
        const b = req.bodyJson<{ cameraId?: string; recordingId?: string }>();
        this.pendingDelete = { cameraId: b.cameraId ?? '', id: b.recordingId ?? '' };
        return okResponse({ confirmationId: `del-${Date.now()}` });
      },
      'POST /api/recordings/delete-confirm': () => {
        if (this.pendingDelete) {
          for (const [k, segs] of this.segmentsByKey) {
            if (k.startsWith(`${this.pendingDelete.cameraId}|`)) this.segmentsByKey.set(k, segs.filter((s) => s.id !== this.pendingDelete?.id));
          }
          this.pendingDelete = null;
        }
        return okResponse({ deleted: true });
      },
      'POST /api/recordings/bulk-delete/count': () => {
        const b = req.bodyJson<{ cameraId?: string; date?: string }>();
        this.bulkCount = (this.segmentsByKey.get(`${b.cameraId ?? ''}|${b.date ?? ''}`) ?? []).length;
        return okResponse({ count: this.bulkCount });
      },
      'POST /api/recordings/bulk-delete/init': () => {
        const b = req.bodyJson<{ cameraId?: string; date?: string }>();
        this.bulkCount = (this.segmentsByKey.get(`${b.cameraId ?? ''}|${b.date ?? ''}`) ?? []).length;
        return okResponse({ count: this.bulkCount, challenge: { challengeId: `bulk-${Date.now()}`, nonce: 'n', issuedAtMs: Date.now(), minDelaySec: 3, ttlSec: 300 } });
      },
      'POST /api/recordings/bulk-delete/confirm': () => okResponse({ confirmed: true }),
      'POST /api/recordings/bulk-delete/submit': () => okResponse({ count: this.bulkCount }),
      'POST /api/recordings/bulk-delete/cancel': () => okResponse(),
      'POST /api/snapshots/prepare-download': () => {
        const raw = (req.searchParams.get('filename') || 'nvr-snapshot.png').replace(/[<>:"/\\|?*]/g, '_').trim();
        const filename = raw.toLowerCase().endsWith('.png') ? raw : `${raw || 'nvr-snapshot'}.png`;
        return okResponse({ fileServicePath: `/pool0/data/PluginHub-Exports/nvr-snapshots/${filename}`, filename, size: Math.max(1024, req.bodyBytesLength || 0), mtime: Math.floor(Date.now() / 1000), mimeType: 'image/png', browserDownloadUrl: '' });
      },
      'GET /api/recordings/missing-cleanup/status': () => okResponse({ job: this.cleanupJob, notice: this.cleanupNotice }),
      'POST /api/recordings/missing-cleanup/start': () => {
        if (req.bodyJson<{ confirmed?: unknown }>().confirmed !== true) return errorResponse('请先确认清理失效记录', 400);
        const id = `cl-${Date.now()}-${++this.cleanupSeq}`;
        this.cleanupJob = { id, status: 'completed', scanned: 24, removed: 2 };
        this.cleanupNotice = { id, removed: (this.cleanupNotice?.removed ?? 0) + 2, runs: (this.cleanupNotice?.runs ?? 0) + 1 };
        this.onNotify?.({ id: `nvr:missing-cleanup:${id}`, ownerPluginId: 'nvr', ownerLabel: '摄像头录像', title: '清理失效录像记录', status: 'succeeded', stage: '已完成', progressMode: 'determinate', percent: 100, detail: '已清除 2 条失效录像记录', testId: 'nvr-missing-notice' });
        return okResponse({ job: this.cleanupJob, notice: this.cleanupNotice });
      },
      'POST /api/recordings/missing-cleanup/dismiss': () => {
        const id = req.bodyJson<{ jobId?: string }>().jobId;
        if (!id) return errorResponse('请指定清理任务');
        if (this.cleanupNotice?.id === id) this.cleanupNotice = null;
        if (this.cleanupJob?.id === id) this.cleanupJob = null;
        return okResponse({ job: this.cleanupJob, notice: this.cleanupNotice });
      },
    }, 'nvr') as Response;
  }
}
