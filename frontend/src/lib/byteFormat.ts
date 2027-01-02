export interface FormatByteSizeOptions {
  /** Ordered base-1024 unit labels starting from bytes at index 0. */
  units: readonly [string, ...string[]];
  /** Returned when `bytes` is null, undefined, non-finite, or negative with `negativeHandling: 'fallback'`. */
  invalidFallback?: string;
  /** How finite negative values are handled: return `invalidFallback` (default) or clamp to 0. */
  negativeHandling?: 'fallback' | 'clamp';
  /** Round input upfront before scaling so values like 1023.6 promote to 1.0 of the next unit. */
  roundInput?: boolean;
  /** Round sub-1024 byte values with `Math.round` (default: true). Set false to preserve raw byte text. */
  roundBytes?: boolean;
  /** Decimal places for scaled units (unitIndex >= 1): a fixed number or callback `(value, unitIndex) => number`. */
  decimals?: number | ((value: number, unitIndex: number) => number);
}

export function formatByteSize(
  bytes: number | null | undefined,
  options: FormatByteSizeOptions,
): string {
  const {
    units,
    invalidFallback = `0 ${units[0]}`,
    negativeHandling = 'fallback',
    roundInput = false,
    roundBytes = true,
    decimals = 1,
  } = options;

  if (typeof bytes !== 'number' || !Number.isFinite(bytes)) {
    return invalidFallback;
  }

  let value = bytes;
  if (value < 0) {
    if (negativeHandling === 'clamp') {
      value = 0;
    } else {
      return invalidFallback;
    }
  }

  if (roundInput) {
    value = Math.round(value);
  }

  if (value === 0) {
    return `0 ${units[0]}`;
  }

  let unitIndex = 0;
  while (value >= 1024 && unitIndex < units.length - 1) {
    value /= 1024;
    unitIndex += 1;
  }

  if (unitIndex === 0) {
    const formattedBytes = roundBytes ? Math.round(value) : value;
    return `${formattedBytes} ${units[0]}`;
  }

  const precision = typeof decimals === 'function' ? decimals(value, unitIndex) : decimals;
  return `${value.toFixed(precision)} ${units[unitIndex]}`;
}

export function formatCloudSyncBytes(bytes: number | null | undefined): string {
  return formatByteSize(bytes, {
    units: ['B', 'KB', 'MB', 'GB'],
    invalidFallback: '0 B',
    decimals: (_value, idx) => (idx >= 3 ? 2 : 1),
  });
}
