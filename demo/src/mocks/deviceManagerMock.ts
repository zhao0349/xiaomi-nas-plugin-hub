import type { DetailsSnapshotPayload, LiveSnapshotPayload } from '../../../frontend/src/DeviceManagerApp';
import {
  createDefaultAlertRules,
  createDefaultSmartSchedule,
  type AlertRulesConfig,
  type HistoryPoint,
  type SmartActiveTest,
  type SmartScheduleConfig,
  type SmartTestHistoryItem,
  type UpsSnapshot,
} from '../../../frontend/src/lib/deviceManagerState';
import {
  dispatchRoutes,
  errorResponse,
  jsonResponse,
  okResponse,
  type DemoEndpointHandler,
  type DemoRequestContext,
} from './types';

function makeHistoryPoints(nowMs: number): HistoryPoint[] {
  return Array.from({ length: 48 }, (_, idx) => {
    const i = 47 - idx;
    const wave = Math.sin(idx * 0.35);
    const spike = i === 12 || i === 13 ? 16 : 0;
    return {
      at: nowMs - i * 30 * 60 * 1000,
      cpuPercent: Number((18 + wave * 6 + spike).toFixed(1)),
      memoryPercent: Number((43.5 + Math.cos(idx * 0.25) * 2.8).toFixed(1)),
      storagePercent: Number((48.6 + idx * 0.015).toFixed(2)),
      storageUsedBytes: Math.round((7.05 + idx * 0.002) * 1024 ** 4),
      maxTempCelsius: Math.round(44 + wave * 2 + (spike > 0 ? 5 : 0)),
      maxFanRpm: Math.round(1260 + wave * 90 + (spike > 0 ? 220 : 0)),
      networkBps: Math.round((4.2 + Math.abs(wave) * 8.5) * 1024 ** 2),
      diskIoBps: Math.round((12 + Math.abs(Math.cos(idx * 0.5)) * 28) * 1024 ** 2),
    };
  });
}

export class DeviceManagerMock implements DemoEndpointHandler {
  private policyEnabled = true;
  private paired = false;
  private pairedClientId = '';
  private tick = 0;
  private historyBase: HistoryPoint[] = [];
  private activeSmartTests: Record<string, SmartActiveTest> = {};
  private smartHistory: SmartTestHistoryItem[] = [];
  private smartSchedule: SmartScheduleConfig = createDefaultSmartSchedule();
  private alertRules: AlertRulesConfig = createDefaultAlertRules();

  constructor() {
    this.reset();
  }

  reset(): void {
    this.policyEnabled = true;
    this.paired = false;
    this.pairedClientId = '';
    this.tick = 0;
    this.historyBase = makeHistoryPoints(Date.now());
    this.activeSmartTests = {};
    this.smartHistory = [{
      id: 'demo-st-1', device: '/dev/sda', model: 'ST8000VN004 IronWolf 8TB', testType: 'short',
      source: 'scheduled', status: 'passed', startedAtMs: Date.now() - 3 * 86400_000,
      finishedAtMs: Date.now() - 3 * 86400_000 + 120_000, detail: 'Completed without error',
    }];
    this.smartSchedule = createDefaultSmartSchedule();
    this.alertRules = createDefaultAlertRules();
  }

  private ups(nowMs = Date.now()): UpsSnapshot {
    return {
      available: true, connected: true, state: 'ADAPTER', health: 'HEALTH', devicePower: 'wake',
      policyEnabled: this.policyEnabled, shutdownAfterSec: 300, sampledAtMs: nowMs, sampleAgeMs: 110,
      requestRevision: 1, timer: { active: false, startedAt: null, elapsedSec: 0, remainingSec: 300 },
    };
  }

  private smartTestsPayload() {
    return { active: { ...this.activeSmartTests }, history: [...this.smartHistory], schedule: { ...this.smartSchedule } };
  }

  private buildLive(nowMs = Date.now()): LiveSnapshotPayload {
    this.tick += 1;
    const w = Math.sin(this.tick * 0.7);
    const totalMem = 8 * 1024 ** 3;
    const memPct = Number((44.2 + w * 1.1).toFixed(1));
    const usedMem = Math.round((totalMem * memPct) / 100);
    const totalPool = 16 * 1024 ** 4;
    const usedPool = Math.round(totalPool * 0.489);
    const cpuTemp = Math.round(45 + w * 1.5);
    const nvmeTemp = Math.round(41 + Math.cos(this.tick * 0.5) * 1.2);
    return {
      ok: true, sampledAtMs: nowMs, updatedAt: new Date(nowMs).toISOString(),
      hostname: 'xiaomi-nas-rp05', platform: 'Linux 5.15.78-mi-nas (aarch64)', kernel: '5.15.78-mi-nas',
      uptimeSec: 18 * 86400 + 6 * 3600 + 42 * 60 + this.tick * 2,
      cpu: { percent: Number((21.4 + w * 4.2).toFixed(1)), source: '/proc/stat', cores: 4, load: { load1: 0.68, load5: 0.74, load15: 0.71 } },
      memory: {
        available: true, percent: memPct, totalBytes: totalMem, usedBytes: usedMem, availBytes: totalMem - usedMem,
        cachedBytes: Math.round(2.1 * 1024 ** 3), swapTotalBytes: 2 * 1024 ** 3, swapUsedBytes: 128 * 1024 ** 2, swapPercent: 6.2,
      },
      storage: { mount: '/nas/pool0', percent: 48.9, totalBytes: totalPool, usedBytes: usedPool, freeBytes: totalPool - usedPool, source: 'statvfs (/nas/pool0)' },
      network: { interfaces: ['eth0'], rxBps: Math.round((6.4 + Math.abs(w) * 3.8) * 1024 ** 2), txBps: Math.round(2.5 * 1024 ** 2), unit: 'B/s', source: '/proc/net/dev' },
      diskIo: { devices: ['nvme0n1', 'sda', 'sdb'], readBps: Math.round(16 * 1024 ** 2), writeBps: Math.round(5.4 * 1024 ** 2), unit: 'B/s', source: '/proc/diskstats' },
      sensors: {
        temperatures: [
          { id: 'soc', label: 'SoC 处理器', celsius: cpuTemp, source: 'thermal_zone0' },
          { id: 'nvme0', label: '系统加速 NVMe', celsius: nvmeTemp, source: 'nvme-hwmon' },
          { id: 'bay1', label: '1 号主盘位', celsius: 36, source: 'drivetemp' },
        ],
        fans: [{ id: 'fan0', label: '机箱主风扇', rpm: Math.round(1280 + w * 45), source: 'pwm-fan' }],
        summary: { maxCelsius: Math.max(cpuTemp, nvmeTemp, 36), avgCelsius: Number(((cpuTemp + nvmeTemp + 36) / 3).toFixed(1)), tempCount: 3, fanCount: 1 },
      },
      ups: this.ups(nowMs),
      alertSummary: { activeCount: 0, criticalCount: 0, warningCount: 0, activeAlerts: [] },
      smartTestSummary: { activeCount: Object.keys(this.activeSmartTests).length, activeDevices: Object.keys(this.activeSmartTests).sort() },
    };
  }

  private buildDetails(nowMs = Date.now()): DetailsSnapshotPayload {
    return {
      ok: true, sampledAtMs: nowMs,
      drives: {
        available: true, cachedAtMs: nowMs - 4000, ttlSec: 30, standbyProtected: true,
        items: [
          { device: '/dev/nvme0n1', model: 'YMTC PC300 512GB', serial: 'YMTC-NVME-0921', capacityBytes: 512 * 1024 ** 3, rotationRate: 0, standby: false, smartAvailable: true, smartPassed: true, temperatureCelsius: 41, powerOnHours: 1480, reallocatedSectors: 0, pendingSectors: 0, offlineUncorrectable: 0, crcErrors: 0 },
          { device: '/dev/sda', model: 'ST8000VN004 IronWolf 8TB', serial: 'WSD-BAY1-8840', capacityBytes: 8e12, rotationRate: 7200, standby: false, smartAvailable: true, smartPassed: true, temperatureCelsius: 36, powerOnHours: 4320, reallocatedSectors: 0, pendingSectors: 0, offlineUncorrectable: 0, crcErrors: 0 },
          { device: '/dev/sdb', model: 'ST8000VN004 IronWolf 8TB', serial: 'WSD-BAY2-8841', capacityBytes: 8e12, rotationRate: 7200, standby: true, smartAvailable: true, smartPassed: true, temperatureCelsius: null, powerOnHours: null, reallocatedSectors: null, pendingSectors: null, offlineUncorrectable: null, crcErrors: null },
        ],
      },
      docker: {
        available: true, cachedAtMs: nowMs - 3000, statsTtlSec: 15, serviceActive: true, version: '24.0.9', error: null,
        counts: { total: 3, running: 2, exited: 1, other: 0 },
        containers: [
          { id: 'c-miot-central', name: 'miot_central', image: 'registry.mi.com/nas/miot-central:2.4.1', state: 'running', status: '运行中 · 已持续 18 天', ports: '127.0.0.1:8123->8123/tcp', runningFor: '18 天', system: true, stats: { cpuPercent: '1.82%', memoryPercent: '1.8%', memoryUsage: '148 MiB', networkIo: '24.8 MB / 18.2 MB', blockIo: '640 MB / 120 MB', pids: '26' } },
          { id: 'c-jellyfin', name: 'jellyfin-hw', image: 'jellyfin/jellyfin:10.9.11', state: 'running', status: '运行中 · 已持续 6 天', ports: '0.0.0.0:8096->8096/tcp', runningFor: '6 天', system: false, stats: { cpuPercent: '12.40%', memoryPercent: '11.5%', memoryUsage: '920 MiB', networkIo: '1.84 GB / 420 MB', blockIo: '18.2 GB / 540 MB', pids: '48' } },
          { id: 'c-watchtower', name: 'watchtower-once', image: 'containrrr/watchtower:latest', state: 'exited', status: '已停止 (Exit 0) · 9 小时前', ports: '无端口映射', runningFor: '-', system: false, stats: null },
        ],
      },
      history: { intervalSec: 1800, maxPoints: 48, points: this.historyBase },
      smartTests: this.smartTestsPayload(),
      alerts: { rules: { ...this.alertRules }, activeAlerts: [], recentEvents: [] },
    };
  }

  async handle(req: DemoRequestContext): Promise<Response> {
    return dispatchRoutes(req, {
      'GET /api/live': () => jsonResponse(this.buildLive()),
      'GET /api/details': () => jsonResponse(this.buildDetails()),
      'POST /api/ups/policy': () => {
        this.policyEnabled = Boolean(req.bodyJson<{ enabled?: boolean }>().enabled);
        return okResponse({ applied: true, ups: this.ups() });
      },
      'GET /api/ups/watch': async () => {
        // The client reconnects immediately after each successful long poll.
        const { signal } = req;
        signal?.throwIfAborted();
        if (req.searchParams.has('mode')) {
          await new Promise<void>((resolve, reject) => {
            const abort = () => { clearTimeout(timer); reject(signal?.reason); };
            const timer = setTimeout(() => {
              signal?.removeEventListener('abort', abort);
              resolve();
            }, 2600);
            signal?.addEventListener('abort', abort, { once: true });
          });
        }
        const nowMs = Date.now();
        return okResponse({ sampledAtMs: nowMs, ups: this.ups(nowMs) });
      },
      'POST /api/smart/test': () => {
        const b = req.bodyJson<{ device?: string; action?: string; confirmWake?: boolean }>();
        const device = String(b.device ?? '').trim();
        const action = String(b.action ?? '').trim();
        if (!device || !['short', 'long', 'abort'].includes(action)) return errorResponse('无效的 SMART 自检参数', 400);
        if (action === 'abort') {
          const cur = this.activeSmartTests[device];
          delete this.activeSmartTests[device];
          if (cur) this.smartHistory.unshift({ id: cur.id, device, model: cur.model, testType: cur.testType, source: cur.source, status: 'aborted', startedAtMs: cur.startedAtMs, finishedAtMs: Date.now(), detail: '已由管理员手动中止' });
          return okResponse({ result: { aborted: true, device }, smartTests: this.smartTestsPayload() });
        }
        if (device === '/dev/sdb' && !b.confirmWake) {
          return errorResponse(`硬盘 ${device} 当前处于休眠状态，请确认唤醒后再启动 SMART 自检`, 409, { errorCode: 'STANDBY_CONFIRM_REQUIRED', standby: true, powerState: 'standby', device });
        }
        const nowMs = Date.now();
        const estSec = action === 'short' ? 120 : 3600;
        this.activeSmartTests[device] = {
          id: `demo-st-${nowMs}`, device, model: device === '/dev/nvme0n1' ? 'YMTC PC300 512GB' : 'ST8000VN004 IronWolf 8TB',
          testType: action as 'short' | 'long', source: 'manual', status: 'running',
          startedAtMs: nowMs, updatedAtMs: nowMs, progressPercent: 15, estimatedDurationSec: estSec,
          remainingSec: Math.round(estSec * 0.85), detail: `正在执行 ${action === 'short' ? '快速' : '扩展'}自检`,
        };
        return okResponse({ result: { skipped: false, test: this.activeSmartTests[device] }, smartTests: this.smartTestsPayload() });
      },
      'POST /api/smart/schedule': () => {
        this.smartSchedule = { ...req.bodyJson<SmartScheduleConfig>() };
        return okResponse({ schedule: { ...this.smartSchedule }, smartTests: this.smartTestsPayload() });
      },
      'POST /api/alerts/rules': () => {
        this.alertRules = { ...req.bodyJson<AlertRulesConfig>() };
        return okResponse({ alerts: { rules: { ...this.alertRules }, activeAlerts: [], recentEvents: [] } });
      },
      'GET /api/ups/pairing': () => okResponse({ paired: this.paired, ...(this.paired ? { clientId: this.pairedClientId } : {}) }),
      'POST /api/ups/pairing': () => {
        const b = req.bodyJson<{ action?: string; clientId?: string }>();
        if (b.action === 'authorize') {
          const cid = String(b.clientId ?? '').trim().toLowerCase();
          if (!/^[a-f0-9]{32}$/.test(cid)) return errorResponse('配对码格式无效，需要 32 位十六进制字符。', 400);
          this.paired = true;
          this.pairedClientId = cid;
        } else if (b.action === 'revoke') {
          this.paired = false;
          this.pairedClientId = '';
        }
        return okResponse({ paired: this.paired, ...(this.paired ? { clientId: this.pairedClientId } : {}) });
      },
    }, 'devicemanager');
  }
}
