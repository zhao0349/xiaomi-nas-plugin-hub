import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import {
  acceptChannelResponse,
  createPollingSequenceTracker,
  deriveChartGeometry,
  deriveDockerContainerModel,
  deriveDockerHeaderLabel,
  deriveDrivesHeaderLabel,
  deriveProgressBarModel,
  deriveSmartDriveModel,
  deriveUpsPanelModel,
  findNearestPointByX,
  issueChannelRequest,
  reconcileSelectedPoint,
  type HistoryPoint,
} from './deviceManagerState.ts';

describe('PollingSequenceTracker (SECURITY_ARCHITECTURE.md §3.4)', () => {
  it('accepts strictly latest sequence per channel and rejects out-of-order responses regardless of wall-clock rollback', () => {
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

  it('Case B: promotes to top with danger tone and Type C countdown bar when UPS battery active and policy enabled', () => {
    const model = deriveUpsPanelModel({
      available: true,
      state: 'UPS',
      health: 'HEALTH',
      policyEnabled: true,
      shutdownAfterSec: 300,
      timer: {
        active: true,
        elapsedSec: 60,
        remainingSec: 240,
        startedAt: 1700000000,
      },
    });
    assert.equal(model.caseKind, 'case_b_ups_countdown');
    assert.equal(model.promotedToTop, true);
    assert.equal(model.tone, 'danger');
    assert.notEqual(model.countdownBar, null);
    assert.equal(model.countdownBar?.valueLabel, '预计 04 分 00 秒 后安全关机');
    assert.match(model.policyOffNotice, /关闭后将立即清除当前关机倒计时/);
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
});
