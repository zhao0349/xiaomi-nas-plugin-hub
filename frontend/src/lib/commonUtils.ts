export function isPlainObject(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

export function normalizeOptionalFiniteNumber(raw: unknown): number | null {
  if (raw === null || raw === undefined) {
    return null;
  }
  const num = Number(raw);
  return Number.isFinite(num) ? num : null;
}

export function prefersReducedMotion(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return false;
  }
  try {
    return window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  } catch {
    return false;
  }
}

export interface ScrollTargetPositionInput {
  elementTop: number;
  containerTop: number;
  currentScrollTop: number;
  stickyHeaderHeight: number;
  gapPx?: number;
}

export function computeScrollTargetTop(input: ScrollTargetPositionInput): number {
  const elementTop = Number.isFinite(input.elementTop) ? input.elementTop : 0;
  const containerTop = Number.isFinite(input.containerTop) ? input.containerTop : 0;
  const currentScrollTop = Number.isFinite(input.currentScrollTop) ? input.currentScrollTop : 0;
  const stickyHeaderHeight =
    Number.isFinite(input.stickyHeaderHeight) && input.stickyHeaderHeight > 0
      ? input.stickyHeaderHeight
      : 0;
  const gapPx =
    typeof input.gapPx === 'number' && Number.isFinite(input.gapPx) && input.gapPx >= 0
      ? input.gapPx
      : 14;
  return Math.max(
    0,
    Math.round(currentScrollTop + (elementTop - containerTop) - stickyHeaderHeight - gapPx),
  );
}

export function buildQrSvgPath(matrix: readonly (readonly boolean[])[]): string {
  const parts: string[] = [];
  for (let row = 0; row < matrix.length; row += 1) {
    const line = matrix[row];
    for (let col = 0; col < line.length; col += 1) {
      if (line[col]) {
        parts.push(`M${col} ${row}h1v1h-1z`);
      }
    }
  }
  return parts.join('');
}
