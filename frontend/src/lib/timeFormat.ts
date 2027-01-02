export type UnixTimestampStyle = 'zh-locale' | 'locale' | 'ymdhm' | 'compact';

export interface FormatUnixTimestampOptions {
  style?: UnixTimestampStyle;
  invalidFallback?: string;
  nanFallback?: string;
  onErrorFallback?: (epochSec: number) => string;
  nowMs?: number;
}

function pad2(n: number): string {
  return String(n).padStart(2, '0');
}

export function formatUnixTimestamp(
  epochSec: number | null | undefined,
  options: FormatUnixTimestampOptions = {},
): string {
  const {
    style = 'zh-locale',
    invalidFallback = '—',
    nanFallback = invalidFallback,
    onErrorFallback,
    nowMs = Date.now(),
  } = options;

  if (typeof epochSec !== 'number' || !Number.isFinite(epochSec) || epochSec <= 0) {
    return invalidFallback;
  }

  try {
    const date = new Date(epochSec * 1000);
    if (Number.isNaN(date.getTime())) {
      return nanFallback;
    }
    if (style === 'ymdhm') {
      return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())} ${pad2(date.getHours())}:${pad2(date.getMinutes())}`;
    }
    if (style === 'compact') {
      const mm = pad2(date.getMonth() + 1);
      const dd = pad2(date.getDate());
      const hh = pad2(date.getHours());
      const mi = pad2(date.getMinutes());
      const ref = new Date(nowMs);
      if (date.getFullYear() === ref.getFullYear()) {
        return `${mm}-${dd} ${hh}:${mi}`;
      }
      return `${date.getFullYear()}-${mm}-${dd} ${hh}:${mi}`;
    }
    if (style === 'locale') {
      return date.toLocaleString();
    }
    return date.toLocaleString('zh-CN', { hour12: false });
  } catch {
    return onErrorFallback ? onErrorFallback(epochSec) : nanFallback;
  }
}

export interface FormatClockDurationOptions {
  style?: 'hms' | 'mmss-zh';
  invalidFallback?: string;
}

export function formatClockDuration(
  rawSec: number | null | undefined,
  options: FormatClockDurationOptions = {},
): string {
  const { style = 'hms', invalidFallback } = options;
  if (rawSec === null || rawSec === undefined || !Number.isFinite(Number(rawSec))) {
    if (invalidFallback !== undefined) {
      return invalidFallback;
    }
    return style === 'mmss-zh' ? '00 分 00 秒' : '00:00';
  }
  const clean = Math.max(0, Math.floor(Number(rawSec)));
  if (style === 'mmss-zh') {
    const mm = pad2(Math.floor(clean / 60));
    const ss = pad2(clean % 60);
    return `${mm} 分 ${ss} 秒`;
  }
  const h = Math.floor(clean / 3600);
  const m = Math.floor((clean % 3600) / 60);
  const s = clean % 60;
  return h > 0 ? `${pad2(h)}:${pad2(m)}:${pad2(s)}` : `${pad2(m)}:${pad2(s)}`;
}

export type ZhDurationStyle = 'uptime' | 'uptime-compact' | 'remaining';

export function formatZhDuration(
  seconds: number | null | undefined,
  style: 'uptime-compact',
): string | null;
export function formatZhDuration(
  seconds: number | null | undefined,
  style?: 'uptime' | 'remaining',
): string;
export function formatZhDuration(
  seconds: number | null | undefined,
  style: ZhDurationStyle = 'uptime',
): string | null {
  if (style === 'uptime-compact') {
    if (typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds < 0) {
      return null;
    }
    const totalMin = Math.floor(seconds / 60);
    if (totalMin < 60) {
      return `${Math.max(1, totalMin)} 分钟`;
    }
    const totalHours = Math.floor(totalMin / 60);
    const remMin = totalMin % 60;
    if (totalHours < 24) {
      return remMin > 0 ? `${totalHours} 小时 ${remMin} 分钟` : `${totalHours} 小时`;
    }
    const days = Math.floor(totalHours / 24);
    const remHours = totalHours % 24;
    return remHours > 0 ? `${days} 天 ${remHours} 小时` : `${days} 天`;
  }

  if (seconds === null || seconds === undefined || !Number.isFinite(Number(seconds))) {
    return style === 'remaining' ? '估算中' : '不可用';
  }
  const clean = Math.max(0, Math.floor(Number(seconds)));
  if (style === 'remaining') {
    if (clean < 60) {
      return `约 ${clean} 秒`;
    }
    const hours = Math.floor(clean / 3600);
    const mins = Math.ceil((clean % 3600) / 60);
    if (hours > 0) {
      return `约 ${hours} 小时 ${mins} 分钟`;
    }
    return `约 ${mins} 分钟`;
  }

  const days = Math.floor(clean / 86400);
  const hours = Math.floor((clean % 86400) / 3600);
  const mins = Math.floor((clean % 3600) / 60);
  if (days > 0) {
    return `${days} 天 ${hours} 小时 ${mins} 分`;
  }
  if (hours > 0) {
    return `${hours} 小时 ${mins} 分`;
  }
  return `${mins} 分钟`;
}
