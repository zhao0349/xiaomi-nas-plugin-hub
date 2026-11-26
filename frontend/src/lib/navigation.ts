export type HostEntryMode = 'app-embedded' | 'lan-direct';
export type FrontendHostChannel = 'desktop_micro_app' | 'mobile_app_webview' | 'lan_browser';

export type CapabilityState = 'supported' | 'unsupported' | 'insecure_context' | 'unknown';

export interface RuntimeCapabilities {
  entryMode: HostEntryMode;
  secureContext: boolean;
  backdropBlur: CapabilityState;
  clipboardWrite: CapabilityState;
  directoryPicker: CapabilityState;
  reducedMotion: boolean;
}

const HUB_PATH_REGEX = /(\/plugin\/[^/]+\/pluginhub)(?:\/|$)/;

/**
 * Resolves the canonical Hub plugin prefix without trailing slash.
 * Strips Windows Electron drive prefixes (e.g. `/C:/plugin/10001/pluginhub/index.html`)
 * and respects authenticated bridge injection (`__COMMUNITY_BASE_PATH__`).
 */
export function resolveHubBasePrefix(
  pathname: string,
  injectedPrefix?: string | null,
): string {
  const trimmedInjected = (injectedPrefix ?? '').trim().replace(/^\/[A-Za-z]:(?=\/|$)/, '');
  if (trimmedInjected.startsWith('/plugin/')) {
    return trimmedInjected.replace(/\/+$/, '');
  }
  const cleanPathname = (pathname || '').replace(/^\/[A-Za-z]:(?=\/|$)/, '');
  const match = cleanPathname.match(HUB_PATH_REGEX);
  return match ? match[1] : '';
}

/**
 * Joins a resolved base prefix and a relative path into a clean same-origin URL.
 * Never allows a Windows drive prefix or parent-directory escape into API/asset URLs.
 */
export function buildHubResourceUrl(prefix: string, relativePath: string): string {
  const cleanPrefix = (prefix ?? '')
    .trim()
    .replace(/^\/[A-Za-z]:(?=\/|$)/, '')
    .replace(/\/+$/, '');
  if (
    cleanPrefix &&
    (cleanPrefix.includes('\\') ||
      /^\/\//.test(cleanPrefix) ||
      /^[A-Za-z][A-Za-z0-9+.-]*:/.test(cleanPrefix) ||
      /(?:^|\/)\.\.(?:\/|$)/.test(cleanPrefix))
  ) {
    throw new Error('Invalid Hub base prefix');
  }

  const rawRel = (relativePath ?? '').trim();
  if (rawRel) {
    if (
      /^\/\//.test(rawRel) ||
      /^\/?[A-Za-z]:(?:[\\/]|$)/.test(rawRel) ||
      /^[A-Za-z][A-Za-z0-9+.-]*:/.test(rawRel) ||
      rawRel.includes('\\')
    ) {
      throw new Error('Invalid Hub resource path');
    }
    const pathOnly = rawRel.split(/[?#]/)[0];
    let decodedPath = pathOnly;
    try {
      decodedPath = decodeURIComponent(pathOnly);
    } catch {
      throw new Error('Invalid Hub resource path');
    }
    if (
      decodedPath.includes('\\') ||
      /(?:^|\/)\.\.(?:\/|$)/.test(pathOnly) ||
      /(?:^|\/)\.\.(?:\/|$)/.test(decodedPath)
    ) {
      throw new Error('Invalid Hub resource path');
    }
  }

  const cleanRel = rawRel.replace(/^\/+/, '');
  if (!cleanPrefix) {
    return cleanRel ? `./${cleanRel}` : './';
  }
  return `${cleanPrefix}/${cleanRel}`;
}

/**
 * Identifies whether the page is hosted inside the Xiaomi App (Electron / micro-app / WebView)
 * or accessed directly via a LAN browser tab.
 * Note: Used strictly for navigation/container mounting and entry display, NEVER as authentication
 * and NEVER to preemptively disable CSS/Web capabilities.
 */
/**
 * Classifies the active frontend entry channel into three mutually exclusive modes:
 * - `desktop_micro_app`: Windows Xiaomi NAS desktop Electron/micro-app shell
 * - `mobile_app_webview`: Mobile Xiaomi App WebView proxied via `/plugin/<uid>/pluginhub/`
 * - `lan_browser`: Direct LAN browser access (e.g. `https://<nas>:18443/`)
 */
export function detectFrontendHostChannel(
  win?: {
    location?: { pathname?: string; protocol?: string };
    __MICRO_APP_ENVIRONMENT__?: unknown;
    __MICRO_APP_PUBLIC_PATH__?: unknown;
  },
  injectedBasePath?: string | null,
): FrontendHostChannel {
  const target = win ?? (typeof window !== 'undefined' ? (window as unknown as Record<string, unknown>) : undefined);
  if (!target) {
    const trimmedInjected = (injectedBasePath ?? '').trim();
    if (/^\/[A-Za-z]:\/plugin\//.test(trimmedInjected)) {
      return 'desktop_micro_app';
    }
    if (HUB_PATH_REGEX.test(trimmedInjected) || trimmedInjected.startsWith('/plugin/')) {
      return 'mobile_app_webview';
    }
    return 'lan_browser';
  }
  const loc = target.location as { pathname?: string; protocol?: string } | undefined;
  const pathname = loc?.pathname ?? '';
  const protocol = (loc?.protocol ?? '').toLowerCase();
  if (
    Boolean(target.__MICRO_APP_ENVIRONMENT__) ||
    Boolean(target.__MICRO_APP_PUBLIC_PATH__) ||
    protocol === 'file:' ||
    /^\/[A-Za-z]:\/plugin\//.test(pathname)
  ) {
    return 'desktop_micro_app';
  }
  const trimmedInjected = (injectedBasePath ?? '').trim();
  if (
    HUB_PATH_REGEX.test(pathname) ||
    /^\/[A-Za-z]:\/plugin\//.test(trimmedInjected) ||
    HUB_PATH_REGEX.test(trimmedInjected) ||
    trimmedInjected.startsWith('/plugin/')
  ) {
    return /^\/[A-Za-z]:\/plugin\//.test(trimmedInjected)
      ? 'desktop_micro_app'
      : 'mobile_app_webview';
  }
  return 'lan_browser';
}

export function detectHostEnvironment(win?: {
  location?: { pathname?: string; protocol?: string };
  __MICRO_APP_ENVIRONMENT__?: unknown;
  __MICRO_APP_PUBLIC_PATH__?: unknown;
}): HostEntryMode {
  return detectFrontendHostChannel(win) === 'lan_browser' ? 'lan-direct' : 'app-embedded';
}

/**
 * Passively probes runtime capabilities without triggering startup permission prompts.
 * Distinguishes `supported`, `unsupported`, `insecure_context`, and `unknown`.
 */
export function detectRuntimeCapabilities(
  win?: {
    isSecureContext?: boolean;
    location?: { pathname?: string };
    navigator?: { clipboard?: { writeText?: unknown } };
    showDirectoryPicker?: unknown;
    matchMedia?: (query: string) => { matches: boolean };
    __MICRO_APP_ENVIRONMENT__?: unknown;
    __MICRO_APP_PUBLIC_PATH__?: unknown;
  },
  cssSupports?: (property: string, value: string) => boolean,
): RuntimeCapabilities {
  const targetWin =
    win ?? (typeof window !== 'undefined' ? (window as unknown as NonNullable<typeof win>) : undefined);
  const supportsFn =
    cssSupports ??
    (typeof CSS !== 'undefined' && typeof CSS.supports === 'function'
      ? CSS.supports.bind(CSS)
      : undefined);

  const entryMode = detectHostEnvironment(targetWin);
  const secureContext = Boolean(targetWin?.isSecureContext);

  let backdropBlur: CapabilityState = 'unknown';
  if (supportsFn) {
    const hasBlur =
      supportsFn('backdrop-filter', 'blur(16px)') ||
      supportsFn('-webkit-backdrop-filter', 'blur(16px)');
    backdropBlur = hasBlur ? 'supported' : 'unsupported';
  }

  let clipboardWrite: CapabilityState = 'unknown';
  if (targetWin) {
    if (!secureContext) {
      clipboardWrite = 'insecure_context';
    } else if (typeof targetWin.navigator?.clipboard?.writeText === 'function') {
      clipboardWrite = 'supported';
    } else {
      clipboardWrite = 'unsupported';
    }
  }

  let directoryPicker: CapabilityState = 'unknown';
  if (targetWin) {
    if (!secureContext) {
      directoryPicker = 'insecure_context';
    } else if (typeof targetWin.showDirectoryPicker === 'function') {
      directoryPicker = 'supported';
    } else {
      directoryPicker = 'unsupported';
    }
  }

  const reducedMotion = Boolean(
    targetWin?.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches,
  );

  return {
    entryMode,
    secureContext,
    backdropBlur,
    clipboardWrite,
    directoryPicker,
    reducedMotion,
  };
}

export interface LanLoginPayload {
  userId: string;
  token: string;
}

/**
 * Builds the `/api/auth/login` JSON payload while preserving leading/trailing whitespace
 * in `adminToken` (so valid passwords with boundary spaces match the exact stored PBKDF2 digest),
 * while trimming `userId`.
 */
export function buildLanLoginPayload(
  userId: string,
  adminToken: string,
): LanLoginPayload | null {
  const trimmedUser = userId.trim();
  if (!trimmedUser || !adminToken.trim()) {
    return null;
  }
  return {
    userId: trimmedUser,
    token: adminToken,
  };
}

export interface LanLogoutOutcome {
  confirmed: boolean;
  clearLocalSession: boolean;
  message: string;
}

/**
 * Classifies the result of `POST /api/auth/logout` so the UI only reports logout
 * success after the server confirms session revocation (or reports 401 already invalid).
 * On network or server errors, the browser HttpOnly cookie may still be active, so local
 * tokens are preserved for retry and the user is explicitly warned.
 */
export function resolveLanLogoutOutcome(params: {
  networkError?: boolean;
  httpStatus?: number;
  payloadOk?: boolean | null;
  serverError?: string | null;
}): LanLogoutOutcome {
  if (params.networkError) {
    return {
      confirmed: false,
      clearLocalSession: false,
      message: '退出登录请求未送达服务端，浏览器会话可能仍有效，请检查网络后重试',
    };
  }
  const status = typeof params.httpStatus === 'number' ? params.httpStatus : 0;
  if (status >= 200 && status < 300 && params.payloadOk === true) {
    return {
      confirmed: true,
      clearLocalSession: true,
      message: '已退出局域网管理会话',
    };
  }
  if (status === 401) {
    return {
      confirmed: true,
      clearLocalSession: true,
      message: '当前局域网管理会话已失效，请重新登录',
    };
  }
  const detail = (params.serverError ?? '').trim();
  return {
    confirmed: false,
    clearLocalSession: false,
    message: detail
      ? `服务端未能确认退出登录（${detail}），请重试`
      : `服务端未能确认退出登录（HTTP ${status || '异常'}），请重试`,
  };
}

/**
 * Computes bounded scroll viewport height for Xiaomi desktop `micro-app` containers
 * so inner `.hg-app-shell` owns scrolling reliably without relying on document scroll.
 */
export function computeDesktopScrollViewportHeight(
  viewportHeight: number,
  topOffsetPx: number,
  minHeightPx = 320,
): number {
  const safeMin = Number.isFinite(minHeightPx) ? Math.max(0, Math.round(minHeightPx)) : 320;
  const safeViewport = Number.isFinite(viewportHeight) ? viewportHeight : 0;
  if (safeViewport <= 0) {
    return safeMin;
  }
  const safeOffset = Number.isFinite(topOffsetPx) ? Math.max(0, topOffsetPx) : 0;
  return Math.max(safeMin, Math.round(safeViewport - safeOffset));
}

export function formatHostChannelLabel(channel: FrontendHostChannel): string {
  switch (channel) {
    case 'desktop_micro_app':
      return '小米桌面客户端';
    case 'mobile_app_webview':
      return '小米手机端';
    case 'lan_browser':
    default:
      return '局域网直连';
  }
}
