export type NvrLandscapeDirection = 'cw' | 'ccw';
export type NvrFullscreenRotation = 'none' | NvrLandscapeDirection;

export interface NavigatorLike {
  userAgent?: string;
  platform?: string;
  maxTouchPoints?: number;
}

export interface OrientationWindowLike {
  innerWidth?: number;
  innerHeight?: number;
  navigator?: NavigatorLike;
  matchMedia?: (query: string) => { matches: boolean };
}

export function isIosGravityInverted(nav?: NavigatorLike | null): boolean {
  if (!nav) {
    return false;
  }
  const ua = nav.userAgent ?? '';
  const platform = nav.platform ?? '';
  const touchPoints = nav.maxTouchPoints ?? 0;
  return /iPad|iPhone|iPod/.test(ua) || (platform === 'MacIntel' && touchPoints > 1);
}

export function detectTouchMobileDevice(win?: OrientationWindowLike | null): boolean {
  if (!win) {
    return false;
  }
  // Exclude touchscreen laptops/desktops with a fine hoverable pointer.
  if (win.matchMedia?.('(hover: hover) and (pointer: fine)')?.matches) {
    return false;
  }
  return Boolean(
    (win.navigator?.maxTouchPoints ?? 0) > 0 ||
      win.matchMedia?.('(any-pointer: coarse)')?.matches,
  );
}

export function isPortraitViewport(win?: OrientationWindowLike | null): boolean {
  if (!win) {
    return false;
  }
  const w = win.innerWidth ?? 0;
  const h = win.innerHeight ?? 0;
  if (w > 0 && h > 0) {
    return h > w;
  }
  return Boolean(win.matchMedia?.('(orientation: portrait)')?.matches);
}

export type GravitySample =
  | {
      kind: 'motion';
      x: number | null | undefined;
      y: number | null | undefined;
      z?: number | null | undefined;
      isIos?: boolean;
    }
  | {
      kind: 'orientation';
      beta: number | null | undefined;
      gamma: number | null | undefined;
    };

export function resolveGravityLandscapeDirection(
  sample: GravitySample,
): NvrLandscapeDirection | null {
  if (sample.kind === 'motion') {
    const { x, y, isIos } = sample;
    if (typeof x !== 'number' || typeof y !== 'number' || !Number.isFinite(x) || !Number.isFinite(y)) {
      return null;
    }
    const sign = isIos ? -1 : 1;
    const upX = sign * x;
    const upY = sign * y;
    if (Math.abs(upX) >= 4.5 && Math.abs(upX) > Math.abs(upY) * 1.15) {
      return upX > 0 ? 'cw' : 'ccw';
    }
    return null;
  }

  const { beta, gamma } = sample;
  if (
    typeof beta !== 'number' ||
    typeof gamma !== 'number' ||
    !Number.isFinite(beta) ||
    !Number.isFinite(gamma)
  ) {
    return null;
  }
  const betaRad = (beta * Math.PI) / 180;
  const gammaRad = (gamma * Math.PI) / 180;
  const upX = -Math.cos(betaRad) * Math.sin(gammaRad);
  const upY = Math.sin(betaRad);
  if (Math.abs(upX) >= 0.46 && Math.abs(upX) > Math.abs(upY) * 1.15) {
    return upX > 0 ? 'cw' : 'ccw';
  }
  return null;
}

export function computeRotatedTrackFraction(params: {
  clientX: number;
  clientY: number;
  rect: { left: number; top: number; width: number; height: number };
  rotation: NvrFullscreenRotation;
}): number {
  const { clientX, clientY, rect, rotation } = params;
  let raw: number;
  if (rotation === 'cw') {
    if (!Number.isFinite(rect.height) || rect.height <= 0) return 0;
    raw = (clientY - rect.top) / rect.height;
  } else if (rotation === 'ccw') {
    if (!Number.isFinite(rect.height) || rect.height <= 0) return 0;
    raw = (rect.top + rect.height - clientY) / rect.height;
  } else {
    if (!Number.isFinite(rect.width) || rect.width <= 0) return 0;
    raw = (clientX - rect.left) / rect.width;
  }
  if (!Number.isFinite(raw)) {
    return 0;
  }
  return Math.max(0, Math.min(1, raw));
}
