import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { deriveProgressBarModel } from '../../../frontend/src/lib/progressBarState.ts';
import { InteractiveChart } from './components/InteractiveChart.tsx';
import {
  computeChartPopoverLayout,
  deriveChartGeometry,
  findNearestPointByX,
  mapClientXToChartX,
  reconcileActiveInspectionPoint,
  type HistoryPoint,
} from './state/chartGeometry.ts';
import {
  deriveDockerContainerModel,
  deriveDockerHeaderLabel,
  deriveDrivesHeaderLabel,
  deriveSmartDriveModel,
  deriveUpsPanelModel,
} from './state/hardwareModels.ts';
import {
  acceptChannelResponse,
  canStartChannelPoll,
  completeChannelRequest,
  createPollingSequenceTracker,
  invalidateChannelInFlight,
  issueChannelRequest,
  shouldReportChannelError,
} from './state/pollingAndFormat.ts';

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
