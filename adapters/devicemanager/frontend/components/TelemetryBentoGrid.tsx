import React, { useMemo } from 'react';
import { HyperGlassIcon } from '../../../../frontend/src/components/HyperGlassIcon';
import { ProgressBar } from '../../../../frontend/src/components/ProgressBar';
import type { WorkbenchLoadStatus } from '../../../../frontend/src/components/WorkbenchErrorState';
import { resolveDeviceManagerSummaryValue } from '../runtime/controller';
import type { LiveSnapshotPayload } from '../runtime/types';
import { formatBytes, formatRateBps } from '../state/pollingAndFormat';

export interface TelemetryBentoGridProps {
  live: LiveSnapshotPayload | null;
  liveError: string | null;
  loadStatus: WorkbenchLoadStatus;
  maxTempText: string;
  avgTempText: string;
  fanCount: number;
}

export const TelemetryBentoGrid: React.FC<TelemetryBentoGridProps> = ({
  live,
  liveError,
  loadStatus,
  maxTempText,
  avgTempText,
  fanCount,
}) => {
  const cpuPercent =
    typeof live?.cpu?.percent === 'number' && Number.isFinite(live.cpu.percent)
      ? live.cpu.percent
      : null;
  const memPercent =
    typeof live?.memory?.percent === 'number' && Number.isFinite(live.memory.percent)
      ? live.memory.percent
      : null;
  const storagePercent =
    typeof live?.storage?.percent === 'number' && Number.isFinite(live.storage.percent)
      ? live.storage.percent
      : null;

  const cpuSubText = useMemo(() => {
    if (!live?.cpu) {
      return '正在采集核心与负载指标…';
    }
    const parts: string[] = [`${live.cpu.cores ?? '--'} 核心`];
    const rawLoad = live.cpu.load as
      | { load1?: number | null; load5?: number | null; load15?: number | null }
      | readonly [number, number, number]
      | null
      | undefined;
    if (Array.isArray(rawLoad) && rawLoad.length >= 3) {
      const [l1, l5, l15] = rawLoad;
      if (
        typeof l1 === 'number' &&
        Number.isFinite(l1) &&
        typeof l5 === 'number' &&
        Number.isFinite(l5) &&
        typeof l15 === 'number' &&
        Number.isFinite(l15)
      ) {
        parts.push(`平均负载 ${l1.toFixed(2)} / ${l5.toFixed(2)} / ${l15.toFixed(2)}`);
      }
    } else if (
      rawLoad &&
      'load1' in rawLoad &&
      typeof rawLoad.load1 === 'number' &&
      Number.isFinite(rawLoad.load1) &&
      typeof rawLoad.load5 === 'number' &&
      Number.isFinite(rawLoad.load5) &&
      typeof rawLoad.load15 === 'number' &&
      Number.isFinite(rawLoad.load15)
    ) {
      parts.push(
        `平均负载 ${rawLoad.load1.toFixed(2)} / ${rawLoad.load5.toFixed(2)} / ${rawLoad.load15.toFixed(2)}`,
      );
    }
    return parts.join(' · ');
  }, [live?.cpu]);

  const memSubText = useMemo(() => {
    const mem = live?.memory;
    if (!mem || mem.available === false) {
      return '内存容量数据不可用';
    }
    const base = `已用 ${formatBytes(mem.usedBytes)} / 总计 ${formatBytes(mem.totalBytes)}`;
    if (mem.swapTotalBytes && mem.swapTotalBytes > 0) {
      return `${base} · Swap ${formatBytes(mem.swapUsedBytes)}/${formatBytes(mem.swapTotalBytes)}`;
    }
    return base;
  }, [live?.memory]);

  const storageSubText = useMemo(() => {
    const st = live?.storage;
    if (!st || st.percent === null) {
      return '存储池路径未挂载或不可读';
    }
    return `${st.mount || '/nas/pool0'} · 已用 ${formatBytes(st.usedBytes)} / 可用 ${formatBytes(st.freeBytes)}`;
  }, [live?.storage]);

  const netValueText = useMemo(() => {
    const net = live?.network;
    if (!net || (net.rxBps === null && net.txBps === null)) {
      return '不可用';
    }
    return `↓ ${formatRateBps(net.rxBps)} · ↑ ${formatRateBps(net.txBps)}`;
  }, [live?.network]);

  const netSubText = useMemo(() => {
    const ifaces = live?.network?.interfaces ?? [];
    return ifaces.length > 0 ? `活动网卡：${ifaces.join(', ')}` : '未检测到活动物理网卡';
  }, [live?.network?.interfaces]);

  const diskIoValueText = useMemo(() => {
    const dio = live?.diskIo;
    if (!dio || (dio.readBps === null && dio.writeBps === null)) {
      return '不可用';
    }
    return `读 ${formatRateBps(dio.readBps)} · 写 ${formatRateBps(dio.writeBps)}`;
  }, [live?.diskIo]);

  const diskIoSubText = useMemo(() => {
    const devs = live?.diskIo?.devices ?? [];
    return devs.length > 0 ? `监控块设备：${devs.join(', ')}` : '未检测到块设备统计';
  }, [live?.diskIo?.devices]);

  return (
    <section className="hg-dm-bento-grid" aria-label="核心硬件与系统遥测概览">
      {/* Card 1: CPU */}
      <article className="hg-dm-metric-card">
        <div className="hg-dm-card-head">
          <span className="hg-dm-card-label">CPU 处理器负载</span>
          <span className="hg-dm-card-icon" aria-hidden="true">
            <HyperGlassIcon name="cpu-chip" size={18} />
          </span>
        </div>
        <div id="cpuValue" className="hg-dm-card-value tabular-nums">
          {cpuPercent !== null ? `${cpuPercent.toFixed(1)}%` : '不可用'}
        </div>
        <div id="cpuSub" className="hg-dm-card-sub tabular-nums">
          {cpuSubText}
        </div>
        <ProgressBar
          barId="cpuBar"
          spec={{ kind: 'capacity', percent: cpuPercent, resourceKind: 'cpu' }}
          ariaLabel="CPU 处理器负载百分比"
        />
      </article>

      {/* Card 2: Memory */}
      <article className="hg-dm-metric-card">
        <div className="hg-dm-card-head">
          <span className="hg-dm-card-label">系统内存与 Swap</span>
          <span className="hg-dm-card-icon" aria-hidden="true">
            <HyperGlassIcon name="memory-dimm" size={18} />
          </span>
        </div>
        <div id="memValue" className="hg-dm-card-value tabular-nums">
          {memPercent !== null ? `${memPercent.toFixed(1)}%` : '不可用'}
        </div>
        <div id="memSub" className="hg-dm-card-sub tabular-nums">
          {memSubText}
        </div>
        <ProgressBar
          barId="memBar"
          spec={{ kind: 'capacity', percent: memPercent, resourceKind: 'memory' }}
          ariaLabel="系统内存占用百分比"
        />
      </article>

      {/* Card 3: Storage Pool */}
      <article className="hg-dm-metric-card">
        <div className="hg-dm-card-head">
          <span className="hg-dm-card-label">存储池容量</span>
          <span className="hg-dm-card-icon" aria-hidden="true">
            <HyperGlassIcon name="storage-pool" size={18} />
          </span>
        </div>
        <div id="storageValue" className="hg-dm-card-value tabular-nums">
          {storagePercent !== null ? `${storagePercent.toFixed(1)}%` : '不可用'}
        </div>
        <div id="storageSub" className="hg-dm-card-sub tabular-nums">
          {storageSubText}
        </div>
        <ProgressBar
          barId="storageBar"
          spec={{ kind: 'capacity', percent: storagePercent, resourceKind: 'storage' }}
          ariaLabel="存储池容量占用百分比"
        />
      </article>

      {/* Card 4: Network Throughput */}
      <article className="hg-dm-metric-card">
        <div className="hg-dm-card-head">
          <span className="hg-dm-card-label">双工网络吞吐</span>
          <span className="hg-dm-card-icon" aria-hidden="true">
            <HyperGlassIcon name="net-duplex" size={18} />
          </span>
        </div>
        <div id="netValue" className="hg-dm-card-value hg-dm-card-value-sm tabular-nums">
          {netValueText}
        </div>
        <div id="netSub" className="hg-dm-card-sub tabular-nums">
          {netSubText}
        </div>
      </article>

      {/* Card 5: Disk I/O Throughput */}
      <article className="hg-dm-metric-card">
        <div className="hg-dm-card-head">
          <span className="hg-dm-card-label">磁盘 I/O 吞吐</span>
          <span className="hg-dm-card-icon" aria-hidden="true">
            <HyperGlassIcon name="disk-io" size={18} />
          </span>
        </div>
        <div id="diskIoValue" className="hg-dm-card-value hg-dm-card-value-sm tabular-nums">
          {diskIoValueText}
        </div>
        <div id="diskIoSub" className="hg-dm-card-sub tabular-nums">
          {diskIoSubText}
        </div>
      </article>

      {/* Card 6: Thermal & System Summary */}
      <article className="hg-dm-metric-card">
        <div className="hg-dm-card-head">
          <span className="hg-dm-card-label">硬件温控与运行状态</span>
          <span className="hg-dm-card-icon" aria-hidden="true">
            <HyperGlassIcon name="thermometer" size={18} />
          </span>
        </div>
        <div id="sysSummaryValue" className="hg-dm-card-value hg-dm-card-value-sm tabular-nums">
          {resolveDeviceManagerSummaryValue(live, liveError, loadStatus)}
        </div>
        <div id="sysSummarySub" className="hg-dm-card-sub tabular-nums">
          最高温度 {maxTempText} · 平均 {avgTempText} · 风扇转速{' '}
          {fanCount ? `${fanCount} 路` : '暂无读数'}
        </div>
      </article>
    </section>
  );
};
