import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { monitorSampleUrl } from '../components/UpsMonitorConnection';
import {
  acceptChannelResponse,
  canStartChannelPoll,
  completeChannelRequest,
  computeChartPopoverLayout,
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
  mapClientXToChartX,
  mergeHistoryPoints,
  reconcileActiveInspectionPoint,
  reconcileSelectedPoint,
  shouldReportChannelError,
  type HistoryPoint,
} from './deviceManagerState.ts';
import { InteractiveChart } from '../components/InteractiveChart.tsx';
import {
  createDeviceManagerRuntimeController,
  DeviceManagerApp,
  resolveDeviceManagerBasePath,
  resolveMetaToken,
  selectUpsReading, receiveUps,
  type DetailsSnapshotPayload,
  type LiveSnapshotPayload,
} from '../DeviceManagerApp.tsx';

function fakeRes(body: unknown, ok = true, status = 200): Response {
  return { ok, status, json: async () => body } as Response;
}

describe('PollingSequenceTracker (SECURITY_ARCHITECTURE.md §3.4)', () => {
  it('enforces monotonic per-channel sequence, slow-poll backpressure without starvation, and POST invalidation', () => {
    let tracker = createPollingSequenceTracker();
    const req1 = issueChannelRequest(tracker, 'live');
    tracker = req1.nextState;
    assert.equal(canStartChannelPoll(tracker, 'live'), false);

    // Forced req2 arrives before req1 -> req1 is rejected as stale; independent details channel stays unblocked
    const req2 = issueChannelRequest(tracker, 'live');
    tracker = req2.nextState;
    const res2 = acceptChannelResponse(tracker, 'live', req2.requestSeq);
    assert.equal(res2.accepted, true);
    tracker = res2.nextState;
    assert.equal(acceptChannelResponse(tracker, 'live', req1.requestSeq).accepted, false);

    const det1 = issueChannelRequest(tracker, 'details');
    tracker = det1.nextState;
    assert.equal(acceptChannelResponse(tracker, 'details', det1.requestSeq).accepted, true);

    // Completing req1 before req2 must not starve slow polls
    let slowT = createPollingSequenceTracker();
    const s1 = issueChannelRequest(slowT, 'live');
    slowT = s1.nextState;
    const s2 = issueChannelRequest(slowT, 'live');
    slowT = s2.nextState;
    const rs1 = acceptChannelResponse(slowT, 'live', s1.requestSeq);
    assert.equal(rs1.accepted, true);
    slowT = rs1.nextState;
    const rs2 = acceptChannelResponse(slowT, 'live', s2.requestSeq);
    assert.equal(rs2.accepted, true);
    assert.equal(canStartChannelPoll(rs2.nextState, 'live'), true);

    // POST mutation invalidates in-flight GET and suppresses stale error toasts
    let mutT = createPollingSequenceTracker();
    const m1 = issueChannelRequest(mutT, 'live');
    mutT = m1.nextState;
    assert.equal(shouldReportChannelError(mutT, 'live', m1.requestSeq), true);
    mutT = invalidateChannelInFlight(mutT, 'live');
    assert.equal(shouldReportChannelError(mutT, 'live', m1.requestSeq), false);
    assert.equal(acceptChannelResponse(mutT, 'live', m1.requestSeq).accepted, false);
    mutT = completeChannelRequest(mutT, 'live', m1.requestSeq);
    assert.equal(canStartChannelPoll(mutT, 'live'), true);
  });
});

describe('ProgressBar, UPS Panel (3D Orthogonal), SMART & Docker View Models', () => {
  it('derives Type A capacity, Type B task confirmation, and Type C UPS countdown bars', () => {
    const low = deriveProgressBarModel({ kind: 'capacity', percent: 42.3 });
    assert.equal(low.tone, 'normal');
    assert.equal(low.statusLabel, null);
    assert.equal(low.valueLabel, '42.3%');
    const cpuWarn = deriveProgressBarModel({ kind: 'capacity', percent: 78 });
    assert.equal(cpuWarn.tone, 'warn');
    assert.equal(cpuWarn.statusLabel, '负载偏高');
    const cpuDanger = deriveProgressBarModel({ kind: 'capacity', percent: 94.6, resourceKind: 'cpu' });
    assert.equal(cpuDanger.tone, 'danger');
    assert.equal(cpuDanger.statusLabel, '高负载告警');
    const memWarn = deriveProgressBarModel({ kind: 'capacity', percent: 81.2, resourceKind: 'memory' });
    assert.equal(memWarn.tone, 'warn');
    assert.equal(memWarn.statusLabel, '内存占用偏高');
    const memDanger = deriveProgressBarModel({ kind: 'capacity', percent: 93.1, resourceKind: 'memory' });
    assert.equal(memDanger.tone, 'danger');
    assert.equal(memDanger.statusLabel, '内存即将耗尽');
    const storageWarn = deriveProgressBarModel({ kind: 'capacity', percent: 78.9, resourceKind: 'storage' });
    assert.equal(storageWarn.tone, 'warn');
    assert.equal(storageWarn.statusLabel, '存储空间将满');
    const storageDanger = deriveProgressBarModel({ kind: 'capacity', percent: 92.6, resourceKind: 'storage' });
    assert.equal(storageDanger.tone, 'danger');
    assert.equal(storageDanger.statusLabel, '存储空间告急');
    assert.equal(deriveProgressBarModel({ kind: 'capacity', percent: 40, resourceKind: 'storage' }).statusLabel, null);

    const conf = deriveProgressBarModel({ kind: 'task', percent: 100, phase: 'confirming' });
    assert.equal(conf.tone, 'primary');
    assert.equal(conf.statusLabel, '已传输 100% · 正在确认');
    const done = deriveProgressBarModel({ kind: 'task', percent: 100, phase: 'completed' });
    assert.equal(done.tone, 'ok');
    assert.equal(done.statusLabel, '已完成');

    const upsBar = deriveProgressBarModel({ kind: 'ups-countdown', elapsedSec: 78, shutdownAfterSec: 300 });
    assert.equal(upsBar.tone, 'danger-countdown');
    assert.equal(upsBar.fillPercent, 26);
    assert.equal(upsBar.valueLabel, '距插件关机复核 03 分 42 秒');
    assert.match(upsBar.captionLabel ?? '', /01 分 18 秒.*05 分 00 秒.*复核供电和策略.*才请求系统关机/);
  });

  it('derives UPS panel cases (normal, Case A/B active & pending/C, and partial/unknown UCI)', () => {
    const normal = deriveUpsPanelModel({ available: true, state: 'ADAPTER', health: 'HEALTH', policyEnabled: true, shutdownAfterSec: 300 });
    assert.equal(normal.caseKind, 'normal_adapter');
    assert.equal(normal.promotedToTop, false);
    assert.equal(normal.countdownBar, null);
    assert.equal(normal.connectionText, '已连接');
    assert.equal(normal.healthText, '正常');
    assert.equal(normal.devicePowerText, '未知');

    const caseA = deriveUpsPanelModel({ available: true, state: 'UPS', connected: true, health: 'HEALTH', devicePower: 'sleep', policyEnabled: false, shutdownAfterSec: 300 });
    assert.equal(caseA.caseKind, 'case_a_ups_no_policy');
    assert.equal(caseA.promotedToTop, true);
    assert.equal(caseA.tone, 'warn');
    assert.equal(caseA.supplyText, 'UPS 电池供电');
    assert.equal(caseA.healthText, '正常');
    assert.equal(caseA.devicePowerText, '存储休眠保护模式');
    assert.match(caseA.headline, /原厂存储已进入休眠保护/);
    assert.match(caseA.description, /原厂存储保护独立生效/);

    const caseBActive = deriveUpsPanelModel({
      available: true, state: 'UPS', health: 'HEALTH', devicePower: 'sleep', policyEnabled: true, shutdownAfterSec: 300,
      timer: { active: true, elapsedSec: 60, remainingSec: 215, startedAt: 1700000000 },
    });
    assert.equal(caseBActive.caseKind, 'case_b_ups_countdown');
    assert.equal(caseBActive.tone, 'danger');
    assert.match(caseBActive.headline, /原厂存储已进入休眠保护/);
    assert.equal(caseBActive.countdownBar?.valueLabel, '距插件关机复核 03 分 35 秒');
    assert.match(caseBActive.policyOffNotice, /关闭开关会清除插件倒计时/);

    const caseBPending = deriveUpsPanelModel({
      available: true, state: 'UPS', health: 'HEALTH', policyEnabled: true, shutdownAfterSec: 300,
      timer: { active: false, elapsedSec: 0, remainingSec: null, startedAt: null },
    });
    assert.equal(caseBPending.caseKind, 'case_b_ups_pending_timer');
    assert.equal(caseBPending.countdownBar, null);
    assert.match(caseBPending.description, /等待服务端确认倒计时/);

    const outage = { available: true, state: 'UPS', health: 'HEALTH', devicePower: 'sleep', policyEnabled: true, shutdownAfterSec: 300 };
    const due = { active: true, elapsedSec: 300, remainingSec: 0, startedAt: 1700000000 };
    const reviewing = deriveUpsPanelModel({ ...outage, timer: due });
    assert.equal(reviewing.countdownBar, null);
    assert.match(reviewing.headline, /等待请求结果/);
    for (const [shutdownRequest, label] of [
      ['pending', '插件正在请求系统关机'], ['accepted', '插件已请求系统关机'],
      ['failed', '插件关机请求失败'], ['unconfirmed', '插件关机请求结果未确认'],
    ] as const) {
      const retryInSec = shutdownRequest === 'failed' || shutdownRequest === 'unconfirmed' ? 24 : null;
      const timer = { ...due, active: false, remainingSec: null, shutdownRequest, retryInSec };
      const result = deriveUpsPanelModel({ ...outage, timer });
      assert.equal(result.headline, label);
      assert.equal(result.countdownBar, null);
      assert.match(result.description, /原厂存储已进入休眠保护/);
      assert.equal(result.description.includes('24 秒后可重试'), retryInSec === 24);
      if (shutdownRequest === 'accepted') assert.match(result.policyOffNotice, /不会撤销这次请求/);

      const stale = deriveUpsPanelModel({ ...outage, timer }, true, '18:51:00');
      assert.equal(stale.countdownBar, null);
      assert.ok(stale.description.includes(`上次采样时，${label}`));
      assert.match(stale.description, /主机是否已关机均无法确认/);
      assert.doesNotMatch(stale.description, /可重试/);
    }
    for (const firmware of [
      { available: true, state: null, devicePower: 'sleep', health: 'HEALTH' },
      { available: false, state: null, devicePower: null, health: null },
    ]) {
      const unknownSupply = { ...outage, ...firmware, timer: { ...due, active: false, remainingSec: null, shutdownRequest: 'accepted' as const } };
      const result = deriveUpsPanelModel(unknownSupply);
      assert.equal(result.headline, '插件已请求系统关机');
      assert.equal(result.supplyText, '未知');
      assert.match(result.description, /供电来源.*未知/);
      assert.equal(result.countdownBar, null);
      assert.equal(result.devicePowerText, firmware.devicePower === 'sleep' ? '存储休眠保护模式' : '未知');
      const lost = deriveUpsPanelModel(unknownSupply, true);
      assert.equal(lost.promotedToTop, true);
      assert.match(lost.description, /上次采样时，插件已请求系统关机/);
    }

    const caseC = deriveUpsPanelModel({ available: true, state: 'ADAPTER', health: 'UNHEALTH', policyEnabled: true, shutdownAfterSec: 300 });
    assert.equal(caseC.caseKind, 'case_c_adapter_unhealth');
    assert.equal(caseC.tone, 'danger');
    assert.match(caseC.description, /当前仍为适配器供电/);
    assert.equal(caseC.healthText, '异常');

    const restored = deriveUpsPanelModel({ available: true, state: 'ADAPTER', health: 'HEALTH', devicePower: 'sleep', policyEnabled: true, shutdownAfterSec: 300 });
    assert.match(restored.headline, /市电适配器供电.*仍处于休眠保护/);
    assert.equal(restored.promotedToTop, true);
    assert.equal(restored.countdownBar, null);

    // Partial / unknown UCI states must never fabricate green normal_adapter or ADAPTER claim
    const missState = deriveUpsPanelModel({ available: true, state: null, health: 'HEALTH', policyEnabled: false, shutdownAfterSec: 300 });
    assert.equal(missState.caseKind, 'unconfirmed_state');
    assert.equal(missState.supplyText, '未知');
    assert.equal(missState.healthText, '未知');
    assert.equal(missState.connectionText, '未知');
    const disconnected = deriveUpsPanelModel({ available: true, state: 'DISABLE', health: 'HEALTH', connected: false, devicePower: 'wake', policyEnabled: true, shutdownAfterSec: 300 });
    assert.equal(disconnected.caseKind, 'disconnected');
    assert.equal(disconnected.connectionText, '未连接');
    assert.equal(disconnected.healthText, '不适用');
    assert.equal(disconnected.supplyText, '未知');
    assert.equal(disconnected.devicePowerText, '唤醒模式');
    assert.equal(disconnected.countdownBar, null);
    const missHealth = deriveUpsPanelModel({ available: true, state: 'ADAPTER', health: null, policyEnabled: true, shutdownAfterSec: 300 });
    assert.equal(missHealth.caseKind, 'unconfirmed_state');
    assert.equal(missHealth.healthText, '未知');
    const missStateUnhealth = deriveUpsPanelModel({ available: true, state: null, health: 'UNHEALTH', policyEnabled: true, shutdownAfterSec: 300 });
    assert.equal(missStateUnhealth.caseKind, 'case_c_adapter_unhealth');
    assert.match(missStateUnhealth.description, /当前供电来源未确认/);
    const unk = deriveUpsPanelModel({ available: true, state: 'BYPASS_MODE', health: 'DEGRADED', policyEnabled: false, shutdownAfterSec: 300 });
    assert.equal(unk.supplyText, '未知 (BYPASS_MODE)');
    assert.equal(unk.healthText, '未知 (DEGRADED)');
  });

  it('derives SMART standby, miot_central protected Docker model, and cache freshness TTL labels', () => {
    const drive = deriveSmartDriveModel({
      device: '/dev/sda', model: 'WDC WD40EFZX', serial: 'WD-1', capacityBytes: 4000787030016,
      rotationRate: 5400, standby: true, smartAvailable: false, smartPassed: null,
      temperatureCelsius: null, powerOnHours: null, reallocatedSectors: null,
      pendingSectors: null, offlineUncorrectable: null, crcErrors: null,
    });
    assert.equal(drive.badgeTone, 'standby');
    assert.equal(drive.standbyNotice, '休眠中 · 本次未读取 SMART（未唤醒磁盘）');
    assert.equal(drive.temperatureText, '未唤醒');

    const sysVm = deriveDockerContainerModel({
      id: 'abc', name: 'miot_central', image: 'xiaomi/miot_central:1.0', state: 'running',
      status: 'Up 3d', ports: '', runningFor: '3d', system: true,
      stats: { cpuPercent: '1.25%', memoryPercent: '2.10%', memoryUsage: '84MiB', networkIo: '12MB', blockIo: '0B', pids: '18' },
    });
    assert.equal(sysVm.isProtectedSystem, true);
    assert.equal(sysVm.systemBadgeLabel, '系统核心 · 受保护');
    assert.notEqual(sysVm.statsSummary, null);

    const exited = deriveDockerContainerModel({
      id: 'def', name: 'jellyfin', image: 'jellyfin:latest', state: 'exited',
      status: 'Exited', ports: '', runningFor: '2d', system: false, stats: null,
    });
    assert.equal(exited.isRunning, false);
    assert.equal(exited.statsSummary, null);

    assert.match(deriveDrivesHeaderLabel(1700000000000, 300), /5 分钟缓存/);
    assert.match(deriveDockerHeaderLabel(1700000000000, 10), /10 秒缓存/);
  });
});

describe('InteractiveChart Geometry, Gaps, Non-Finite Guards & Pinned Point', () => {
  it('plots signed used-space changes from the first valid reading in the last 24 hours', () => {
    const end = 1700000000000;
    const day = 24 * 60 * 60_000;
    const mb = 1024 ** 2;
    const point = (at: number, used?: number | null): HistoryPoint => ({
      at, storageUsedBytes: used, storagePercent: 61, cpuPercent: null, memoryPercent: null,
      diskIoBps: null, networkBps: null, maxTempCelsius: null,
    });
    const points = [
      point(end - day - 1, 3000 * mb), point(end - day), point(end - 240_000, 300 * mb),
      point(end - 180_000, 550 * mb), point(end - 120_000, null), point(end - 60_000, 0), point(end),
    ];
    const chart = deriveChartGeometry(points, 'storageUsedBytes');
    assert.deepEqual(chart.timeDomain, [end - day, end]);
    assert.deepEqual(chart.segments.map(seg => seg.map(p => p.formattedValue)), [['0 B', '+250.0 MB'], ['-300.0 MB']]);
    assert.equal(chart.latestPoint?.formattedValue, '-300.0 MB');
    assert.deepEqual(chart.gridLines.map(line => line.label), ['+500.0 MB', '+250.0 MB', '0 B', '-250.0 MB', '-500.0 MB']);
    const zeroY = chart.gridLines[2].y;
    assert.equal(chart.plottedPoints[0].y, zeroY);
    assert.ok(chart.plottedPoints[1].y < zeroY && chart.plottedPoints[2].y > zeroY);
    assert.ok(chart.areaPath.startsWith(`M ${chart.plottedPoints[0].x} ${zeroY} `));

    const expanded = deriveChartGeometry([point(end - 60_000, 1024 * mb), point(end, 0)], 'storageUsedBytes');
    assert.equal(expanded.gridLines[0].label, '+1.00 GB');
    assert.equal(expanded.gridLines[4].label, '-1.00 GB');
    const nextDay = deriveChartGeometry([...points, point(end + day - 180_000, 600 * mb)], 'storageUsedBytes');
    assert.equal(nextDay.latestPoint?.formattedValue, '+50.0 MB');
    assert.equal(deriveChartGeometry([point(end)], 'storageUsedBytes').plottedPoints.length, 0);
  });

  it('computes proportional timestamps, breaks segments across null/outage/NaN, and keeps pinned point', () => {
    const t0 = 1700000000000;
    const pts: HistoryPoint[] = [
      { at: t0, cpuPercent: 18.5, memoryPercent: 45, storagePercent: 61, maxTempCelsius: 40, networkBps: 102400, diskIoBps: 204800 },
      { at: t0 + 60_000, cpuPercent: 34.0, memoryPercent: 46, storagePercent: 61, maxTempCelsius: 41, maxFanRpm: 0, networkBps: 512000, diskIoBps: 409600 },
      { at: t0 + 120_000, cpuPercent: 22.1, memoryPercent: 45.8, storagePercent: 61.3, maxTempCelsius: null, maxFanRpm: null, networkBps: 256000, diskIoBps: 102400 },
      { at: t0 + 180_000, cpuPercent: 30, memoryPercent: 42, storagePercent: 50, maxTempCelsius: 44, maxFanRpm: 1770, networkBps: 1400, diskIoBps: 1300 },
      { at: t0 + 7_200_000, cpuPercent: 60, memoryPercent: 55, storagePercent: 51, maxTempCelsius: 52, networkBps: 5000, diskIoBps: 4000 },
    ];
    const g1 = deriveChartGeometry(pts.slice(0, 3), 'cpuPercent', 760, 240);
    assert.equal(g1.gridLines.length, 5);
    const g2 = deriveChartGeometry(pts.slice(0, 4), 'cpuPercent', 760, 240);
    assert.equal(reconcileSelectedPoint(g2.plottedPoints, pts[1].at, null)?.value, 34.0);
    assert.equal(findNearestPointByX(g2.plottedPoints, g2.plottedPoints[1].x + 2)?.at, pts[1].at);

    const tempGeom = deriveChartGeometry(pts, 'maxTempCelsius', 760, 240);
    assert.equal(tempGeom.plottedPoints.length, 4);
    assert.equal(tempGeom.segments.length, 3);
    assert.equal(tempGeom.plottedPoints[0].x, 56);
    assert.ok(tempGeom.plottedPoints[1].x < 70);
    assert.equal(tempGeom.plottedPoints[3].x, 740);
    assert.equal((tempGeom.linePath.match(/M /g) ?? []).length, 3);

    const fanGeom = deriveChartGeometry(pts, 'maxFanRpm');
    assert.deepEqual(fanGeom.segments.map(segment => segment.map(p => p.formattedValue)),
      [['0 RPM'], ['1770 RPM']]);
    assert.ok(fanGeom.gridLines.every(line => /^\d+ RPM$/.test(line.label)));
    assert.deepEqual(fanGeom.timeDomain, [t0, t0 + 7_200_000]);
    const firstReading = deriveChartGeometry(pts.slice(0, 2), 'maxFanRpm');
    assert.deepEqual(firstReading.timeDomain, [t0, pts[1].at]);
    assert.equal(firstReading.plottedPoints[0].x, firstReading.width - firstReading.padRight);
    const onlyReading = deriveChartGeometry([pts[1]], 'maxFanRpm');
    assert.deepEqual(onlyReading.timeDomain, [pts[1].at, pts[1].at]);

    const nonFinite = deriveChartGeometry(
      [
        { at: 1000, cpuPercent: 15 } as unknown as HistoryPoint,
        { at: 2000, cpuPercent: '' } as unknown as HistoryPoint,
        { at: 3000, cpuPercent: Number.POSITIVE_INFINITY } as unknown as HistoryPoint,
        { at: 4000, cpuPercent: Number.NaN } as unknown as HistoryPoint,
        { at: 5000, cpuPercent: 45 } as unknown as HistoryPoint,
      ],
      'cpuPercent', 600, 180, 180000,
    );
    assert.equal(nonFinite.plottedPoints.length, 2);
    assert.doesNotMatch(nonFinite.linePath, /NaN|Infinity/);

    // Inspection popover returns null when dismissed and clamps inside dynamic chart bounds
    assert.equal(reconcileActiveInspectionPoint(g2.plottedPoints, null, null), null);
    assert.equal(reconcileActiveInspectionPoint(g2.plottedPoints, pts[1].at, null)?.value, 34.0);
    assert.equal(reconcileActiveInspectionPoint(g2.plottedPoints, null, pts[2].at)?.value, 22.1);

    const ctmMapped = mapClientXToChartX(
      520,
      {
        getScreenCTM: () => ({
          inverse: () => ({ a: 1, e: -120 }),
        }),
      },
      null,
      760,
    );
    assert.equal(ctmMapped, 400);

    const rectMapped = mapClientXToChartX(310, null, { left: 100, width: 420 }, 840);
    assert.equal(rectMapped, 420);

    assert.deepEqual(
      computeChartPopoverLayout({ dotX: 20, dotY: 16, chartWidth: 600, chartHeight: 230 }),
      { leftPx: 6, topPx: 28, placement: 'below' },
    );
    assert.deepEqual(
      computeChartPopoverLayout({ dotX: 590, dotY: 150, chartWidth: 600, chartHeight: 230 }),
      { leftPx: 430, topPx: 74, placement: 'above' },
    );
  });

  it('scales chart gap threshold for 30-minute intervals while still breaking on outages and null readings', () => {
    const t0 = 1700000000000;
    const stepMs = 1_800_000; // 30 minutes
    const scaledMaxGapMs = Math.max(180_000, 1800 * 1000 * 2.5); // 4_500_000 ms (75 minutes)

    const continuous30m: HistoryPoint[] = Array.from({ length: 48 }, (_, idx) => ({
      at: t0 + idx * stepMs,
      cpuPercent: 20 + (idx % 10) * 3,
      memoryPercent: 50,
      storagePercent: 60,
      maxTempCelsius: 42,
      networkBps: 1024,
      diskIoBps: 2048,
    }));

    const geom30m = deriveChartGeometry(continuous30m, 'cpuPercent', 760, 230, scaledMaxGapMs);
    assert.equal(geom30m.plottedPoints.length, 48);
    assert.equal(geom30m.segments.length, 1);
    assert.equal(geom30m.segments[0].length, 48);
    assert.equal((geom30m.linePath.match(/M /g) ?? []).length, 1);
    assert.equal((geom30m.linePath.match(/L /g) ?? []).length, 47);

    // Outage exceeding scaledMaxGapMs (90 minutes > 75 minutes) and null reading both break segments
    const withOutageAndNull: HistoryPoint[] = [
      { at: t0, cpuPercent: 25, memoryPercent: 50, storagePercent: 60, maxTempCelsius: 42, networkBps: 1024, diskIoBps: 2048 },
      { at: t0 + stepMs, cpuPercent: 30, memoryPercent: 50, storagePercent: 60, maxTempCelsius: 42, networkBps: 1024, diskIoBps: 2048 },
      // 90-minute outage gap (> 75-minute threshold) isolates the next point before a null reading
      { at: t0 + stepMs + 5_400_000, cpuPercent: 45, memoryPercent: 50, storagePercent: 60, maxTempCelsius: 42, networkBps: 1024, diskIoBps: 2048 },
      // Null metric reading splits the following points into a third segment
      { at: t0 + stepMs * 2 + 5_400_000, cpuPercent: null, memoryPercent: 50, storagePercent: 60, maxTempCelsius: 42, networkBps: 1024, diskIoBps: 2048 },
      { at: t0 + stepMs * 3 + 5_400_000, cpuPercent: 35, memoryPercent: 50, storagePercent: 60, maxTempCelsius: 42, networkBps: 1024, diskIoBps: 2048 },
      { at: t0 + stepMs * 4 + 5_400_000, cpuPercent: 40, memoryPercent: 50, storagePercent: 60, maxTempCelsius: 42, networkBps: 1024, diskIoBps: 2048 },
    ];

    const outageGeom = deriveChartGeometry(withOutageAndNull, 'cpuPercent', 760, 230, scaledMaxGapMs);
    assert.equal(outageGeom.plottedPoints.length, 5);
    assert.deepEqual(outageGeom.segments.map((seg) => seg.length), [2, 1, 2]);
    assert.equal((outageGeom.linePath.match(/M /g) ?? []).length, 3);

    // InteractiveChart renders 30-minute samples as one continuous curve with 0 isolated dots
    const continuousHtml = renderToStaticMarkup(
      React.createElement(InteractiveChart, {
        points: continuous30m,
        activeMetric: 'cpuPercent',
        onMetricChange: () => {},
        intervalSec: 1800,
      }),
    );
    assert.equal((continuousHtml.match(/<circle[^>]*r="3"/g) ?? []).length, 0);

    // InteractiveChart preserves single-point dot rendering when an outage/null isolates one reading
    const outageHtml = renderToStaticMarkup(
      React.createElement(InteractiveChart, {
        points: withOutageAndNull,
        activeMetric: 'cpuPercent',
        onMetricChange: () => {},
        intervalSec: 1800,
      }),
    );
    assert.equal((outageHtml.match(/<circle[^>]*r="3"/g) ?? []).length, 1);

    // Invalid intervalSec values (0, negative, NaN, Infinity) fall back to 180_000 ms
    const fiveMinApart: HistoryPoint[] = [
      { at: t0, cpuPercent: 20, memoryPercent: 50, storagePercent: 60, maxTempCelsius: 42, networkBps: 1024, diskIoBps: 2048 },
      { at: t0 + 300_000, cpuPercent: 30, memoryPercent: 50, storagePercent: 60, maxTempCelsius: 42, networkBps: 1024, diskIoBps: 2048 },
    ];
    for (const invalidInterval of [0, -60, Number.NaN, Number.POSITIVE_INFINITY]) {
      const fallbackHtml = renderToStaticMarkup(
        React.createElement(InteractiveChart, {
          points: fiveMinApart,
          activeMetric: 'cpuPercent',
          onMetricChange: () => {},
          intervalSec: invalidInterval,
        }),
      );
      assert.equal(
        (fallbackHtml.match(/<circle[^>]*r="3"/g) ?? []).length,
        2,
        `Expected fallback maxGapMs (180s) to split 5-minute gap for intervalSec=${String(invalidInterval)}`,
      );
    }
  });
});

describe('DeviceManagerRuntimeController & SSR App Integration', () => {
  it('handles slow polls, hung GET timeout watchdog, and timer/listener cleanup on stop()', async () => {
    const intervals = new Map<number, { fn: () => void; ms: number }>();
    const timeouts = new Map<number, { fn: () => void; ms: number }>();
    const listeners = new Map<string, () => void>();
    let tid = 1;
    let attempt = 0;
    const aborted: boolean[] = [];
    const resolvers: Array<(p: LiveSnapshotPayload) => void> = [];
    const liveUpdates: LiveSnapshotPayload[] = [];
    const toasts: string[] = [];

    const ctrl = createDeviceManagerRuntimeController({
      basePath: '/plugin/10001/pluginhub/apps/devicemanager',
      sessionToken: 'sess-1',
      csrfToken: 'csrf-1',
      liveTimeoutMs: 5000,
      setIntervalImpl: (fn, ms) => { const id = tid++; intervals.set(id, { fn, ms }); return id; },
      clearIntervalImpl: (id) => { intervals.delete(id as number); },
      setTimeoutImpl: (fn, ms) => { const id = tid++; timeouts.set(id, { fn, ms }); return id; },
      clearTimeoutImpl: (id) => { timeouts.delete(id as number); },
      documentLike: {
        hidden: false,
        addEventListener: (t, fn) => listeners.set(t, fn),
        removeEventListener: (t) => listeners.delete(t),
      },
      fetchImpl: (async (url: string, init?: RequestInit) => {
        if (!url.endsWith('/api/live')) return fakeRes({ ok: true });
        attempt += 1;
        if (attempt === 1) {
          return fakeRes(await new Promise<LiveSnapshotPayload>((r) => resolvers.push(r)));
        }
        if (attempt === 2 || attempt === 4) {
          return new Promise<Response>(() => init?.signal?.addEventListener('abort', () => aborted.push(true)));
        }
        return fakeRes({ ok: true, updatedAt: '12:00:10' });
      }) as typeof fetch,
      onLiveUpdate: (u) => { const next = u(liveUpdates.at(-1) ?? null); if (next) liveUpdates.push(next); },
      onDetailsUpdate: () => {},
      onToast: (m) => toasts.push(m),
    });

    ctrl.start();
    const liveInt = [...intervals.values()].find((v) => v.ms === 2000)!;
    liveInt.fn();
    assert.equal(resolvers.length, 1); // backpressure skips duplicate overlapping poll
    resolvers[0]({ ok: true, updatedAt: '12:00:03' });
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(liveUpdates[0].updatedAt, '12:00:03');

    // Attempt #2 hangs -> 5000ms watchdog aborts & emits timeout toast -> attempt #3 succeeds -> attempt #4 aborted silently on stop()
    liveInt.fn();
    [...timeouts.values()].find((v) => v.ms === 5000)?.fn();
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(aborted.length, 1);
    assert.match(toasts[0], /超时/);
    assert.equal(ctrl.getState().seqTracker.live.inFlightSeq, null);

    liveInt.fn();
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(liveUpdates.at(-1)?.updatedAt, '12:00:10');

    liveInt.fn();
    const tBeforeStop = toasts.length;
    ctrl.stop();
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(aborted.length, 2);
    assert.equal(toasts.length, tBeforeStop);
    assert.equal(intervals.size, 0);
    assert.equal(listeners.size, 0);
    assert.equal(timeouts.size, 0);
  });

  it('prevents stale GET overwrite and reconciles timed-out POST into unconfirmed banner', async () => {
    const stateBox: { live: LiveSnapshotPayload | null } = {
      live: { ok: true, ups: { available: true, state: 'ADAPTER', health: 'HEALTH', policyEnabled: false, shutdownAfterSec: 300 } },
    };
    const timeouts = new Map<number, { fn: () => void; ms: number }>();
    let nextId = 1;
    let postCount = 0;
    let postAborted = false;
    const liveQueue: Array<{ resolve: (p: LiveSnapshotPayload) => void; reject: (e: Error) => void; sig?: AbortSignal }> = [];
    const syncStates: string[] = [];

    const ctrl = createDeviceManagerRuntimeController({
      basePath: '/plugin/10001/devicemanager',
      sessionToken: 's-4',
      csrfToken: 'c-4',
      clientId: 'client-r4',
      liveTimeoutMs: 5000,
      policyTimeoutMs: 4000,
      setIntervalImpl: () => 1,
      clearIntervalImpl: () => {},
      setTimeoutImpl: (fn, ms) => { const id = nextId++; timeouts.set(id, { fn, ms }); return id; },
      clearTimeoutImpl: (id) => { timeouts.delete(id as number); },
      fetchImpl: (async (url: string, init?: RequestInit) => {
        if (url.endsWith('/api/ups/policy') && init?.method === 'POST') {
          postCount += 1;
          if (postCount === 1) {
            return fakeRes({
              ok: true,
              ups: { available: true, state: 'UPS', health: 'HEALTH', policyEnabled: true, shutdownAfterSec: 300, timer: { active: false, elapsedSec: 0, remainingSec: null, startedAt: null } },
            });
          }
          return new Promise<Response>(() => init?.signal?.addEventListener('abort', () => { postAborted = true; }));
        }
        if (url.endsWith('/api/live')) {
          return new Promise<Response>((res, rej) => liveQueue.push({
            resolve: (p) => res(fakeRes(p)),
            reject: rej,
            sig: init?.signal ?? undefined,
          }));
        }
        return fakeRes({ ok: true });
      }) as typeof fetch,
      onLiveUpdate: (u) => { stateBox.live = u(stateBox.live); },
      onDetailsUpdate: () => {},
      onToast: () => {},
      onPolicySyncStateChange: (s) => syncStates.push(s),
    });

    // 1. Stale GET #1 finishing after POST #1 must not overwrite policyEnabled=true
    const g1 = ctrl.fetchLive();
    const p1 = ctrl.toggleUpsPolicy(true);
    await p1;
    assert.equal(stateBox.live?.ups?.policyEnabled, true);
    liveQueue[0].resolve({ ok: true, ups: { available: true, state: 'UPS', health: 'HEALTH', policyEnabled: false, shutdownAfterSec: 300 } });
    await g1;
    assert.equal(stateBox.live?.ups?.policyEnabled, true);
    liveQueue[1].resolve({ ok: true, ups: { available: true, state: 'UPS', health: 'HEALTH', policyEnabled: true, shutdownAfterSec: 300, timer: { active: true, elapsedSec: 15, remainingSec: 285, startedAt: 1700000000 } } });
    await new Promise((r) => setTimeout(r, 0));

    // 2. Hung POST #2 times out -> forced GET keeps mutating=true/'reconciling', resolves -> idle
    const p2 = ctrl.toggleUpsPolicy(false);
    await ctrl.toggleUpsPolicy(true); // ignored while in flight
    assert.equal(postCount, 2);
    [...timeouts.entries()].find(([, v]) => v.ms === 4000)?.[1].fn();
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(postAborted, true);
    assert.equal(ctrl.getState().mutating, true);
    assert.equal(ctrl.getState().policySyncState, 'reconciling');
    liveQueue[2].resolve({ ok: true, ups: { available: true, state: 'ADAPTER', health: 'HEALTH', policyEnabled: false, shutdownAfterSec: 300 } });
    await p2;
    assert.equal(ctrl.getState().mutating, false);
    assert.equal(ctrl.getState().policySyncState, 'idle');

    // 3. Hung POST #3 + failed reconcile GET -> 'unconfirmed' banner, cleared by newer live GET even if older reconcile rejects
    const p3 = ctrl.toggleUpsPolicy(true);
    [...timeouts.entries()].find(([, v]) => v.ms === 4000)?.[1].fn();
    await new Promise((r) => setTimeout(r, 0));
    liveQueue[3].reject(new Error('down'));
    await p3;
    assert.equal(ctrl.getState().policySyncState, 'unconfirmed');
    const htmlUnc = renderToStaticMarkup(React.createElement(DeviceManagerApp, { context: { initialLive: stateBox.live, initialPolicySyncState: 'unconfirmed' } }));
    assert.match(htmlUnc, /id="upsSyncUnconfirmedBanner"/);
    assert.match(htmlUnc, /id="upsResyncBtn"/);

    void ctrl.fetchLive({ force: true });
    void ctrl.fetchLive({ force: true });
    const lLen = liveQueue.length;
    ctrl.stop();
    assert.equal(liveQueue[lLen - 2].sig?.aborted, true);
    assert.equal(liveQueue[lLen - 1].sig?.aborted, true);
  });

  it('rotates per-mount clientId across reused sessions and suppresses false success toast on 409', async () => {
    const stateBox: { live: LiveSnapshotPayload | null } = {
      live: { ok: true, ups: { available: true, state: 'ADAPTER', health: 'HEALTH', policyEnabled: false, shutdownAfterSec: 300 } },
    };
    const seqs = new Map<string, number>();
    let srvPolicy = false;
    const toasts: string[] = [];
    const sharedFetch = (async (url: string, init?: RequestInit) => {
      if (url.endsWith('/api/ups/policy') && init?.method === 'POST') {
        const b = JSON.parse(String(init.body)) as { enabled: boolean; clientId: string; clientSeq: number };
        if (b.clientSeq <= (seqs.get(b.clientId) ?? 0)) {
          return fakeRes({ ok: false, applied: false, error: '忽略过期的乱序 UPS 策略请求', ups: { available: true, state: 'ADAPTER', health: 'HEALTH', policyEnabled: srvPolicy, shutdownAfterSec: 300 } }, false, 409);
        }
        seqs.set(b.clientId, b.clientSeq);
        srvPolicy = Boolean(b.enabled);
        return fakeRes({ ok: true, applied: true, ups: { available: true, state: 'ADAPTER', health: 'HEALTH', policyEnabled: srvPolicy, shutdownAfterSec: 300 } });
      }
      return fakeRes({ ok: true, ups: { available: true, state: 'ADAPTER', health: 'HEALTH', policyEnabled: srvPolicy, shutdownAfterSec: 300 } });
    }) as typeof fetch;

    for (const en of [true, false]) {
      const c = createDeviceManagerRuntimeController({
        basePath: '/plugin/10001/devicemanager', sessionToken: 'reused', csrfToken: 'c', fetchImpl: sharedFetch,
        setIntervalImpl: () => 1, clearIntervalImpl: () => {}, onLiveUpdate: () => {}, onDetailsUpdate: () => {}, onToast: (m) => toasts.push(m),
      });
      await c.toggleUpsPolicy(en);
      c.stop();
    }
    assert.equal(seqs.size, 2);

    seqs.set('stale-cid', 5);
    const t0 = toasts.length;
    const c409 = createDeviceManagerRuntimeController({
      basePath: '/plugin/10001/devicemanager', sessionToken: 'reused', csrfToken: 'c', clientId: 'stale-cid', fetchImpl: sharedFetch,
      setIntervalImpl: () => 1, clearIntervalImpl: () => {}, onLiveUpdate: (u) => { stateBox.live = u(stateBox.live); }, onDetailsUpdate: () => {},
      onToast: (m) => toasts.push(m), onChannelError: () => {},
    });
    await c409.toggleUpsPolicy(true);
    const recent = toasts.slice(t0);
    assert.equal(recent.some((m) => m.includes('已开启')), false);
    assert.equal(recent.some((m) => m.includes('忽略过期的乱序 UPS 策略请求')), true);
    c409.stop();
  });

  it('keeps cached samples across 503 and invalid HTTP 200 responses until polling recovers', async () => {
    const errors = { live: null, details: null } as Record<'live' | 'details', string | null>;
    const sample = { available: true, state: 'ADAPTER', health: 'HEALTH', policyEnabled: true, shutdownAfterSec: 300 };
    let live: LiveSnapshotPayload | null = { ok: true, ups: sample };
    let detailsUpdates = 0;
    let mode: 'unavailable' | 'gateway' | 'healthy' = 'unavailable';
    const ec = createDeviceManagerRuntimeController({
      basePath: '/plugin/10001/devicemanager', sessionToken: 's', csrfToken: 'c', setIntervalImpl: () => 1, clearIntervalImpl: () => {},
      fetchImpl: (async (url: string) => {
        if (mode === 'gateway') return fakeRes({ code: 1, message: 'unavailable' });
        if (mode === 'unavailable' && url.endsWith('/api/live')) return fakeRes({ ok: false, error: '后端采样暂不可用' }, false, 503);
        return fakeRes({ ok: true, ups: sample });
      }) as typeof fetch,
      onLiveUpdate: (updater) => { live = updater(live); }, onDetailsUpdate: () => { detailsUpdates++; },
      onToast: () => {}, onChannelError: (m, channel) => { errors[channel] = m; },
    });
    assert.equal(await ec.fetchLive({ force: true }), false);
    await ec.fetchDetails();
    assert.equal(errors.live, '后端采样暂不可用');
    const disconnected = deriveUpsPanelModel(sample, Boolean(errors.live), '18:14:59');
    assert.equal(disconnected.supplyText, '市电适配器供电');
    assert.equal(disconnected.connectionText, '已连接');
    assert.equal(disconnected.healthText, '正常');
    assert.equal(disconnected.policyText, '上次已开启');
    assert.equal(disconnected.toggleDisabled, true);
    assert.match(disconnected.headline, /最后一次采样.*18:14:59/);
    assert.equal(disconnected.badgeLabel, '数据非实时');
    const lastBattery = deriveUpsPanelModel({
      ...sample, state: 'UPS', devicePower: 'sleep',
      timer: { active: true, elapsedSec: 79, remainingSec: 221, startedAt: 1000 },
    }, true);
    assert.equal(lastBattery.supplyText, 'UPS 电池供电');
    assert.equal(lastBattery.devicePowerText, '存储休眠保护模式');
    assert.match(lastBattery.description, /上次采样.*剩余 221 秒/);
    assert.equal(lastBattery.countdownBar, null);
    const noSample = deriveUpsPanelModel(null, true);
    assert.equal(noSample.supplyText, '未知');
    assert.equal(noSample.policyText, '未知');
    assert.equal(noSample.toggleChecked, null);
    mode = 'gateway';
    assert.equal(await ec.fetchLive(), false);
    assert.equal(await ec.fetchDetails(), false);
    assert.match(errors.live ?? '', /HTTP 200，未收到有效的设备管家采样/);
    assert.match(errors.details ?? '', /HTTP 200，未收到有效的设备管家采样/);
    assert.equal(live?.ups, sample);
    assert.equal(detailsUpdates, 1);
    mode = 'healthy';
    assert.equal(await ec.fetchLive({ force: true }), true);
    assert.equal(await ec.fetchDetails(), true);
    assert.equal(errors.details, null);
    assert.equal(detailsUpdates, 2);
    assert.equal(errors.live, null);
    assert.equal(deriveUpsPanelModel(sample, Boolean(errors.live)).policyText, '已开启');
    ec.stop();
  });

  it('uses each UPS sample deadline, without reviving one on another boot or channel', () => {
    const sample = (bootId: string, tick: number, requestRevision = 0, sampleAgeMs = 0) => ({
      available: true, state: 'UPS', health: 'HEALTH', policyEnabled: true, shutdownAfterSec: 300,
      sampleAgeMs, sampleBootMs: tick, requestRevision,
      timer: { bootId, active: true, elapsedSec: 30, remainingSec: 270, startedAt: 100 },
    });
    const old = sample('old', 10000), ac = { ...sample('new', 5), state: 'ADAPTER' };
    let readings = receiveUps({}, 'watch', old, 5000, 0);
    readings = receiveUps(readings, 'live', ac, 100, 400);
    assert.equal(selectUpsReading(readings, false, 1000).ups, ac, 'fresh live from another boot wins');
    assert.equal(selectUpsReading(readings, false, 3899).stale, false);
    for (const now of [3900, 7400, 10900]) {
      assert.equal(selectUpsReading(readings, false, now).stale, true);
      assert.equal(selectUpsReading(readings, false, now).ups, ac, 'do not resurrect the earlier countdown');
    }
    const revised = sample('new', 5, 1);
    readings = receiveUps(readings, 'monitor', revised, 12000, 11000);
    assert.equal(selectUpsReading(readings, true, 11000).stale, true, 'a duplicate via monitor does not renew TTL');
    const fresh = sample('new', 6, 0, 1000);
    readings = receiveUps(readings, 'monitor', fresh, 50, 12000);
    assert.equal(selectUpsReading(readings, true, 12001).ups, fresh, 'boot time survives wall clock rollback');
    assert.equal(selectUpsReading(readings, true, 14499).stale, false);
    assert.equal(selectUpsReading(readings, true, 14500).stale, true);
  });

  it('keeps either established observer boot over a delayed reply while the live poll is down', () => {
    const a = { available: true, state: 'ADAPTER', health: 'HEALTH', policyEnabled: true, shutdownAfterSec: 300,
      sampleBootMs: 5, timer: { bootId:'A', active:false, elapsedSec:0, remainingSec:null, startedAt:null } };
    const b = { ...a, state:'UPS', sampleBootMs: 200000, timer:{ ...a.timer, bootId:'B' } };
    for (const [first, second] of [['watch', 'monitor'], ['monitor', 'watch']] as const) {
      let r = receiveUps({}, first, a, 100, 0);
      assert.equal(selectUpsReading(receiveUps(r, second, b, 12000, 0), true, 1).ups, a, 'same clock tick');
      r = receiveUps(r, second, b, 12000, 1000);
      assert.equal(selectUpsReading(r, true, 1001).ups, a);
      assert.equal(selectUpsReading(r, true, 3500).ups, b, 'other observer can take over only when current expires');
      assert.equal(selectUpsReading(r, true, 4500).stale, true);
    }
    let r = receiveUps({}, 'live', a, 123, 0);
    const updated = { ...a, requestRevision:1 };
    r = receiveUps(r, 'watch', updated, 124, 200);
    assert.equal(selectUpsReading(r, false, 200).ups, updated);
    r = receiveUps(r, 'watch', a, 125, 300);
    assert.equal(selectUpsReading(r, false, 300).ups, updated);
    assert.equal(selectUpsReading(r, false, 3500).stale, true);
  });

  it('observes UPS changes on the authenticated page while the regular live request fails', async () => {
    assert.equal(monitorSampleUrl('https://nas.example:18443'), 'https://nas.example:18443/api/ups-monitor/sample');
    for (const origin of ['http://nas.example', 'https://owner:pw@nas.example', 'https://nas.example/login?x=1']) {
      assert.throws(() => monitorSampleUrl(origin));
    }
    const polls: Array<{ url: string; finish: (r: Response) => void; signal: AbortSignal }> = [];
    const readings: Array<[string | null, number | null | undefined]> = [];
    const listeners = new Map<string, () => void>();
    const page = {
      hidden: false,
      addEventListener: (type: string, fn: () => void) => listeners.set(type, fn),
      removeEventListener: (type: string) => listeners.delete(type),
    };
    const ctrl = createDeviceManagerRuntimeController({
      basePath: '/plugin/10001/devicemanager', sessionToken: 'test-session', csrfToken: '',
      documentLike: page,
      fetchImpl: (async (url: string, init: RequestInit) => {
        if (!url.includes('/api/ups/watch')) return fakeRes({ code: 1011 });
        assert.equal(new Headers(init.headers).get('X-DeviceManager-Session'), 'test-session');
        assert.equal(init.credentials, 'same-origin');
        return new Promise<Response>((finish) => polls.push({ url, finish, signal: init.signal! }));
      }) as typeof fetch,
      onLiveUpdate: () => assert.fail('The vendor reply is not a device snapshot'),
      onDetailsUpdate: () => {}, onToast: () => {},
      onUpsObservation: (s) => { if (s) readings.push([s.ups.state, s.ups.timer?.remainingSec]); },
    });
    try {
      ctrl.start();
      const samples = [
        { mode: '', state: 'ADAPTER', remaining: null },
        { mode: '?mode=ADAPTER', state: 'UPS', remaining: 300 },
        { mode: '?mode=UPS', state: 'UPS', remaining: 299 },
        { mode: '?mode=UPS', state: 'ADAPTER', remaining: null },
      ];
      for (const [index, sample] of samples.entries()) {
        assert.equal(polls[index].url, `/plugin/10001/devicemanager/api/ups/watch${sample.mode}`);
        polls[index].finish(fakeRes({
          ok: true, sampledAtMs: 1000 * (index + 1),
          ups: { state: sample.state, policyEnabled: true, timer: { active: sample.remaining !== null, remainingSec: sample.remaining } },
        }));
        await new Promise<void>((done) => setImmediate(() => setTimeout(done, 0)));
      }
      assert.deepEqual(readings, [['ADAPTER', null], ['UPS', 300], ['UPS', 299], ['ADAPTER', null]]);
      page.hidden = true;
      listeners.get('visibilitychange')!();
      assert.equal(polls.at(-1)!.signal.aborted, true);
    } finally {
      ctrl.stop();
    }
  });

  it('isolates ShadowRoot metas and renders loading/empty/partial-UCI/sensor-fallback markup safely', () => {
    const prevDoc = (globalThis as { document?: unknown }).document;
    const prevWin = (globalThis as { window?: unknown }).window;
    const hostMetas: Record<string, string> = { 'plugin-base-path': '/plugin/10001/pluginhub', 'session-token': 'hub-s', 'csrf-token': 'hub-c' };
    const shadowMetas: Record<string, string> = { 'plugin-base-path': '/plugin/10001/pluginhub/apps/devicemanager', 'session-token': 'dm-s', 'csrf-token': 'dm-c' };
    (globalThis as { document?: unknown }).document = {
      querySelector(sel: string) { const m = sel.match(/meta\[name="([^"]+)"\]/); return m && m[1] in hostMetas ? { content: hostMetas[m[1]] } : null; },
    };
    (globalThis as { window?: unknown }).window = { location: { pathname: '/plugin/10001/pluginhub/index.html' } };
    try {
      const emptyShadow = { querySelector: () => null } as unknown as ShadowRoot;
      assert.equal(resolveDeviceManagerBasePath('', emptyShadow), '');
      assert.equal(resolveMetaToken('session-token', '', emptyShadow), '');
      const popShadow = { querySelector: (s: string) => { const m = s.match(/meta\[name="([^"]+)"\]/); return m && m[1] in shadowMetas ? { content: shadowMetas[m[1]] } : null; } } as unknown as ShadowRoot;
      assert.equal(resolveDeviceManagerBasePath('', popShadow), '/plugin/10001/pluginhub/apps/devicemanager');
      assert.equal(resolveMetaToken('csrf-token', '', popShadow), 'dm-c');
      assert.equal(resolveDeviceManagerBasePath(''), '/plugin/10001/pluginhub');
    } finally {
      (globalThis as { document?: unknown }).document = prevDoc;
      (globalThis as { window?: unknown }).window = prevWin;
    }

    const htmlLoading = renderToStaticMarkup(React.createElement(DeviceManagerApp, {
      context: {
        initialLive: {
          ok: true,
          cpu: { percent: Number.NaN, cores: 4 },
          memory: { available: true, percent: Number.POSITIVE_INFINITY, usedBytes: 1024, totalBytes: 2048 },
          storage: { percent: Number.NaN, usedBytes: 1024, freeBytes: 3072, totalBytes: 4096 },
          ups: { available: true, state: null, health: 'HEALTH', connected: null, devicePower: 'wake', policyEnabled: false, shutdownAfterSec: 300 },
          sensors: { temperatures: [{ id: 't0', label: 'Core 0', celsius: 42 }, { id: 't1', label: 'acpi', celsius: 52 }], fans: [{ id: 'f1', label: 'Fan', rpm: 1200 }], summary: { maxCelsius: null, avgCelsius: null } },
        },
        initialDetails: null,
      },
    }));
    assert.match(htmlLoading, /正在读取物理磁盘 SMART 状态…/);
    assert.match(htmlLoading, /UPS 状态未完整确认/);
    assert.match(htmlLoading, /NAS 供电来源<\/span><strong[^>]*>未知/);
    assert.match(htmlLoading, /外接 UPS 连接<\/span><strong[^>]*>未知/);
    assert.match(htmlLoading, /外接 UPS 健康<\/span><strong[^>]*>未知/);
    assert.match(htmlLoading, /NAS 工作模式 · 唤醒模式/);
    const noLive = renderToStaticMarkup(React.createElement(DeviceManagerApp, { context: {} }));
    assert.match(noLive, /设备管家关机策略 · 未知/);
    assert.doesNotMatch(noLive, /id="upsPolicyToggle"|市电适配器供电/);
    assert.match(htmlLoading, /52\.0°C/);
    assert.match(htmlLoading, /47\.0°C/);
    assert.doesNotMatch(htmlLoading, /NaN|Infinity/);

    const htmlEmpty = renderToStaticMarkup(React.createElement(DeviceManagerApp, {
      context: {
        initialLive: { ok: true },
        initialDetails: {
          ok: true,
          drives: { available: true, cachedAtMs: 1000, ttlSec: 60, items: [] },
          docker: { available: true, cachedAtMs: 1000, statsTtlSec: 10, serviceActive: true, version: '27.0.0', error: null, containers: [] },
        },
      },
    }));
    assert.match(htmlEmpty, /暂无匹配的物理磁盘/);
    assert.match(htmlEmpty, /当前没有创建的 Docker 容器/);
  });

  it('merges incremental history points, trims to maxPoints, and preserves array references when unchanged', () => {
    const mkPoint = (at: number, cpu: number): HistoryPoint => ({
      at,
      cpuPercent: cpu,
      memoryPercent: 40,
      storagePercent: 50,
      storageUsedBytes: 1024 * 1024 * 1024,
      maxTempCelsius: 45,
      maxFanRpm: 1200,
      networkBps: 1000,
      diskIoBps: 2000,
    });

    const p1 = mkPoint(60_000, 10);
    const p2 = mkPoint(120_000, 20);
    const p3 = mkPoint(180_000, 30);
    const p4 = mkPoint(240_000, 40);

    // Initial full snapshot
    const initial = mergeHistoryPoints([], [p1, p2], { incremental: false, maxPoints: 3 });
    assert.deepEqual(initial, [p1, p2]);

    // Zero-delta incremental poll preserves exact array reference
    const sameRefEmpty = mergeHistoryPoints(initial, [], { incremental: true, maxPoints: 3 });
    assert.strictEqual(sameRefEmpty, initial);

    // Full-snapshot fallback with identical points (e.g. demo mock) preserves exact array reference
    const sameRefFull = mergeHistoryPoints(
      initial,
      [mkPoint(60_000, 10), mkPoint(120_000, 20)],
      { maxPoints: 3 },
    );
    assert.strictEqual(sameRefFull, initial);

    // Same-millisecond metric overwrite on full fallback replaces buffer with updated metric
    const p2Updated = mkPoint(120_000, 99);
    const sameMsOverwrite = mergeHistoryPoints(initial, [p1, p2Updated], {
      incremental: false,
      maxPoints: 3,
    });
    assert.notStrictEqual(sameMsOverwrite, initial);
    assert.deepEqual(sameMsOverwrite, [p1, p2Updated]);

    // Incremental append + maxPoints trimming
    const afterP3 = mergeHistoryPoints(initial, [p3], { incremental: true, maxPoints: 3 });
    assert.notStrictEqual(afterP3, initial);
    assert.deepEqual(afterP3, [p1, p2, p3]);

    const afterP4 = mergeHistoryPoints(afterP3, [p4], { incremental: true, maxPoints: 3 });
    assert.deepEqual(afterP4, [p2, p3, p4]);

    // Clock rollback: full fallback followed by incremental append preserves exact server order
    const pBack = mkPoint(50_000, 15);
    const pAfterBack = mkPoint(110_000, 25);
    const rolledBack = mergeHistoryPoints(afterP4, [p2, p3, pBack], {
      incremental: false,
      maxPoints: 3,
    });
    assert.deepEqual(rolledBack, [p2, p3, pBack]);
    const appendedAfterRollback = mergeHistoryPoints(rolledBack, [pAfterBack], {
      incremental: true,
      maxPoints: 3,
    });
    assert.deepEqual(appendedAfterRollback, [p3, pBack, pAfterBack]);
  });

  it('tracks server historyCursor across periodic polls, clock rollback, and refreshAll', async () => {
    const mkPoint = (at: number, cpu: number): HistoryPoint => ({
      at,
      cpuPercent: cpu,
      memoryPercent: 40,
      storagePercent: 50,
      storageUsedBytes: 1024,
      maxTempCelsius: 42,
      maxFanRpm: 1100,
      networkBps: 500,
      diskIoBps: 600,
    });
    const p1 = mkPoint(1_700_000_060_000, 11);
    const p2 = mkPoint(1_700_000_120_000, 22);
    const p3 = mkPoint(1_700_000_180_000, 33);
    const pRollback = mkPoint(1_700_000_010_000, 44);
    const pPostRollback = mkPoint(1_700_000_070_000, 55);

    const detailsUrls: string[] = [];
    const responses: Array<DetailsSnapshotPayload> = [
      { ok: true, sampledAtMs: p1.at, history: { intervalSec: 60, maxPoints: 2, cursor: 'a1b2c3d4e5f6:1', points: [p1] } },
      { ok: true, sampledAtMs: p1.at + 15_000, history: { intervalSec: 60, maxPoints: 2, cursor: 'a1b2c3d4e5f6:1', incremental: true, points: [] } },
      { ok: true, sampledAtMs: p2.at, history: { intervalSec: 60, maxPoints: 2, cursor: 'a1b2c3d4e5f6:2', incremental: true, points: [p2] } },
      { ok: true, sampledAtMs: p3.at, history: { intervalSec: 60, maxPoints: 2, cursor: 'a1b2c3d4e5f6:3', incremental: true, points: [p3] } },
      // Clock rollback replaces tail -> server falls back once with updated cursor
      { ok: true, sampledAtMs: pRollback.at, history: { intervalSec: 60, maxPoints: 2, cursor: 'a1b2c3d4e5f6:4', incremental: false, points: [p2, pRollback] } },
      // Next poll uses updated server cursor (not max timestamp) -> incremental empty + incremental append
      { ok: true, sampledAtMs: pRollback.at + 15_000, history: { intervalSec: 60, maxPoints: 2, cursor: 'a1b2c3d4e5f6:4', incremental: true, points: [] } },
      { ok: true, sampledAtMs: pPostRollback.at, history: { intervalSec: 60, maxPoints: 2, cursor: 'a1b2c3d4e5f6:5', incremental: true, points: [pPostRollback] } },
      // Manual refreshAll() omits historyCursor and preserves array reference when full payload matches
      { ok: true, sampledAtMs: pPostRollback.at + 5_000, history: { intervalSec: 60, maxPoints: 2, cursor: 'a1b2c3d4e5f6:5', points: [pRollback, pPostRollback] } },
    ];
    let respIdx = 0;
    const emitted: DetailsSnapshotPayload[] = [];

    const ctrl = createDeviceManagerRuntimeController({
      basePath: '/apps/devicemanager',
      sessionToken: 'sess',
      csrfToken: 'csrf',
      setIntervalImpl: () => 1,
      clearIntervalImpl: () => {},
      fetchImpl: (async (url: string) => {
        if (url.includes('api/details')) {
          detailsUrls.push(url);
          return fakeRes(responses[respIdx++]);
        }
        return fakeRes({ ok: true, sampledAtMs: p1.at });
      }) as typeof fetch,
      onLiveUpdate: () => {},
      onDetailsUpdate: (d) => emitted.push(d),
      onToast: () => {},
    });

    try {
      // 1. Initial load omits historyCursor
      assert.equal(await ctrl.fetchDetails(), true);
      assert.equal(detailsUrls[0], '/apps/devicemanager/api/details');
      assert.deepEqual(emitted[0].history?.points, [p1]);

      // 2. Periodic poll passes historyCursor; 0-point delta keeps exact array reference
      assert.equal(await ctrl.fetchDetails(), true);
      assert.equal(detailsUrls[1], '/apps/devicemanager/api/details?historyCursor=a1b2c3d4e5f6%3A1');
      assert.strictEqual(emitted[1].history?.points, emitted[0].history?.points);

      // 3. Periodic poll receives p2; merges into [p1, p2]
      assert.equal(await ctrl.fetchDetails(), true);
      assert.equal(detailsUrls[2], '/apps/devicemanager/api/details?historyCursor=a1b2c3d4e5f6%3A1');
      assert.deepEqual(emitted[2].history?.points, [p1, p2]);

      // 4. Next poll advances cursor to :2, merges p3 and trims to maxPoints=2 -> [p2, p3]
      assert.equal(await ctrl.fetchDetails(), true);
      assert.equal(detailsUrls[3], '/apps/devicemanager/api/details?historyCursor=a1b2c3d4e5f6%3A2');
      assert.deepEqual(emitted[3].history?.points, [p2, p3]);

      // 5. Clock rollback fallback replaces buffer with [p2, pRollback] and advances cursor to :4
      assert.equal(await ctrl.fetchDetails(), true);
      assert.equal(detailsUrls[4], '/apps/devicemanager/api/details?historyCursor=a1b2c3d4e5f6%3A3');
      assert.deepEqual(emitted[4].history?.points, [p2, pRollback]);

      // 6. Idle poll after clock rollback sends cursor :4 and preserves exact array reference
      assert.equal(await ctrl.fetchDetails(), true);
      assert.equal(detailsUrls[5], '/apps/devicemanager/api/details?historyCursor=a1b2c3d4e5f6%3A4');
      assert.strictEqual(emitted[5].history?.points, emitted[4].history?.points);

      // 7. Incremental append after clock rollback preserves server order [pRollback, pPostRollback]
      assert.equal(await ctrl.fetchDetails(), true);
      assert.equal(detailsUrls[6], '/apps/devicemanager/api/details?historyCursor=a1b2c3d4e5f6%3A4');
      assert.deepEqual(emitted[6].history?.points, [pRollback, pPostRollback]);

      // 8. Manual refreshAll() omits historyCursor and preserves array reference when full payload matches
      await ctrl.refreshAll();
      assert.equal(detailsUrls[7], '/apps/devicemanager/api/details');
      assert.strictEqual(emitted[7].history?.points, emitted[6].history?.points);
    } finally {
      ctrl.stop();
    }

    // InteractiveChart must be memoized with React.memo
    assert.equal(
      (InteractiveChart as unknown as { $$typeof?: symbol }).$$typeof,
      Symbol.for('react.memo'),
    );
  });

  it('merges concurrent incremental responses sharing an old cursor against request-time snapshot without duplicating points', async () => {
    const mkPoint = (at: number, cpu: number): HistoryPoint => ({
      at,
      cpuPercent: cpu,
      memoryPercent: 40,
      storagePercent: 50,
      storageUsedBytes: 1024,
      maxTempCelsius: 42,
      maxFanRpm: 1100,
      networkBps: 500,
      diskIoBps: 600,
    });
    const p60 = mkPoint(60_000, 10);
    const p120 = mkPoint(120_000, 20);
    const p180 = mkPoint(180_000, 30);

    type DeferredResponse = {
      resolve: (value: Response) => void;
      reject: (reason?: unknown) => void;
    };
    const pendingDetails: Array<{ url: string; deferred: DeferredResponse }> = [];
    const emitted: DetailsSnapshotPayload[] = [];
    let detailsCall = 0;

    const ctrl = createDeviceManagerRuntimeController({
      basePath: '/apps/devicemanager',
      sessionToken: 'sess',
      csrfToken: 'csrf',
      setIntervalImpl: () => 1,
      clearIntervalImpl: () => {},
      fetchImpl: ((url: string) => {
        if (!url.includes('api/details')) {
          return Promise.resolve(fakeRes({ ok: true, sampledAtMs: p60.at }));
        }
        detailsCall += 1;
        if (detailsCall === 1) {
          // Initial full snapshot: [60000]
          return Promise.resolve(
            fakeRes({
              ok: true,
              sampledAtMs: p60.at,
              history: { intervalSec: 60, maxPoints: 10, cursor: 'a1b2c3d4e5f6:1', points: [p60] },
            }),
          );
        }
        if (detailsCall === 3) {
          // Manual refreshAll() (B) fails quickly
          return Promise.resolve(
            fakeRes({ ok: false, error: 'temporary full refresh error' }, false, 503),
          );
        }
        return new Promise<Response>((resolve, reject) => {
          pendingDetails.push({ url, deferred: { resolve, reject } });
        });
      }) as typeof fetch,
      onLiveUpdate: () => {},
      onDetailsUpdate: (d) => emitted.push(d),
      onToast: () => {},
    });

    try {
      // Initial load: [60000], cursor = :1
      assert.equal(await ctrl.fetchDetails(), true);
      assert.deepEqual(emitted[0].history?.points, [p60]);

      // A starts with cursor :1 and stays in-flight
      const reqA = ctrl.fetchDetails();
      assert.equal(pendingDetails.length, 1);
      assert.equal(pendingDetails[0].url, '/apps/devicemanager/api/details?historyCursor=a1b2c3d4e5f6%3A1');

      // B (manual refreshAll) fires without cursor and fails quickly, freeing inFlightSeq
      await ctrl.refreshAll();

      // C starts while A is still in-flight, using the same stale cursor :1
      const reqC = ctrl.fetchDetails();
      assert.equal(pendingDetails.length, 2);
      assert.equal(pendingDetails[1].url, '/apps/devicemanager/api/details?historyCursor=a1b2c3d4e5f6%3A1');

      // A resolves first with incremental [120000] (cursor :2)
      pendingDetails[0].deferred.resolve(
        fakeRes({
          ok: true,
          sampledAtMs: p120.at,
          history: {
            intervalSec: 60,
            maxPoints: 10,
            cursor: 'a1b2c3d4e5f6:2',
            incremental: true,
            points: [p120],
          },
        }),
      );
      assert.equal(await reqA, true);
      assert.deepEqual(emitted[1].history?.points, [p60, p120]);

      // C resolves second with incremental [120000] relative to stale cursor :1 (cursor :2)
      pendingDetails[1].deferred.resolve(
        fakeRes({
          ok: true,
          sampledAtMs: p120.at + 1_000,
          history: {
            intervalSec: 60,
            maxPoints: 10,
            cursor: 'a1b2c3d4e5f6:2',
            incremental: true,
            points: [p120],
          },
        }),
      );
      assert.equal(await reqC, true);
      // Must remain [60000, 120000] — exact point-by-point parity with full snapshot, no duplicate 120000
      assert.deepEqual(emitted[2].history?.points, [p60, p120]);

      // Next poll D uses cursor :2 and receives [180000] (cursor :3)
      const reqD = ctrl.fetchDetails();
      assert.equal(pendingDetails.length, 3);
      assert.equal(pendingDetails[2].url, '/apps/devicemanager/api/details?historyCursor=a1b2c3d4e5f6%3A2');
      pendingDetails[2].deferred.resolve(
        fakeRes({
          ok: true,
          sampledAtMs: p180.at,
          history: {
            intervalSec: 60,
            maxPoints: 10,
            cursor: 'a1b2c3d4e5f6:3',
            incremental: true,
            points: [p180],
          },
        }),
      );
      assert.equal(await reqD, true);
      // Must match the 3-point full snapshot [60000, 120000, 180000]
      assert.deepEqual(emitted[3].history?.points, [p60, p120, p180]);
    } finally {
      ctrl.stop();
    }
  });
});
