export type CapacityResourceKind = 'cpu' | 'memory' | 'storage';

export type ProgressBarSpec =
  | {
      kind: 'capacity';
      percent: number | null | undefined;
      resourceKind?: CapacityResourceKind;
      warnThreshold?: number;
      dangerThreshold?: number;
    }
  | {
      kind: 'task';
      percent: number | null | undefined;
      phase: 'running' | 'confirming' | 'completed' | 'paused' | 'error';
    }
  | {
      kind: 'ups-countdown';
      elapsedSec: number;
      shutdownAfterSec: number;
      remainingSec?: number | null;
    };

export type ProgressBarTone =
  | 'normal'
  | 'primary'
  | 'ok'
  | 'warn'
  | 'danger'
  | 'danger-countdown';

export interface ProgressBarModel {
  kind: ProgressBarSpec['kind'];
  fillPercent: number;
  tone: ProgressBarTone;
  valueLabel: string;
  statusLabel: string | null;
  captionLabel: string | null;
}

function clampPercentValue(value: number | null | undefined): number {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return 0;
  }
  return Math.max(0, Math.min(100, Number(value)));
}

function formatCountdownMmSs(sec: number | null | undefined): string {
  if (sec === null || sec === undefined || Number.isNaN(Number(sec))) {
    return '00 分 00 秒';
  }
  const clean = Math.max(0, Math.floor(Number(sec)));
  const mm = String(Math.floor(clean / 60)).padStart(2, '0');
  const ss = String(clean % 60).padStart(2, '0');
  return `${mm} 分 ${ss} 秒`;
}

/**
 * Tri-Semantic ProgressBar Derivation (UI_UX_DESIGN.md §2.4):
 * - Type A ('capacity'): <75% normal, 75-89% warn, >=90% danger + text label
 * - Type B ('task'): 0-99% primary blue, 100% unconfirmed ('confirming') stays primary blue
 *   with '已传输 100% · 正在确认', server-confirmed ('completed') turns ok green '已完成'
 * - Type C ('ups-countdown'): fills left-to-right by elapsedSec/shutdownAfterSec,
 *   always high-visibility 'danger-countdown' alert tone regardless of 75% threshold
 */
export function deriveProgressBarModel(spec: ProgressBarSpec): ProgressBarModel {
  if (spec.kind === 'capacity') {
    const raw = spec.percent;
    if (raw === null || raw === undefined || Number.isNaN(Number(raw))) {
      return {
        kind: 'capacity',
        fillPercent: 0,
        tone: 'normal',
        valueLabel: '不可用',
        statusLabel: null,
        captionLabel: null,
      };
    }
    const pct = clampPercentValue(raw);
    const warnAt = spec.warnThreshold ?? 75;
    const dangerAt = spec.dangerThreshold ?? 90;
    const capacityStatusLabels: Record<CapacityResourceKind, { warn: string; danger: string }> = {
      cpu: { warn: '负载偏高', danger: '高负载告警' },
      memory: { warn: '内存占用偏高', danger: '内存即将耗尽' },
      storage: { warn: '存储空间将满', danger: '存储空间告急' },
    };
    const labels = capacityStatusLabels[spec.resourceKind ?? 'cpu'];

    if (pct >= dangerAt) {
      return {
        kind: 'capacity',
        fillPercent: pct,
        tone: 'danger',
        valueLabel: `${pct.toFixed(1)}%`,
        statusLabel: labels.danger,
        captionLabel: null,
      };
    }
    if (pct >= warnAt) {
      return {
        kind: 'capacity',
        fillPercent: pct,
        tone: 'warn',
        valueLabel: `${pct.toFixed(1)}%`,
        statusLabel: labels.warn,
        captionLabel: null,
      };
    }
    return {
      kind: 'capacity',
      fillPercent: pct,
      tone: 'normal',
      valueLabel: `${pct.toFixed(1)}%`,
      statusLabel: null,
      captionLabel: null,
    };
  }

  if (spec.kind === 'task') {
    const pct = clampPercentValue(spec.percent);
    if (spec.phase === 'completed') {
      return {
        kind: 'task',
        fillPercent: 100,
        tone: 'ok',
        valueLabel: '100%',
        statusLabel: '已完成',
        captionLabel: null,
      };
    }
    if (spec.phase === 'confirming' || (spec.phase === 'running' && pct >= 100)) {
      return {
        kind: 'task',
        fillPercent: 100,
        tone: 'primary',
        valueLabel: '100%',
        statusLabel: '已传输 100% · 正在确认',
        captionLabel: null,
      };
    }
    if (spec.phase === 'error') {
      return {
        kind: 'task',
        fillPercent: pct,
        tone: 'danger',
        valueLabel: `${pct.toFixed(0)}%`,
        statusLabel: '传输异常',
        captionLabel: null,
      };
    }
    if (spec.phase === 'paused') {
      return {
        kind: 'task',
        fillPercent: pct,
        tone: 'warn',
        valueLabel: `${pct.toFixed(0)}%`,
        statusLabel: '已暂停',
        captionLabel: null,
      };
    }
    return {
      kind: 'task',
      fillPercent: pct,
      tone: 'primary',
      valueLabel: `${pct.toFixed(0)}%`,
      statusLabel: '正在执行',
      captionLabel: null,
    };
  }

  // Type C: 'ups-countdown'
  const threshold = Math.max(1, Math.floor(Number(spec.shutdownAfterSec) || 300));
  const rawElapsed = Math.max(0, Math.floor(Number(spec.elapsedSec) || 0));
  const hasExplicitRemaining =
    spec.remainingSec !== null &&
    spec.remainingSec !== undefined &&
    !Number.isNaN(Number(spec.remainingSec));
  const remaining = hasExplicitRemaining
    ? Math.max(0, Math.floor(Number(spec.remainingSec)))
    : Math.max(0, threshold - rawElapsed);
  const elapsed = hasExplicitRemaining
    ? Math.max(rawElapsed, Math.max(0, threshold - remaining))
    : rawElapsed;
  const fillPercent = clampPercentValue((elapsed / threshold) * 100);

  return {
    kind: 'ups-countdown',
    fillPercent,
    tone: 'danger-countdown',
    valueLabel: `距插件关机复核 ${formatCountdownMmSs(remaining)}`,
    statusLabel: '设备管家关机策略',
    captionLabel: `已计时 ${formatCountdownMmSs(elapsed)} / ${formatCountdownMmSs(threshold)}。到时复核供电和策略，仍满足条件才请求系统关机。`,
  };
}
