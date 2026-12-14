export const TIME_UNITS = ['小时', '分钟', '秒钟'] as const;

export interface TimePickerStateOptions {
  showSeconds?: boolean;
  allowEndOfDay?: boolean;
}

export function padTimePart(n: number): string {
  return String(n).padStart(2, '0');
}

export function getTimePartCount(showSeconds = false): 2 | 3 {
  return showSeconds ? 3 : 2;
}

export function getTimeMaxHour(options?: TimePickerStateOptions): number {
  return options?.allowEndOfDay && !options?.showSeconds ? 24 : 23;
}

export function isEndOfDayHour(
  hourText: string | undefined,
  options?: TimePickerStateOptions,
): boolean {
  return Boolean(
    options?.allowEndOfDay &&
      !options?.showSeconds &&
      hourText !== undefined &&
      /^\d{1,2}$/.test(hourText) &&
      Number(hourText) === 24,
  );
}

export function splitTimeParts(value: string, showSeconds = false): string[] {
  const count = getTimePartCount(showSeconds);
  const raw = value.split(':');
  return Array.from({ length: count }, (_, i) => raw[i] ?? '');
}

export function isValidTimePart(
  text: string,
  index: number,
  options?: TimePickerStateOptions & { hourText?: string },
): boolean {
  if (!/^\d{1,2}$/.test(text)) {
    return false;
  }
  const num = Number(text);
  if (index === 0) {
    return num >= 0 && num <= getTimeMaxHour(options);
  }
  if (index === 1 && isEndOfDayHour(options?.hourText, options)) {
    return num === 0;
  }
  return num >= 0 && num < 60;
}

export function normalizeTimeParts(
  parts: readonly string[],
  options?: TimePickerStateOptions,
): string[] {
  const count = getTimePartCount(options?.showSeconds);
  const next = Array.from({ length: count }, (_, i) => parts[i] ?? '');
  if (isEndOfDayHour(next[0], options)) {
    next[1] = '00';
  }
  return next;
}

export function serializeTimeParts(
  parts: readonly string[],
  options?: TimePickerStateOptions,
): string {
  const count = getTimePartCount(options?.showSeconds);
  if (parts.length !== count) {
    return '';
  }
  const hourText = parts[0];
  const allValid = parts.every((part, i) =>
    isValidTimePart(part, i, { ...options, hourText }),
  );
  if (!allValid) {
    return '';
  }
  return parts.map((part) => padTimePart(Number(part))).join(':');
}

export function resolveTimeWheelInitialParts(
  parts: readonly string[],
  options?: TimePickerStateOptions,
): string[] {
  const normalized = normalizeTimeParts(parts, options);
  const hourText = normalized[0];
  return normalized.map((part, i) =>
    isValidTimePart(part, i, { ...options, hourText }) ? padTimePart(Number(part)) : '00',
  );
}

export function formatTimeDisplay(
  parts: readonly string[],
  showSeconds = false,
): string {
  const count = getTimePartCount(showSeconds);
  return Array.from({ length: count }, (_, i) => {
    const raw = parts[i] ?? '';
    if (!raw) {
      return '--';
    }
    return /^\d$/.test(raw) ? padTimePart(Number(raw)) : raw;
  }).join(':');
}
