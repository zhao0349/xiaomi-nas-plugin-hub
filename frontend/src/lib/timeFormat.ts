export type UnixTimestampStyle = 'zh-locale' | 'ymdhm' | 'compact';

export interface FormatUnixTimestampOptions {
  style?: UnixTimestampStyle;
  /** Allow finite negative (pre-epoch) Unix timestamps instead of treating <= 0 as invalid. */
  allowNegative?: boolean;
  invalidFallback?: string;
  /** When provided, return this fallback if `new Date(epochSec * 1000)` produces an Invalid Date (`NaN`). */
  nanFallback?: string;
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
    allowNegative = false,
    invalidFallback = '—',
    nanFallback,
    nowMs = Date.now(),
  } = options;

  if (
    typeof epochSec !== 'number' ||
    !Number.isFinite(epochSec) ||
    (allowNegative ? epochSec === 0 : epochSec <= 0)
  ) {
    return invalidFallback;
  }

  try {
    const date = new Date(epochSec * 1000);
    if (nanFallback !== undefined && Number.isNaN(date.getTime())) {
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
    return date.toLocaleString('zh-CN', { hour12: false });
  } catch {
    return nanFallback ?? invalidFallback;
  }
}

export function formatClockDuration(rawSec: number | null | undefined): string {
  const clean =
    typeof rawSec === 'number' && Number.isFinite(rawSec) && rawSec > 0
      ? Math.floor(rawSec)
      : 0;
  const h = Math.floor(clean / 3600);
  const m = Math.floor((clean % 3600) / 60);
  const s = clean % 60;
  return h > 0 ? `${pad2(h)}:${pad2(m)}:${pad2(s)}` : `${pad2(m)}:${pad2(s)}`;
}
