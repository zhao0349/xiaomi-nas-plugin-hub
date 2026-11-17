import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import {
  acceptChannelResponse,
  canStartChannelPoll,
  completeChannelRequest,
  createPollingSequenceTracker,
  deriveChartGeometry,
  deriveDockerContainerModel,
  deriveDockerHeaderLabel,
  deriveDrivesHeaderLabel,
  deriveProgressBarModel,
  deriveSmartDriveModel,
  deriveUpsPanelModel,
  findNearestPointByX,
  invalidateChannelInFlight,
  issueChannelRequest,
  reconcileSelectedPoint,
  shouldReportChannelError,
  type HistoryPoint,
} from './deviceManagerState.ts';
import {
  createDeviceManagerRuntimeController,
  DeviceManagerApp,
  resolveDeviceManagerBasePath,
  resolveMetaToken,
  type DetailsSnapshotPayload,
  type LiveSnapshotPayload,
} from '../DeviceManagerApp.tsx';

describe('PollingSequenceTracker (SECURITY_ARCHITECTURE.md §3.4)', () => {
  it('accepts strictly monotonic sequence per channel and rejects out-of-order responses regardless of wall-clock rollback', () => {
    let tracker = createPollingSequenceTracker();
    const req1 = issueChannelRequest(tracker, 'live');
    tracker = req1.nextState;
    const req2 = issueChannelRequest(tracker, 'live');
    tracker = req2.nextState;

    // req2 arrives first
    const res2 = acceptChannelResponse(tracker, 'live', req2.requestSeq);
    assert.equal(res2.accepted, true);
    tracker = res2.nextState;

    // stale req1 arrives later — must be rejected
    const res1 = acceptChannelResponse(tracker, 'live', req1.requestSeq);
    assert.equal(res1.accepted, false);

    // details channel is independent of live channel
    const detailsReq1 = issueChannelRequest(tracker, 'details');
    tracker = detailsReq1.nextState;
    const detailsRes1 = acceptChannelResponse(tracker, 'details', detailsReq1.requestSeq);
    assert.equal(detailsRes1.accepted, true);
  });

  it('does not starve slow in-flight responses when a newer request was issued but not yet accepted, and enforces per-channel in-flight backpressure', () => {
    let tracker = createPollingSequenceTracker();
    assert.equal(canStartChannelPoll(tracker, 'live'), true);

    const req1 = issueChannelRequest(tracker, 'live');
    tracker = req1.nextState;
    // While req1 is in flight, periodic poll backpressure blocks duplicate overlapping issue
    assert.equal(canStartChannelPoll(tracker, 'live'), false);

    // Even if a forced refresh issues req2 while req1 is still in flight,
    // req1 completing first must be accepted so the UI never starves
    const req2 = issueChannelRequest(tracker, 'live');
    tracker = req2.nextState;

    const res1 = acceptChannelResponse(tracker, 'live', req1.requestSeq);
    assert.equal(res1.accepted, true);
    tracker = res1.nextState;

    const res2 = acceptChannelResponse(tracker, 'live', req2.requestSeq);
    assert.equal(res2.accepted, true);
    tracker = res2.nextState;
    assert.equal(canStartChannelPoll(tracker, 'live'), true);
  });

  it('invalidates in-flight GET requests when a POST mutation occurs and suppresses stale error toasts', () => {
    let tracker = createPollingSequenceTracker();
    const req1 = issueChannelRequest(tracker, 'live');
    tracker = req1.nextState;
    assert.equal(shouldReportChannelError(tracker, 'live', req1.requestSeq), true);

    // Mutation invalidates all in-flight live GETs
    tracker = invalidateChannelInFlight(tracker, 'live');
    assert.equal(shouldReportChannelError(tracker, 'live', req1.requestSeq), false);

    const res1 = acceptChannelResponse(tracker, 'live', req1.requestSeq);
    assert.equal(res1.accepted, false);
    tracker = completeChannelRequest(tracker, 'live', req1.requestSeq);
    assert.equal(canStartChannelPoll(tracker, 'live'), true);
  });
});

describe('deriveProgressBarModel (UI_UX_DESIGN.md §2.4)', () => {
  it('Type A (capacity): transitions across <75% normal, 75-89% warn, >=90% danger', () => {
    const low = deriveProgressBarModel({ kind: 'capacity', percent: 42.3 });
    assert.equal(low.tone, 'normal');
    assert.equal(low.statusLabel, null);
    assert.equal(low.valueLabel, '42.3%');

    const warn = deriveProgressBarModel({ kind: 'capacity', percent: 78.0 });
    assert.equal(warn.tone, 'warn');
    assert.equal(warn.statusLabel, '负载偏高');

    const danger = deriveProgressBarModel({ kind: 'capacity', percent: 94.6 });
    assert.equal(danger.tone, 'danger');
    assert.equal(danger.statusLabel, '高负载告警');
  });

  it('Type B (task): keeps 100% unconfirmed in primary blue with confirming text and only turns ok green on completed', () => {
    const running = deriveProgressBarModel({ kind: 'task', percent: 64, phase: 'running' });
    assert.equal(running.tone, 'primary');
    assert.equal(running.statusLabel, '正在执行');

    const confirming = deriveProgressBarModel({
      kind: 'task',
      percent: 100,
      phase: 'confirming',
    });
    assert.equal(confirming.tone, 'primary');
    assert.equal(confirming.statusLabel, '已传输 100% · 正在确认');

    const completed = deriveProgressBarModel({
      kind: 'task',
      percent: 100,
      phase: 'completed',
    });
    assert.equal(completed.tone, 'ok');
    assert.equal(completed.statusLabel, '已完成');
  });

  it('Type C (ups-countdown): always uses danger-countdown tone even when elapsed ratio is below 75%', () => {
    const bar = deriveProgressBarModel({
      kind: 'ups-countdown',
      elapsedSec: 78,
      shutdownAfterSec: 300,
    });
    assert.equal(bar.tone, 'danger-countdown');
    assert.equal(bar.fillPercent, 26);
    assert.equal(bar.valueLabel, '预计 03 分 42 秒 后安全关机');
    assert.equal(bar.captionLabel, '已等待 01 分 18 秒 / 阈值 05 分 00 秒');
  });
});

describe('deriveUpsPanelModel (UI_UX_DESIGN.md §7.2 3D orthogonal state)', () => {
  it('stays below overview grid in normal ADAPTER + HEALTH state', () => {
    const model = deriveUpsPanelModel({
      available: true,
      state: 'ADAPTER',
      health: 'HEALTH',
      policyEnabled: true,
      shutdownAfterSec: 300,
    });
    assert.equal(model.caseKind, 'normal_adapter');
    assert.equal(model.promotedToTop, false);
    assert.equal(model.tone, 'ok');
    assert.equal(model.countdownBar, null);
  });

  it('Case A: promotes to top with warn tone and no countdown bar when UPS battery active but policy disabled', () => {
    const model = deriveUpsPanelModel({
      available: true,
      state: 'UPS',
      health: 'HEALTH',
      policyEnabled: false,
      shutdownAfterSec: 300,
    });
    assert.equal(model.caseKind, 'case_a_ups_no_policy');
    assert.equal(model.promotedToTop, true);
    assert.equal(model.tone, 'warn');
    assert.equal(model.countdownBar, null);
    assert.match(model.headline, /自动关机保护未开启/);
  });

  it('Case B (active timer): promotes to top with danger tone and Type C countdown bar when UPS battery active, policy enabled, and timer.active is true', () => {
    const model = deriveUpsPanelModel({
      available: true,
      state: 'UPS',
      health: 'HEALTH',
      policyEnabled: true,
      shutdownAfterSec: 300,
      timer: {
        active: true,
        elapsedSec: 60,
        remainingSec: 215,
        startedAt: 1700000000,
      },
    });
    assert.equal(model.caseKind, 'case_b_ups_countdown');
    assert.equal(model.promotedToTop, true);
    assert.equal(model.tone, 'danger');
    assert.notEqual(model.countdownBar, null);
    // Uses authoritative remainingSec (215s = 03:35) from server timer
    assert.equal(model.countdownBar?.valueLabel, '预计 03 分 35 秒 后安全关机');
    assert.match(model.headline, /预计 03 分 35 秒 后安全关机/);
    assert.match(model.policyOffNotice, /关闭后将立即清除当前关机倒计时/);
  });

  it('Case B (pending timer): does NOT fabricate countdown bar when state=UPS and policyEnabled=true but timer.active is false', () => {
    const model = deriveUpsPanelModel({
      available: true,
      state: 'UPS',
      health: 'HEALTH',
      policyEnabled: true,
      shutdownAfterSec: 300,
      timer: {
        active: false,
        elapsedSec: 0,
        remainingSec: null,
        startedAt: null,
      },
    });
    assert.equal(model.caseKind, 'case_b_ups_pending_timer');
    assert.equal(model.promotedToTop, true);
    assert.equal(model.tone, 'warn');
    assert.equal(model.countdownBar, null);
    assert.match(model.headline, /等待后端确认计时/);
  });

  it('Case C: promotes to top with danger tone when ADAPTER power is normal but UPS hardware health is UNHEALTH', () => {
    const model = deriveUpsPanelModel({
      available: true,
      state: 'ADAPTER',
      health: 'UNHEALTH',
      policyEnabled: true,
      shutdownAfterSec: 300,
    });
    assert.equal(model.caseKind, 'case_c_adapter_unhealth');
    assert.equal(model.promotedToTop, true);
    assert.equal(model.tone, 'danger');
    assert.equal(model.countdownBar, null);
    assert.match(model.headline, /当前仍为适配器供电/);
  });

  it('Partial / unconfirmed UCI states: does not render green normal_adapter or claim ADAPTER when state or health is null/unknown', () => {
    const missingStateHealthy = deriveUpsPanelModel({
      available: true,
      state: null,
      health: 'HEALTH',
      policyEnabled: false,
      shutdownAfterSec: 300,
    });
    assert.equal(missingStateHealthy.caseKind, 'unconfirmed_state');
    assert.equal(missingStateHealthy.tone, 'warn');
    assert.equal(missingStateHealthy.supplyText, '未知');
    assert.equal(missingStateHealthy.healthText, '正常 (HEALTH)');
    assert.doesNotMatch(missingStateHealthy.headline, /适配器（市电）/);

    const adapterMissingHealth = deriveUpsPanelModel({
      available: true,
      state: 'ADAPTER',
      health: null,
      policyEnabled: true,
      shutdownAfterSec: 300,
    });
    assert.equal(adapterMissingHealth.caseKind, 'unconfirmed_state');
    assert.equal(adapterMissingHealth.tone, 'warn');
    assert.equal(adapterMissingHealth.supplyText, '市电适配器 (ADAPTER)');
    assert.equal(adapterMissingHealth.healthText, '未知');

    const missingStateUnhealthy = deriveUpsPanelModel({
      available: true,
      state: null,
      health: 'UNHEALTH',
      policyEnabled: true,
      shutdownAfterSec: 300,
    });
    assert.equal(missingStateUnhealthy.caseKind, 'case_c_adapter_unhealth');
    assert.equal(missingStateUnhealthy.promotedToTop, true);
    assert.equal(missingStateUnhealthy.supplyText, '未知');
    assert.match(missingStateUnhealthy.headline, /当前供电来源未确认/);
    assert.doesNotMatch(missingStateUnhealthy.headline, /当前仍为适配器供电/);

    const unknownEnum = deriveUpsPanelModel({
      available: true,
      state: 'BYPASS_MODE',
      health: 'DEGRADED',
      policyEnabled: false,
      shutdownAfterSec: 300,
    });
    assert.equal(unknownEnum.caseKind, 'unconfirmed_state');
    assert.equal(unknownEnum.supplyText, '未知 (BYPASS_MODE)');
    assert.equal(unknownEnum.healthText, '未知 (DEGRADED)');
  });
});

describe('SMART Standby & Docker Container View Models', () => {
  it('renders standby drive with neutral standby badge and explicit non-wake notice', () => {
    const vm = deriveSmartDriveModel({
      device: '/dev/sda',
      model: 'WDC WD40EFZX',
      serial: 'WD-12345',
      capacityBytes: 4000787030016,
      rotationRate: 5400,
      standby: true,
      smartAvailable: false,
      smartPassed: null,
      temperatureCelsius: null,
      powerOnHours: null,
      reallocatedSectors: null,
      pendingSectors: null,
      offlineUncorrectable: null,
      crcErrors: null,
    });
    assert.equal(vm.standby, true);
    assert.equal(vm.badgeTone, 'standby');
    assert.equal(vm.standbyNotice, '休眠中 · 本次未读取 SMART（未唤醒磁盘）');
    assert.equal(vm.temperatureText, '未唤醒');
  });

  it('marks miot_central as protected system container and does not fabricate 0% stats for exited containers', () => {
    const sysVm = deriveDockerContainerModel({
      id: 'abc',
      name: 'miot_central',
      image: 'xiaomi/miot_central:1.0',
      state: 'running',
      status: 'Up 3 days',
      ports: '',
      runningFor: '3 days',
      system: true,
      stats: {
        cpuPercent: '1.25%',
        memoryPercent: '2.10%',
        memoryUsage: '84MiB / 4GiB',
        networkIo: '12MB / 8MB',
        blockIo: '0B / 0B',
        pids: '18',
      },
    });
    assert.equal(sysVm.isProtectedSystem, true);
    assert.equal(sysVm.systemBadgeLabel, '系统核心 · 受保护');
    assert.notEqual(sysVm.statsSummary, null);

    const exitedVm = deriveDockerContainerModel({
      id: 'def',
      name: 'jellyfin',
      image: 'jellyfin/jellyfin:latest',
      state: 'exited',
      status: 'Exited (0) 2 hours ago',
      ports: '',
      runningFor: '2 days',
      system: false,
      stats: null,
    });
    assert.equal(exitedVm.isRunning, false);
    assert.equal(exitedVm.statsSummary, null);
  });

  it('formats per-section cache freshness labels with TTL', () => {
    assert.match(deriveDrivesHeaderLabel(1700000000000, 300), /SMART 上次读取 .*（5 分钟缓存）/);
    assert.match(deriveDockerHeaderLabel(1700000000000, 10), /资源统计上次读取 .*（10 秒缓存）/);
  });
});

describe('InteractiveChart geometry & pinned point preservation across polling', () => {
  const samplePoints: HistoryPoint[] = [
    {
      at: 1700000000000,
      cpuPercent: 18.5,
      memoryPercent: 45.0,
      storagePercent: 61.2,
      maxTempCelsius: 42,
      networkBps: 102400,
      diskIoBps: 204800,
    },
    {
      at: 1700000060000,
      cpuPercent: 34.0,
      memoryPercent: 46.2,
      storagePercent: 61.2,
      maxTempCelsius: 45,
      networkBps: 512000,
      diskIoBps: 409600,
    },
    {
      at: 1700000120000,
      cpuPercent: 22.1,
      memoryPercent: 45.8,
      storagePercent: 61.3,
      maxTempCelsius: 43,
      networkBps: 256000,
      diskIoBps: 102400,
    },
  ];

  it('computes SVG coordinates, grid lines, and preserves pinned point when new polling points arrive', () => {
    const geom1 = deriveChartGeometry(samplePoints, 'cpuPercent', 760, 240);
    assert.equal(geom1.plottedPoints.length, 3);
    assert.equal(geom1.segments.length, 1);
    assert.equal(geom1.gridLines.length, 5);

    const pinnedAt = samplePoints[1].at;
    const nextPoints: HistoryPoint[] = [
      ...samplePoints,
      {
        at: 1700000180000,
        cpuPercent: 51.4,
        memoryPercent: 48.0,
        storagePercent: 61.3,
        maxTempCelsius: 47,
        networkBps: 1048576,
        diskIoBps: 819200,
      },
    ];
    const geom2 = deriveChartGeometry(nextPoints, 'cpuPercent', 760, 240);
    const reconciled = reconcileSelectedPoint(geom2.plottedPoints, pinnedAt, null);
    assert.notEqual(reconciled, null);
    assert.equal(reconciled?.at, pinnedAt);
    assert.equal(reconciled?.value, 34.0);

    const nearest = findNearestPointByX(geom2.plottedPoints, geom2.plottedPoints[1].x + 2);
    assert.notEqual(nearest, null);
    assert.equal(nearest?.at, pinnedAt);
  });

  it('scales X axis by actual timestamp and breaks segments across outages or null metric samples', () => {
    const t0 = 1700000000000;
    const gappedPoints: HistoryPoint[] = [
      {
        at: t0,
        cpuPercent: 20,
        memoryPercent: 40,
        storagePercent: 50,
        maxTempCelsius: 40,
        networkBps: 1000,
        diskIoBps: 1000,
      },
      {
        at: t0 + 60_000, // +1 min
        cpuPercent: 25,
        memoryPercent: 41,
        storagePercent: 50,
        maxTempCelsius: 41,
        networkBps: 1200,
        diskIoBps: 1100,
      },
      {
        at: t0 + 120_000, // +2 min: explicit null sample for maxTempCelsius
        cpuPercent: 28,
        memoryPercent: 42,
        storagePercent: 50,
        maxTempCelsius: null,
        networkBps: 1300,
        diskIoBps: 1200,
      },
      {
        at: t0 + 180_000, // +3 min: resumes after null sample
        cpuPercent: 30,
        memoryPercent: 42,
        storagePercent: 50,
        maxTempCelsius: 44,
        networkBps: 1400,
        diskIoBps: 1300,
      },
      {
        at: t0 + 7_200_000, // +120 min (2-hour outage gap)
        cpuPercent: 60,
        memoryPercent: 55,
        storagePercent: 51,
        maxTempCelsius: 52,
        networkBps: 5000,
        diskIoBps: 4000,
      },
    ];

    const tempGeom = deriveChartGeometry(gappedPoints, 'maxTempCelsius', 760, 240);
    // 4 valid points across 3 disconnected segments: [t0, t0+1m], [t0+3m], [t0+120m]
    assert.equal(tempGeom.plottedPoints.length, 4);
    assert.equal(tempGeom.segments.length, 3);
    assert.equal(tempGeom.segments[0].length, 2);
    assert.equal(tempGeom.segments[1].length, 1);
    assert.equal(tempGeom.segments[2].length, 1);

    // Verify X coordinate is proportional to timestamp, not point index:
    // t0+1m is 1/120th of the 2-hour window, so its X must be very close to padLeft (56),
    // nowhere near padLeft + 0.33 * plotW (~283).
    assert.equal(tempGeom.plottedPoints[0].x, 56);
    assert.ok(
      tempGeom.plottedPoints[1].x < 70,
      `Expected t0+1m X (${tempGeom.plottedPoints[1].x}) to reflect 1/120 of 2h span (< 70)`,
    );
    assert.equal(tempGeom.plottedPoints[3].x, 740);

    // Line path contains 3 separate 'M ' move commands for the 3 segments
    const moveCommands = tempGeom.linePath.match(/M /g) ?? [];
    assert.equal(moveCommands.length, 3);
  });
});

describe('DeviceManagerRuntimeController & Workbench Integration (Slow Poll, GET↔POST Interleaving, SSR DOM)', () => {
  it('handles slow 3s requests under 2s polling without starvation and cleans up timers/listeners on stop()', async () => {
    const intervals = new Map<number, { fn: () => void; ms: number }>();
    const listeners = new Map<string, () => void>();
    let nextTimerId = 1;
    const pendingLiveResolvers: Array<(payload: LiveSnapshotPayload) => void> = [];
    const liveUpdates: LiveSnapshotPayload[] = [];
    const toasts: string[] = [];

    const ctrl = createDeviceManagerRuntimeController({
      basePath: '/plugin/10001/pluginhub/apps/devicemanager',
      sessionToken: 'sess-1',
      csrfToken: 'csrf-1',
      setIntervalImpl: (fn, ms) => {
        const id = nextTimerId++;
        intervals.set(id, { fn, ms });
        return id;
      },
      clearIntervalImpl: (id) => {
        intervals.delete(id as number);
      },
      documentLike: {
        hidden: false,
        addEventListener: (type, fn) => listeners.set(type, fn),
        removeEventListener: (type) => listeners.delete(type),
      },
      fetchImpl: (async (url: string) => {
        if (url.endsWith('/api/live')) {
          const body = await new Promise<LiveSnapshotPayload>((resolve) => {
            pendingLiveResolvers.push(resolve);
          });
          return {
            ok: true,
            status: 200,
            json: async () => body,
          } as Response;
        }
        return {
          ok: true,
          status: 200,
          json: async () => ({ ok: true, sampledAtMs: 1000 }),
        } as Response;
      }) as typeof fetch,
      onLiveUpdate: (updater) => {
        const next = updater(liveUpdates[liveUpdates.length - 1] ?? null);
        if (next) liveUpdates.push(next);
      },
      onDetailsUpdate: () => {},
      onToast: (msg) => toasts.push(msg),
    });

    // t = 0s: start() issues live request #1
    ctrl.start();
    assert.equal(intervals.size, 2);
    assert.equal(listeners.size, 1);
    assert.equal(pendingLiveResolvers.length, 1);

    // t = 2s: 2s interval fires while request #1 is still in flight (3s latency)
    const liveInterval = [...intervals.values()].find((item) => item.ms === 2000)!;
    liveInterval.fn();
    // Backpressure must skip issuing a duplicate overlapping request
    assert.equal(pendingLiveResolvers.length, 1);

    // t = 3s: request #1 completes and MUST be accepted (no starvation)
    pendingLiveResolvers[0]({ ok: true, updatedAt: '12:00:03' });
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(liveUpdates.length, 1);
    assert.equal(liveUpdates[0].updatedAt, '12:00:03');

    // t = 4s: next 2s interval fires and issues request #2 now that #1 settled
    liveInterval.fn();
    assert.equal(pendingLiveResolvers.length, 2);
    pendingLiveResolvers[1]({ ok: true, updatedAt: '12:00:05' });
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(liveUpdates.length, 2);
    assert.equal(liveUpdates[1].updatedAt, '12:00:05');
    assert.equal(toasts.length, 0);

    // stop() cleans up intervals and visibilitychange listener
    ctrl.stop();
    assert.equal(intervals.size, 0);
    assert.equal(listeners.size, 0);
  });

  it('recovers automatically when an in-flight GET hangs indefinitely via AbortController timeout watchdog and aborts cleanly on stop()', async () => {
    const intervals = new Map<number, { fn: () => void; ms: number }>();
    const timeouts = new Map<number, { fn: () => void; ms: number }>();
    let nextTimerId = 1;
    let liveAttempt = 0;
    const abortedSignals: boolean[] = [];
    const liveUpdates: LiveSnapshotPayload[] = [];
    const toasts: string[] = [];

    const ctrl = createDeviceManagerRuntimeController({
      basePath: '/plugin/10001/pluginhub/apps/devicemanager',
      sessionToken: 'sess-1',
      csrfToken: 'csrf-1',
      liveTimeoutMs: 5000,
      setIntervalImpl: (fn, ms) => {
        const id = nextTimerId++;
        intervals.set(id, { fn, ms });
        return id;
      },
      clearIntervalImpl: (id) => {
        intervals.delete(id as number);
      },
      setTimeoutImpl: (fn, ms) => {
        const id = nextTimerId++;
        timeouts.set(id, { fn, ms });
        return id;
      },
      clearTimeoutImpl: (id) => {
        timeouts.delete(id as number);
      },
      documentLike: {
        hidden: false,
        addEventListener: () => {},
        removeEventListener: () => {},
      },
      fetchImpl: (async (url: string, init?: RequestInit) => {
        if (url.endsWith('/api/live')) {
          liveAttempt += 1;
          const signal = init?.signal;
          if (liveAttempt === 1 || liveAttempt === 3) {
            // Attempt #1 and #3 hang forever until aborted
            return new Promise<Response>(() => {
              signal?.addEventListener('abort', () => {
                abortedSignals.push(true);
              });
            });
          }
          // Attempt #2 succeeds immediately after attempt #1 times out
          return {
            ok: true,
            status: 200,
            json: async () => ({ ok: true, updatedAt: '12:00:10' }),
          } as Response;
        }
        return {
          ok: true,
          status: 200,
          json: async () => ({ ok: true }),
        } as Response;
      }) as typeof fetch,
      onLiveUpdate: (updater) => {
        const next = updater(liveUpdates[liveUpdates.length - 1] ?? null);
        if (next) liveUpdates.push(next);
      },
      onDetailsUpdate: () => {},
      onToast: (msg) => toasts.push(msg),
    });

    ctrl.start();
    assert.equal(liveAttempt, 1);

    // While attempt #1 is hung, 2s interval is blocked by backpressure
    const liveInterval = [...intervals.values()].find((item) => item.ms === 2000)!;
    liveInterval.fn();
    assert.equal(liveAttempt, 1);

    // Fire the 5000ms live timeout watchdog for hung attempt #1
    const liveWatchdog = [...timeouts.values()].find((item) => item.ms === 5000)!;
    liveWatchdog.fn();
    await new Promise((r) => setTimeout(r, 0));

    // Verify AbortSignal was aborted, timeout toast reported, and inFlightSeq released
    assert.equal(abortedSignals.length, 1);
    assert.equal(toasts.length, 1);
    assert.match(toasts[0], /超时/);
    assert.equal(ctrl.getState().seqTracker.live.inFlightSeq, null);

    // Next 2s interval automatically recovers and issues attempt #2 which succeeds
    liveInterval.fn();
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(liveAttempt, 2);
    assert.equal(liveUpdates.length, 1);
    assert.equal(liveUpdates[0].updatedAt, '12:00:10');

    // Start hung attempt #3, then call stop(): must abort signal without emitting a toast
    liveInterval.fn();
    assert.equal(liveAttempt, 3);
    const toastCountBeforeStop = toasts.length;
    ctrl.stop();
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(abortedSignals.length, 2);
    assert.equal(toasts.length, toastCountBeforeStop);
    assert.equal(timeouts.size, 0);
  });

  it('prevents an earlier in-flight GET /api/live from overwriting a newer POST /api/ups/policy response', async () => {
    let resolveStaleGet!: (val: LiveSnapshotPayload) => void;
    let resolvePost!: (val: { ok: boolean; ups: LiveSnapshotPayload['ups'] }) => void;
    let resolveFollowUpGet!: (val: LiveSnapshotPayload) => void;
    let liveCallCount = 0;

    const stateBox: { live: LiveSnapshotPayload | null } = { live: null };
    const toasts: string[] = [];

    const ctrl = createDeviceManagerRuntimeController({
      basePath: '/plugin/10001/pluginhub/apps/devicemanager',
      sessionToken: 'sess-1',
      csrfToken: 'csrf-1',
      fetchImpl: (async (url: string, init?: RequestInit) => {
        if (url.endsWith('/api/ups/policy') && init?.method === 'POST') {
          const body = await new Promise<{ ok: boolean; ups: LiveSnapshotPayload['ups'] }>(
            (resolve) => {
              resolvePost = resolve;
            },
          );
          return {
            ok: true,
            status: 200,
            json: async () => body,
          } as Response;
        }
        if (url.endsWith('/api/live')) {
          liveCallCount += 1;
          if (liveCallCount === 1) {
            const body = await new Promise<LiveSnapshotPayload>((resolve) => {
              resolveStaleGet = resolve;
            });
            return { ok: true, status: 200, json: async () => body } as Response;
          }
          const body = await new Promise<LiveSnapshotPayload>((resolve) => {
            resolveFollowUpGet = resolve;
          });
          return { ok: true, status: 200, json: async () => body } as Response;
        }
        return { ok: true, status: 200, json: async () => ({ ok: true }) } as Response;
      }) as typeof fetch,
      onLiveUpdate: (updater) => {
        stateBox.live = updater(stateBox.live);
      },
      onDetailsUpdate: () => {},
      onToast: (msg) => toasts.push(msg),
    });

    // 1. Start GET /api/live #1 (which will return stale policyEnabled: false)
    const get1Promise = ctrl.fetchLive();

    // 2. While GET #1 is in flight, user enables UPS policy via POST /api/ups/policy
    const postPromise = ctrl.toggleUpsPolicy(true);

    // 3. POST succeeds first with policyEnabled=true, timer.active=false (snapshot before next tick)
    resolvePost({
      ok: true,
      ups: {
        available: true,
        state: 'UPS',
        health: 'HEALTH',
        policyEnabled: true,
        shutdownAfterSec: 300,
        timer: { active: false, elapsedSec: 0, remainingSec: null, startedAt: null },
      },
    });
    await postPromise;

    assert.equal(stateBox.live?.ups?.policyEnabled, true);
    const pendingModel = deriveUpsPanelModel(stateBox.live?.ups);
    assert.equal(pendingModel.caseKind, 'case_b_ups_pending_timer');
    assert.equal(pendingModel.countdownBar, null);

    // 4. Stale GET #1 finishes AFTER POST with old policyEnabled=false — MUST be ignored!
    resolveStaleGet({
      ok: true,
      ups: {
        available: true,
        state: 'UPS',
        health: 'HEALTH',
        policyEnabled: false,
        shutdownAfterSec: 300,
        timer: { active: false, elapsedSec: 0, remainingSec: null, startedAt: null },
      },
    });
    await get1Promise;
    assert.equal(
      stateBox.live?.ups?.policyEnabled,
      true,
      'Stale pre-mutation GET /api/live must not overwrite POST /api/ups/policy state',
    );

    // 5. Follow-up GET #2 triggered after POST returns backend-confirmed timer.active=true
    resolveFollowUpGet({
      ok: true,
      ups: {
        available: true,
        state: 'UPS',
        health: 'HEALTH',
        policyEnabled: true,
        shutdownAfterSec: 300,
        timer: { active: true, elapsedSec: 15, remainingSec: 285, startedAt: 1700000000 },
      },
    });
    await new Promise((r) => setTimeout(r, 0));
    const activeModel = deriveUpsPanelModel(stateBox.live?.ups);
    assert.equal(activeModel.caseKind, 'case_b_ups_countdown');
    assert.notEqual(activeModel.countdownBar, null);
    assert.equal(activeModel.countdownBar?.valueLabel, '预计 04 分 45 秒 后安全关机');
  });

  it('renders DeviceManagerApp markup accurately for pending UPS timer, partial UCI state, and segmented 24h chart', () => {
    const pendingTimerLive: LiveSnapshotPayload = {
      ok: true,
      updatedAt: '14:32:08',
      ups: {
        available: true,
        state: 'UPS',
        health: 'HEALTH',
        policyEnabled: true,
        shutdownAfterSec: 300,
        timer: { active: false, elapsedSec: 0, remainingSec: null, startedAt: null },
      },
    };
    const gappedDetails: DetailsSnapshotPayload = {
      ok: true,
      history: {
        intervalSec: 60,
        maxPoints: 1440,
        points: [
          {
            at: 1700000000000,
            cpuPercent: 15,
            memoryPercent: 40,
            storagePercent: 50,
            maxTempCelsius: 40,
            networkBps: 1000,
            diskIoBps: 1000,
          },
          {
            at: 1700000060000,
            cpuPercent: 20,
            memoryPercent: 41,
            storagePercent: 50,
            maxTempCelsius: 41,
            networkBps: 1000,
            diskIoBps: 1000,
          },
          {
            at: 1700007200000, // 2h gap
            cpuPercent: 55,
            memoryPercent: 48,
            storagePercent: 50,
            maxTempCelsius: 46,
            networkBps: 2000,
            diskIoBps: 2000,
          },
        ],
      },
    };

    const htmlPending = renderToStaticMarkup(
      React.createElement(DeviceManagerApp, {
        context: {
          initialLive: pendingTimerLive,
          initialDetails: gappedDetails,
        },
      }),
    );
    assert.match(htmlPending, /id="upsPanel" data-placement="top-promoted" data-case="case_b_ups_pending_timer"/);
    assert.match(htmlPending, /等待后端确认计时/);
    assert.doesNotMatch(htmlPending, /id="upsCountdownBar"/);

    const partialUciLive: LiveSnapshotPayload = {
      ok: true,
      updatedAt: '14:35:00',
      ups: {
        available: true,
        state: null,
        health: 'HEALTH',
        policyEnabled: false,
        shutdownAfterSec: 300,
      },
    };
    const htmlPartial = renderToStaticMarkup(
      React.createElement(DeviceManagerApp, {
        context: {
          initialLive: partialUciLive,
        },
      }),
    );
    assert.match(htmlPartial, /UPS 状态未完整确认/);
    assert.doesNotMatch(htmlPartial, /市电供电正常/);
  });

  it('reconciles authoritative state via forced GET before unlocking mutating when POST /api/ups/policy times out, surfaces persistent unconfirmed state when reconciliation fails, and aborts all concurrent forced GETs on stop()', async () => {
    const stateBox: { live: LiveSnapshotPayload | null } = {
      live: {
        ok: true,
        ups: {
          available: true,
          state: 'ADAPTER',
          health: 'HEALTH',
          policyEnabled: false,
          shutdownAfterSec: 300,
        },
      },
    };
    const toasts: string[] = [];
    const mutatingTransitions: boolean[] = [];
    const syncStateTransitions: string[] = [];
    const timeouts = new Map<number, { fn: () => void; ms: number }>();
    let nextTimeoutId = 1;
    let postCallCount = 0;
    const postPayloads: Array<{ enabled: boolean; clientId?: string; clientSeq?: number }> = [];
    let postSignalAborted = false;
    const reconcileGetResolvers: Array<{
      resolve: (payload: LiveSnapshotPayload) => void;
      reject: (err: Error) => void;
    }> = [];
    const liveAbortSignals: AbortSignal[] = [];

    const controller = createDeviceManagerRuntimeController({
      basePath: '/plugin/10001/devicemanager',
      sessionToken: 'sess-token-4',
      csrfToken: 'csrf-token-4',
      clientId: 'client-r4',
      liveTimeoutMs: 5000,
      policyTimeoutMs: 4000,
      setIntervalImpl: () => 1,
      clearIntervalImpl: () => {},
      setTimeoutImpl: (fn, ms) => {
        const id = nextTimeoutId++;
        timeouts.set(id, { fn, ms });
        return id;
      },
      clearTimeoutImpl: (id) => {
        timeouts.delete(id as number);
      },
      fetchImpl: (async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith('/api/ups/policy') && init?.method === 'POST') {
          postCallCount += 1;
          postPayloads.push(JSON.parse(String(init.body)));
          init.signal?.addEventListener('abort', () => {
            postSignalAborted = true;
          });
          // Simulate hung POST where server already committed policyEnabled=true before response stalled
          return new Promise<Response>(() => {});
        }
        if (url.endsWith('/api/live')) {
          if (init?.signal) {
            liveAbortSignals.push(init.signal);
          }
          return new Promise<Response>((resolve, reject) => {
            reconcileGetResolvers.push({
              resolve: (payload) => {
                resolve({
                  ok: true,
                  status: 200,
                  json: async () => payload,
                } as Response);
              },
              reject,
            });
          });
        }
        throw new Error(`Unexpected URL: ${url}`);
      }) as typeof fetch,
      onLiveUpdate: (updater) => {
        stateBox.live = updater(stateBox.live);
      },
      onDetailsUpdate: () => {},
      onToast: (msg) => {
        toasts.push(msg);
      },
      onMutatingChange: (m) => {
        mutatingTransitions.push(m);
      },
      onPolicySyncStateChange: (s) => {
        syncStateTransitions.push(s);
      },
    });

    const togglePromise = controller.toggleUpsPolicy(true);
    assert.equal(controller.getState().mutating, true, 'mutating must be true while POST is in flight');
    assert.equal(controller.getState().policySyncState, 'submitting');
    assert.deepEqual(postPayloads[0], { enabled: true, clientId: 'client-r4', clientSeq: 1 });

    // Concurrent second toggle while POST is in flight must be ignored
    await controller.toggleUpsPolicy(false);
    assert.equal(postCallCount, 1, 'Second toggle while POST is in flight must not issue another POST');

    // Trigger the 4000ms policy timeout watchdog
    const policyTimerEntry = [...timeouts.entries()].find(([, v]) => v.ms === 4000);
    assert.notEqual(policyTimerEntry, undefined, 'POST /api/ups/policy must arm a timeout watchdog');
    policyTimerEntry?.[1].fn();
    await new Promise((r) => setTimeout(r, 0));

    // CRITICAL Round 4 check: While reconciliation GET /api/live is still in flight,
    // mutating MUST remain true and policySyncState MUST be 'reconciling'!
    assert.equal(postSignalAborted, true, 'Hung POST /api/ups/policy must be aborted on timeout');
    assert.equal(
      reconcileGetResolvers.length,
      1,
      'Timeout recovery must immediately start forced GET /api/live reconciliation',
    );
    assert.equal(
      controller.getState().mutating,
      true,
      'mutating lock must remain true until reconciliation GET completes',
    );
    assert.equal(controller.getState().policySyncState, 'reconciling');

    // Attempting another toggle while reconciliation GET is still in flight MUST be blocked!
    await controller.toggleUpsPolicy(false);
    assert.equal(
      postCallCount,
      1,
      'Toggling while reconciliation GET is still in flight must be blocked',
    );

    // Now resolve the reconciliation GET with server-committed policyEnabled=true
    reconcileGetResolvers[0].resolve({
      ok: true,
      ups: {
        available: true,
        state: 'ADAPTER',
        health: 'HEALTH',
        policyEnabled: true,
        shutdownAfterSec: 300,
      },
    });
    await togglePromise;

    assert.equal(
      controller.getState().mutating,
      false,
      'mutating lock must be released once reconciliation GET completes',
    );
    assert.equal(controller.getState().policySyncState, 'idle');
    assert.deepEqual(mutatingTransitions, [true, false]);
    assert.deepEqual(syncStateTransitions, ['submitting', 'reconciling', 'idle']);
    assert.equal(
      stateBox.live?.ups?.policyEnabled,
      true,
      'Reconciled GET /api/live must sync UI with server-committed policyEnabled=true',
    );

    // Scenario 2: POST #2 times out AND reconciliation GET also fails -> enters persistent 'unconfirmed' state (unlocked)
    const toggle2Promise = controller.toggleUpsPolicy(false);
    assert.equal(postCallCount, 2);
    assert.deepEqual(postPayloads[1], { enabled: false, clientId: 'client-r4', clientSeq: 2 });
    const policyTimerEntry2 = [...timeouts.entries()].find(([, v]) => v.ms === 4000);
    policyTimerEntry2?.[1].fn();
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(reconcileGetResolvers.length, 2);
    reconcileGetResolvers[1].reject(new Error('Network down'));
    await toggle2Promise;

    assert.equal(controller.getState().mutating, false, 'UI must not deadlock when reconciliation GET fails');
    assert.equal(
      controller.getState().policySyncState,
      'unconfirmed',
      'Failed reconciliation GET must leave policySyncState in persistent unconfirmed state',
    );

    // Render DeviceManagerApp in 'unconfirmed' state and verify persistent banner + resync button
    const htmlUnconfirmed = renderToStaticMarkup(
      React.createElement(DeviceManagerApp, {
        context: {
          initialLive: stateBox.live,
          initialPolicySyncState: 'unconfirmed',
        },
      }),
    );
    assert.match(htmlUnconfirmed, /id="upsSyncUnconfirmedBanner"/);
    assert.match(htmlUnconfirmed, /id="upsResyncBtn"/);
    assert.match(htmlUnconfirmed, /重新同步状态/);

    // Subsequent successful live GET automatically clears 'unconfirmed' back to 'idle'
    const resyncPromise = controller.fetchLive({ force: true });
    reconcileGetResolvers[2].resolve({
      ok: true,
      ups: {
        available: true,
        state: 'ADAPTER',
        health: 'HEALTH',
        policyEnabled: false,
        shutdownAfterSec: 300,
      },
    });
    await resyncPromise;
    assert.equal(controller.getState().policySyncState, 'idle');

    // Issue two concurrent forced live GETs and verify stop() aborts both
    void controller.fetchLive({ force: true });
    void controller.fetchLive({ force: true });
    const len = liveAbortSignals.length;
    controller.stop();
    assert.equal(liveAbortSignals[len - 2].aborted, true, 'First concurrent forced GET must be aborted on stop()');
    assert.equal(liveAbortSignals[len - 1].aborted, true, 'Second concurrent forced GET must be aborted on stop()');
  });

  it('generates distinct per-mount clientId when sessionToken is reused across remounts and never shows false success toast when applied=false', async () => {
    const serverClientSeqs = new Map<string, number>();
    let serverPolicyEnabled = false;
    const toasts: string[] = [];
    const stateBox: { live: LiveSnapshotPayload | null } = {
      live: {
        ok: true,
        ups: {
          available: true,
          state: 'ADAPTER',
          health: 'HEALTH',
          policyEnabled: false,
          shutdownAfterSec: 300,
        },
      },
    };

    const sharedFetch: typeof fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith('/api/ups/policy') && init?.method === 'POST') {
        const body = JSON.parse(String(init.body)) as {
          enabled: boolean;
          clientId: string;
          clientSeq: number;
        };
        const lastSeq = serverClientSeqs.get(body.clientId) ?? 0;
        if (body.clientSeq <= lastSeq) {
          return {
            ok: false,
            status: 409,
            json: async () => ({
              ok: false,
              applied: false,
              error: '忽略过期的乱序 UPS 策略请求',
              ups: {
                available: true,
                state: 'ADAPTER',
                health: 'HEALTH',
                policyEnabled: serverPolicyEnabled,
                shutdownAfterSec: 300,
              },
            }),
          } as Response;
        }
        serverClientSeqs.set(body.clientId, body.clientSeq);
        serverPolicyEnabled = Boolean(body.enabled);
        return {
          ok: true,
          status: 200,
          json: async () => ({
            ok: true,
            applied: true,
            ups: {
              available: true,
              state: 'ADAPTER',
              health: 'HEALTH',
              policyEnabled: serverPolicyEnabled,
              shutdownAfterSec: 300,
            },
          }),
        } as Response;
      }
      if (url.endsWith('/api/live')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            ok: true,
            ups: {
              available: true,
              state: 'ADAPTER',
              health: 'HEALTH',
              policyEnabled: serverPolicyEnabled,
              shutdownAfterSec: 300,
            },
          }),
        } as Response;
      }
      throw new Error(`Unexpected URL: ${url}`);
    }) as typeof fetch;

    // Mount #1 with sessionToken 'sess-cookie-reused'
    const ctrl1 = createDeviceManagerRuntimeController({
      basePath: '/plugin/10001/devicemanager',
      sessionToken: 'sess-cookie-reused',
      csrfToken: 'csrf-cookie-reused',
      fetchImpl: sharedFetch,
      setIntervalImpl: () => 1,
      clearIntervalImpl: () => {},
      onLiveUpdate: (u) => {
        stateBox.live = u(stateBox.live);
      },
      onDetailsUpdate: () => {},
      onToast: (m) => toasts.push(m),
    });

    await ctrl1.toggleUpsPolicy(true);
    assert.equal(serverPolicyEnabled, true);
    assert.equal(stateBox.live?.ups?.policyEnabled, true);
    assert.ok(toasts[toasts.length - 1]?.includes('已开启'));
    ctrl1.stop();

    // Mount #2 (user exits and re-enters DeviceManager with the SAME sessionToken 'sess-cookie-reused')
    const ctrl2 = createDeviceManagerRuntimeController({
      basePath: '/plugin/10001/devicemanager',
      sessionToken: 'sess-cookie-reused',
      csrfToken: 'csrf-cookie-reused',
      fetchImpl: sharedFetch,
      setIntervalImpl: () => 1,
      clearIntervalImpl: () => {},
      onLiveUpdate: (u) => {
        stateBox.live = u(stateBox.live);
      },
      onDetailsUpdate: () => {},
      onToast: (m) => toasts.push(m),
    });

    await ctrl2.toggleUpsPolicy(false);
    assert.equal(
      serverPolicyEnabled,
      false,
      'Remounted controller with same sessionToken must use a fresh clientId so seq=1 is applied',
    );
    assert.equal(stateBox.live?.ups?.policyEnabled, false);
    assert.ok(toasts[toasts.length - 1]?.includes('已关闭'));
    assert.equal(serverClientSeqs.size, 2, 'Two mounts must register two distinct clientIds');
    ctrl2.stop();

    // Mount #3: explicitly trigger HTTP 409 (applied=false) by pre-seeding clientId seq=5
    serverClientSeqs.set('stale-client-id', 5);
    const toastsBefore409 = toasts.length;
    let liveReconcileCount409 = 0;
    const ctrl3 = createDeviceManagerRuntimeController({
      basePath: '/plugin/10001/devicemanager',
      sessionToken: 'sess-cookie-reused',
      csrfToken: 'csrf-cookie-reused',
      clientId: 'stale-client-id',
      fetchImpl: (async (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).endsWith('/api/live')) {
          liveReconcileCount409 += 1;
        }
        return sharedFetch(input, init);
      }) as typeof fetch,
      setIntervalImpl: () => 1,
      clearIntervalImpl: () => {},
      onLiveUpdate: (u) => {
        stateBox.live = u(stateBox.live);
      },
      onDetailsUpdate: () => {},
      onToast: (m) => toasts.push(m),
    });

    // Attempt to enable (true) while server has serverPolicyEnabled=false and rejects seq=1 <= 5 with 409
    await ctrl3.toggleUpsPolicy(true);
    const newToasts = toasts.slice(toastsBefore409);
    assert.ok(
      !newToasts.some((msg) => msg.includes('已开启')),
      '409 applied=false response must NEVER emit a false success toast',
    );
    assert.ok(
      newToasts.some((msg) => msg.includes('忽略过期的乱序 UPS 策略请求')),
      '409 applied=false response must surface rejection error message',
    );
    assert.equal(liveReconcileCount409, 1, '409 rejection must trigger forced GET /api/live reconciliation');
    assert.equal(stateBox.live?.ups?.policyEnabled, false, 'State must remain synced with server false');
    ctrl3.stop();
  });

  it('computes fallback maxCelsius/avgCelsius from sensor readings when summary fields are null', () => {
    const html = renderToStaticMarkup(
      React.createElement(DeviceManagerApp, {
        context: {
          initialLive: {
            ok: true,
            updatedAt: '15:00:00',
            sensors: {
              temperatures: [
                { id: 'hwmon0:temp1', label: 'Core 0', celsius: 42.0, source: 'hwmon' },
                { id: 'thermal_zone0', label: 'acpitz', celsius: 52.0, source: 'thermal' },
              ],
              fans: [
                { id: 'hwmon0:fan1', label: 'Chassis Fan', rpm: 1200, source: 'hwmon' },
              ],
              summary: {
                maxCelsius: null,
                avgCelsius: null,
              },
            },
          },
        },
      }),
    );
    assert.match(html, /52\.0°C/);
    assert.match(html, /47\.0°C/);
    assert.match(html, /1200 RPM/);
  });

  it('isolates embedded ShadowRoot basePath/meta tokens from outer Hub Store document metas', () => {
    const prevDocument = (globalThis as { document?: unknown }).document;
    const prevWindow = (globalThis as { window?: unknown }).window;
    const hostMetas: Record<string, string> = {
      'plugin-base-path': '/plugin/10001/pluginhub',
      'session-token': 'hub-host-session',
      'csrf-token': 'hub-host-csrf',
    };
    const shadowMetas: Record<string, string> = {
      'plugin-base-path': '/plugin/10001/pluginhub/apps/devicemanager',
      'session-token': 'dm-shadow-session',
      'csrf-token': 'dm-shadow-csrf',
    };
    (globalThis as { document?: unknown }).document = {
      querySelector(selector: string) {
        const match = selector.match(/meta\[name="([^"]+)"\]/);
        const name = match?.[1] ?? '';
        return name in hostMetas ? { content: hostMetas[name] } : null;
      },
    };
    (globalThis as { window?: unknown }).window = {
      location: { pathname: '/plugin/10001/pluginhub/index.html' },
    };
    try {
      const emptyShadowHost = {
        querySelector() {
          return null;
        },
      } as unknown as ShadowRoot;
      assert.equal(resolveDeviceManagerBasePath('', emptyShadowHost), '');
      assert.equal(resolveMetaToken('session-token', '', emptyShadowHost), '');
      assert.equal(resolveMetaToken('csrf-token', '', emptyShadowHost), '');

      const populatedShadowHost = {
        querySelector(selector: string) {
          const match = selector.match(/meta\[name="([^"]+)"\]/);
          const name = match?.[1] ?? '';
          return name in shadowMetas ? { content: shadowMetas[name] } : null;
        },
      } as unknown as ShadowRoot;
      assert.equal(
        resolveDeviceManagerBasePath('', populatedShadowHost),
        '/plugin/10001/pluginhub/apps/devicemanager',
      );
      assert.equal(resolveMetaToken('session-token', '', populatedShadowHost), 'dm-shadow-session');
      assert.equal(resolveMetaToken('csrf-token', '', populatedShadowHost), 'dm-shadow-csrf');

      // Standalone document mode still reads document metas when not embedded in ShadowRoot
      assert.equal(resolveDeviceManagerBasePath(''), '/plugin/10001/pluginhub');
      assert.equal(resolveMetaToken('session-token', ''), 'hub-host-session');
      assert.equal(resolveMetaToken('csrf-token', ''), 'hub-host-csrf');
    } finally {
      (globalThis as { document?: unknown }).document = prevDocument;
      (globalThis as { window?: unknown }).window = prevWindow;
    }
  });

  it('clears reconciling state to idle on newer live snapshot without downgrading to unconfirmed if older reconcile fails', async () => {
    const liveQueue: Array<{ resolve: (val: Response) => void; reject: (err: unknown) => void }> = [];
    const transitions: string[] = [];
    let latestLivePolicy = false;

    const ctrl = createDeviceManagerRuntimeController({
      basePath: '/plugin/10001/devicemanager',
      sessionToken: 'sess-reconcile-race',
      csrfToken: 'csrf-reconcile-race',
      policyTimeoutMs: 5000,
      fetchImpl: (async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith('/api/ups/policy') && init?.method === 'POST') {
          return {
            ok: false,
            status: 500,
            json: async () => ({ ok: false, error: 'upstream error' }),
          } as Response;
        }
        if (url.endsWith('/api/live')) {
          return new Promise<Response>((resolve, reject) => {
            liveQueue.push({ resolve, reject });
          });
        }
        throw new Error(`Unexpected URL ${url}`);
      }) as typeof fetch,
      setIntervalImpl: () => 1,
      clearIntervalImpl: () => {},
      onLiveUpdate: (u) => {
        const next = u(null);
        latestLivePolicy = Boolean(next?.ups?.policyEnabled);
      },
      onDetailsUpdate: () => {},
      onToast: () => {},
      onPolicySyncStateChange: (s) => transitions.push(s),
    });

    const togglePromise = ctrl.toggleUpsPolicy(true);
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(ctrl.getState().policySyncState, 'reconciling');
    assert.equal(liveQueue.length, 1);

    // Concurrent manual refresh fires GET #2 while reconcile GET #1 is still pending
    const manualRefreshPromise = ctrl.fetchLive({ force: true });
    assert.equal(liveQueue.length, 2);

    // Newer GET #2 succeeds first -> clears 'reconciling' to 'idle'
    liveQueue[1].resolve({
      ok: true,
      status: 200,
      json: async () => ({
        ok: true,
        ups: {
          available: true,
          state: 'ADAPTER',
          health: 'HEALTH',
          policyEnabled: true,
          shutdownAfterSec: 300,
        },
      }),
    } as Response);
    assert.equal(await manualRefreshPromise, true);
    assert.equal(ctrl.getState().policySyncState, 'idle');
    assert.equal(latestLivePolicy, true);

    // Older reconcile GET #1 fails -> MUST NOT revert 'idle' back to 'unconfirmed'
    liveQueue[0].reject(new Error('older reconcile failed'));
    await togglePromise;
    assert.equal(ctrl.getState().policySyncState, 'idle');
    assert.deepEqual(transitions, ['submitting', 'reconciling', 'idle']);
    ctrl.stop();
  });

  it('guards non-finite telemetry/chart values, distinguishes loading from empty drives/docker, and surfaces channel errors', async () => {
    const geom = deriveChartGeometry(
      [
        { at: 1000, cpuPercent: 15 } as unknown as HistoryPoint,
        { at: 2000, cpuPercent: '' } as unknown as HistoryPoint,
        { at: 3000, cpuPercent: Number.POSITIVE_INFINITY } as unknown as HistoryPoint,
        { at: 4000, cpuPercent: Number.NaN } as unknown as HistoryPoint,
        { at: 5000, cpuPercent: 45 } as unknown as HistoryPoint,
      ],
      'cpuPercent',
      600,
      180,
      180000,
    );
    assert.equal(geom.plottedPoints.length, 2);
    assert.ok(geom.plottedPoints.every((p) => Number.isFinite(p.x) && Number.isFinite(p.y)));
    assert.doesNotMatch(geom.linePath, /NaN|Infinity/);

    const loadingHtml = renderToStaticMarkup(
      React.createElement(DeviceManagerApp, {
        context: {
          initialLive: {
            ok: true,
            cpu: { percent: Number.NaN, cores: 4 },
            memory: { available: true, percent: Number.POSITIVE_INFINITY, usedBytes: 1024, totalBytes: 2048 },
            storage: { percent: Number.NaN, usedBytes: 1024, freeBytes: 3072, totalBytes: 4096 },
            sensors: {
              temperatures: [{ id: 't-nan', label: 'Core 0', celsius: Number.NaN, source: 'hwmon' }],
              fans: [],
              summary: { maxCelsius: Number.NaN, avgCelsius: Number.POSITIVE_INFINITY },
            },
          },
          initialDetails: null,
        },
      }),
    );
    assert.match(loadingHtml, /正在读取物理磁盘 SMART 状态…/);
    assert.match(loadingHtml, /正在读取 Docker 容器状态…/);
    assert.doesNotMatch(loadingHtml, /NaN|Infinity/);
    assert.match(loadingHtml, /不可用/);

    const emptyHtml = renderToStaticMarkup(
      React.createElement(DeviceManagerApp, {
        context: {
          initialLive: { ok: true },
          initialDetails: {
            ok: true,
            drives: { available: true, cachedAtMs: 1000, ttlSec: 60, items: [] },
            docker: {
              available: true,
              cachedAtMs: 1000,
              statsTtlSec: 10,
              serviceActive: true,
              version: '27.0.0',
              error: null,
              containers: [],
            },
          },
        },
      }),
    );
    assert.match(emptyHtml, /暂无匹配的物理磁盘/);
    assert.match(emptyHtml, /当前没有创建的 Docker 容器/);

    const channelErrors: Array<string | null> = [];
    let shouldFail = true;
    const errCtrl = createDeviceManagerRuntimeController({
      basePath: '/plugin/10001/devicemanager',
      sessionToken: 'sess-err',
      csrfToken: 'csrf-err',
      setIntervalImpl: () => 1,
      clearIntervalImpl: () => {},
      fetchImpl: (async () => {
        if (shouldFail) {
          return {
            ok: false,
            status: 503,
            json: async () => ({ ok: false, error: '后端采样暂不可用' }),
          } as Response;
        }
        return {
          ok: true,
          status: 200,
          json: async () => ({ ok: true }),
        } as Response;
      }) as typeof fetch,
      onLiveUpdate: () => {},
      onDetailsUpdate: () => {},
      onToast: () => {},
      onChannelError: (msg) => channelErrors.push(msg),
    });

    assert.equal(await errCtrl.fetchLive({ force: true }), false);
    assert.equal(channelErrors[channelErrors.length - 1], '后端采样暂不可用');
    shouldFail = false;
    assert.equal(await errCtrl.fetchLive({ force: true }), true);
    assert.equal(channelErrors[channelErrors.length - 1], null);
    errCtrl.stop();
  });
});
