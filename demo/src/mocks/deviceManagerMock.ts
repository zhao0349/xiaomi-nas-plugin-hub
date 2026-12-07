import type { DetailsSnapshotPayload, LiveSnapshotPayload } from '../../../frontend/src/DeviceManagerApp';
import type { HistoryPoint, UpsSnapshot } from '../../../frontend/src/lib/deviceManagerState';
import { errorResponse, jsonResponse, type DemoEndpointHandler, type DemoRequestContext } from './types';

function makeHistoryPoints(nowMs: number): HistoryPoint[] {
  const points: HistoryPoint[] = [];
  const stepMs = 30 * 60 * 1000; // 48 points over 24 hours
  for (let i = 47; i >= 0; i -= 1) {
    const at = nowMs - i * stepMs;
    const wave = Math.sin((47 - i) * 0.35);
    const spike = i === 12 || i === 13 ? 16 : 0;
    points.push({
      at,
      cpuPercent: Number((18 + wave * 6 + spike).toFixed(1)),
      memoryPercent: Number((43.5 + Math.cos((47 - i) * 0.25) * 2.8).toFixed(1)),
      storagePercent: Number((48.6 + (47 - i) * 0.015).toFixed(2)),
      storageUsedBytes: Math.round((7.05 + (47 - i) * 0.002) * 1024 * 1024 * 1024 * 1024),
      maxTempCelsius: Math.round(44 + wave * 2 + (spike > 0 ? 5 : 0)),
      maxFanRpm: Math.round(1260 + wave * 90 + (spike > 0 ? 220 : 0)),
      networkBps: Math.round((4.2 + Math.abs(wave) * 8.5) * 1024 * 1024),
      diskIoBps: Math.round((12 + Math.abs(Math.cos((47 - i) * 0.5)) * 28) * 1024 * 1024),
    });
  }
  return points;
}

export class DeviceManagerMock implements DemoEndpointHandler {
  private policyEnabled = true;
  private paired = false;
  private pairedClientId = '';
  private tick = 0;
  private historyBase: HistoryPoint[] = makeHistoryPoints(Date.now());
  private upsWatchWaiters: Set<() => void> = new Set();

  reset(): void {
    this.policyEnabled = true;
    this.paired = false;
    this.pairedClientId = '';
    this.tick = 0;
    this.historyBase = makeHistoryPoints(Date.now());
    this.notifyUpsWatchers();
  }

  private notifyUpsWatchers(): void {
    for (const wake of [...this.upsWatchWaiters]) {
      wake();
    }
    this.upsWatchWaiters.clear();
  }

  private buildUpsSnapshot(nowMs = Date.now()): UpsSnapshot {
    return {
      available: true,
      connected: true,
      state: 'ADAPTER',
      health: 'HEALTH',
      devicePower: 'wake',
      policyEnabled: this.policyEnabled,
      shutdownAfterSec: 300,
      sampledAtMs: nowMs,
      sampleAgeMs: 110,
      requestRevision: 1,
      timer: {
        active: false,
        startedAt: null,
        elapsedSec: 0,
        remainingSec: 300,
      },
    };
  }

  private buildLive(nowMs = Date.now()): LiveSnapshotPayload {
    this.tick += 1;
    const w = Math.sin(this.tick * 0.7);
    const w2 = Math.cos(this.tick * 0.5);
    const totalMem = 8 * 1024 * 1024 * 1024;
    const memPct = Number((44.2 + w * 1.1).toFixed(1));
    const usedMem = Math.round((totalMem * memPct) / 100);
    const totalPool = 16 * 1024 * 1024 * 1024 * 1024;
    const usedPool = Math.round(totalPool * 0.489);
    const cpuTemp = Math.round(45 + w * 1.5);
    const nvmeTemp = Math.round(41 + w2 * 1.2);
    const hddTemp = 36;
    const fanRpm = Math.round(1280 + w * 45);

    return {
      ok: true,
      sampledAtMs: nowMs,
      updatedAt: new Date(nowMs).toISOString(),
      hostname: 'xiaomi-nas-rp05',
      platform: 'Linux 5.15.78-mi-nas (aarch64)',
      kernel: '5.15.78-mi-nas',
      uptimeSec: 18 * 86400 + 6 * 3600 + 42 * 60 + this.tick * 2,
      cpu: {
        percent: Number((21.4 + w * 4.2).toFixed(1)),
        source: '/proc/stat',
        cores: 4,
        load: {
          load1: Number((0.68 + w * 0.14).toFixed(2)),
          load5: Number((0.74 + w2 * 0.08).toFixed(2)),
          load15: 0.71,
        },
      },
      memory: {
        available: true,
        percent: memPct,
        totalBytes: totalMem,
        usedBytes: usedMem,
        availBytes: totalMem - usedMem,
        cachedBytes: Math.round(2.1 * 1024 * 1024 * 1024),
        swapTotalBytes: 2 * 1024 * 1024 * 1024,
        swapUsedBytes: 128 * 1024 * 1024,
        swapPercent: 6.2,
      },
      storage: {
        mount: '/nas/pool0',
        percent: 48.9,
        totalBytes: totalPool,
        usedBytes: usedPool,
        freeBytes: totalPool - usedPool,
        source: 'statvfs (/nas/pool0)',
      },
      network: {
        interfaces: ['eth0'],
        rxBps: Math.round((6.4 + Math.abs(w) * 3.8) * 1024 * 1024),
        txBps: Math.round((2.1 + Math.abs(w2) * 1.9) * 1024 * 1024),
        unit: 'B/s',
        source: '/proc/net/dev',
      },
      diskIo: {
        devices: ['nvme0n1', 'sda', 'sdb'],
        readBps: Math.round((14.2 + Math.abs(w2) * 6.5) * 1024 * 1024),
        writeBps: Math.round((4.8 + Math.abs(w) * 3.1) * 1024 * 1024),
        unit: 'B/s',
        source: '/proc/diskstats',
      },
      sensors: {
        temperatures: [
          { id: 'soc', label: 'SoC 处理器', celsius: cpuTemp, source: 'thermal_zone0' },
          { id: 'nvme0', label: '系统加速 NVMe', celsius: nvmeTemp, source: 'nvme-hwmon' },
          { id: 'bay1', label: '1 号主盘位', celsius: hddTemp, source: 'drivetemp' },
        ],
        fans: [{ id: 'fan0', label: '机箱主风扇', rpm: fanRpm, source: 'pwm-fan' }],
        summary: {
          maxCelsius: Math.max(cpuTemp, nvmeTemp, hddTemp),
          avgCelsius: Number(((cpuTemp + nvmeTemp + hddTemp) / 3).toFixed(1)),
          tempCount: 3,
          fanCount: 1,
        },
      },
      ups: this.buildUpsSnapshot(nowMs),
    };
  }

  private buildDetails(nowMs = Date.now()): DetailsSnapshotPayload {
    return {
      ok: true,
      sampledAtMs: nowMs,
      drives: {
        available: true,
        cachedAtMs: nowMs - 4000,
        ttlSec: 30,
        standbyProtected: true,
        items: [
          {
            device: '/dev/nvme0n1',
            model: 'YMTC PC300 512GB',
            serial: 'YMTC-NVME-0921',
            capacityBytes: 512 * 1024 * 1024 * 1024,
            rotationRate: 0,
            standby: false,
            smartAvailable: true,
            smartPassed: true,
            temperatureCelsius: 41,
            powerOnHours: 1480,
            reallocatedSectors: 0,
            pendingSectors: 0,
            offlineUncorrectable: 0,
            crcErrors: 0,
          },
          {
            device: '/dev/sda',
            model: 'ST8000VN004 IronWolf 8TB',
            serial: 'WSD-BAY1-8840',
            capacityBytes: 8 * 1000 * 1000 * 1000 * 1000,
            rotationRate: 7200,
            standby: false,
            smartAvailable: true,
            smartPassed: true,
            temperatureCelsius: 36,
            powerOnHours: 4320,
            reallocatedSectors: 0,
            pendingSectors: 0,
            offlineUncorrectable: 0,
            crcErrors: 0,
          },
          {
            device: '/dev/sdb',
            model: 'ST8000VN004 IronWolf 8TB',
            serial: 'WSD-BAY2-8841',
            capacityBytes: 8 * 1000 * 1000 * 1000 * 1000,
            rotationRate: 7200,
            standby: true,
            smartAvailable: true,
            smartPassed: true,
            temperatureCelsius: null,
            powerOnHours: null,
            reallocatedSectors: null,
            pendingSectors: null,
            offlineUncorrectable: null,
            crcErrors: null,
          },
        ],
      },
      docker: {
        available: true,
        cachedAtMs: nowMs - 3000,
        statsTtlSec: 15,
        serviceActive: true,
        version: '24.0.9',
        error: null,
        counts: { total: 4, running: 3, exited: 1, other: 0 },
        containers: [
          {
            id: 'c-miot-central',
            name: 'miot_central',
            image: 'registry.mi.com/nas/miot-central:2.4.1',
            state: 'running',
            status: '运行中 · 已持续 18 天',
            ports: '127.0.0.1:8123->8123/tcp',
            runningFor: '18 天',
            system: true,
            stats: {
              cpuPercent: '1.82%',
              memoryPercent: '1.8%',
              memoryUsage: '148 MiB',
              networkIo: '24.8 MB / 18.2 MB',
              blockIo: '640 MB / 120 MB',
              pids: '26',
            },
          },
          {
            id: 'c-jellyfin',
            name: 'jellyfin-hw',
            image: 'jellyfin/jellyfin:10.9.11',
            state: 'running',
            status: '运行中 · 已持续 6 天',
            ports: '0.0.0.0:8096->8096/tcp',
            runningFor: '6 天',
            system: false,
            stats: {
              cpuPercent: '12.40%',
              memoryPercent: '11.5%',
              memoryUsage: '920 MiB',
              networkIo: '1.84 GB / 420 MB',
              blockIo: '18.2 GB / 540 MB',
              pids: '48',
            },
          },
          {
            id: 'c-immich',
            name: 'immich-server',
            image: 'ghcr.io/immich-app/immich-server:release',
            state: 'running',
            status: '运行中 · 已持续 4 天',
            ports: '0.0.0.0:2283->3001/tcp',
            runningFor: '4 天',
            system: false,
            stats: {
              cpuPercent: '6.15%',
              memoryPercent: '15.5%',
              memoryUsage: '1.24 GiB',
              networkIo: '620 MB / 180 MB',
              blockIo: '4.1 GB / 290 MB',
              pids: '34',
            },
          },
          {
            id: 'c-watchtower',
            name: 'watchtower-once',
            image: 'containrrr/watchtower:latest',
            state: 'exited',
            status: '已停止 (Exit 0) · 9 小时前',
            ports: '无端口映射',
            runningFor: '-',
            system: false,
            stats: null,
          },
        ],
      },
      history: {
        intervalSec: 1800,
        maxPoints: 48,
        points: this.historyBase,
      },
    };
  }

  private waitUpsWatch(signal?: AbortSignal): Promise<Response> {
    return new Promise((resolve, reject) => {
      if (signal?.aborted) {
        reject(new DOMException('The user aborted a request.', 'AbortError'));
        return;
      }
      let settled = false;
      const finish = (cb: () => void) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        this.upsWatchWaiters.delete(wake);
        signal?.removeEventListener('abort', onAbort);
        cb();
      };
      const wake = () => {
        finish(() => {
          const nowMs = Date.now();
          resolve(jsonResponse({ ok: true, sampledAtMs: nowMs, ups: this.buildUpsSnapshot(nowMs) }));
        });
      };
      const onAbort = () => {
        finish(() => reject(new DOMException('The user aborted a request.', 'AbortError')));
      };
      const timer = setTimeout(wake, 2600);
      this.upsWatchWaiters.add(wake);
      signal?.addEventListener('abort', onAbort, { once: true });
    });
  }

  async handle(req: DemoRequestContext): Promise<Response> {
    if (req.path === '/api/live' && req.method === 'GET') {
      return jsonResponse(this.buildLive());
    }
    if (req.path === '/api/details' && req.method === 'GET') {
      return jsonResponse(this.buildDetails());
    }
    if (req.path === '/api/ups/policy' && req.method === 'POST') {
      const body = req.bodyJson<{ enabled?: boolean }>();
      this.policyEnabled = Boolean(body.enabled);
      const ups = this.buildUpsSnapshot();
      this.notifyUpsWatchers();
      return jsonResponse({ ok: true, applied: true, ups });
    }
    if (req.path === '/api/ups/watch' && req.method === 'GET') {
      const mode = req.searchParams.get('mode');
      if (!mode) {
        const nowMs = Date.now();
        return jsonResponse({ ok: true, sampledAtMs: nowMs, ups: this.buildUpsSnapshot(nowMs) });
      }
      return this.waitUpsWatch(req.signal);
    }
    if (req.path === '/api/ups/pairing') {
      if (req.method === 'GET') {
        return jsonResponse({
          ok: true,
          paired: this.paired,
          ...(this.paired ? { clientId: this.pairedClientId } : {}),
        });
      }
      if (req.method === 'POST') {
        const body = req.bodyJson<{ action?: string; clientId?: string }>();
        if (body.action === 'authorize') {
          const cid = String(body.clientId ?? '').trim().toLowerCase();
          if (!/^[a-f0-9]{32}$/.test(cid)) {
            return errorResponse('配对码格式无效，需要 32 位十六进制字符。', 400);
          }
          this.paired = true;
          this.pairedClientId = cid;
        } else if (body.action === 'revoke') {
          this.paired = false;
          this.pairedClientId = '';
        }
        return jsonResponse({
          ok: true,
          paired: this.paired,
          ...(this.paired ? { clientId: this.pairedClientId } : {}),
        });
      }
    }
    return errorResponse(`Unsupported devicemanager endpoint: ${req.method} ${req.path}`, 404);
  }
}
