import type { KeyboardEvent } from 'react';
import type { FrontendHostChannel } from '../lib/navigation';
import {
  copyTextToClipboard,
  selectElementText,
  type CopyTextToClipboardOptions,
  type SelectElementTextOptions,
} from '../lib/clipboard';

export { copyTextToClipboard, selectElementText };
export type { CopyTextToClipboardOptions, SelectElementTextOptions };

export type XiaomiLoginTab = 'qr' | 'password' | 'import' | 'redirect';
export type XiaomiTwofaChannel = 'device_push' | 'device_code' | 'phone' | 'email';

export interface XiaomiTwofaChannelOption {
  channel: XiaomiTwofaChannel;
  label: string;
  maskedTarget?: string;
  devices?: string[];
}

export const XIAOMI_LOGIN_TABS: ReadonlyArray<{ id: XiaomiLoginTab; label: string }> = [
  { id: 'qr', label: '扫码登录' },
  { id: 'password', label: '账号密码' },
  { id: 'redirect', label: '跳转登录' },
  { id: 'import', label: '导入登录凭据' },
];

export const XIAOMI_AUTH_URL_RE = /^https:\/\/(?:[a-z0-9-]+\.)*account\.xiaomi\.com(?::443)?(?:[/?#][^\s\\]*)?$/i;

export function isQrBackedXiaomiLoginTab(tab: XiaomiLoginTab): boolean {
  return tab === 'qr' || tab === 'redirect';
}

export function redirectActionLabel(channel: FrontendHostChannel, linkReady: boolean): string {
  if (channel === 'desktop_micro_app') return '打开小米授权页';
  return channel === 'mobile_app_webview' && !linkReady ? '获取授权链接' : '打开小米授权窗口';
}

export function xiaomiLoginExpiredMessage(tab: XiaomiLoginTab, channel: FrontendHostChannel): string {
  return tab === 'redirect'
    ? `授权链接已过期，请点击下方「${redirectActionLabel(channel, false)}」重试。`
    : '二维码已过期，请点击下方「刷新二维码」。';
}

export function twofaChannelShortLabel(channel: XiaomiTwofaChannel): string {
  switch (channel) {
    case 'device_push':
    case 'device_code':
      return '小米设备';
    case 'phone':
      return '手机短信';
    case 'email':
      return '邮箱';
    default:
      return channel;
  }
}

export function preserveTwofaCodeAfterSelect(
  resp: { challengeSent?: boolean; channel?: XiaomiTwofaChannel; sendError?: string },
  sentChannel: XiaomiTwofaChannel | null,
): boolean {
  return sentChannel !== null && resp.challengeSent === true && Boolean(resp.sendError) && resp.channel === sentChannel;
}

export function twofaResendDeadline(seconds: number | undefined, now: number): number {
  return seconds !== undefined && Number.isInteger(seconds) && seconds > 0 && seconds <= 86400
    ? now + seconds * 1000 : 0;
}

export interface XiaomiQrPresentation {
  badge: string;
  placeholder: string;
  hint: string;
}

export function getXiaomiQrPresentation(status: string, confirmingHint = '已确认，正在获取服务授权…'): XiaomiQrPresentation {
  switch (status) {
    case 'waiting':
      return {
        badge: '等待授权中',
        placeholder: '暂未获取到二维码',
        hint: '请使用小米手机「扫一扫」或「设置 → 小米账号」扫码确认',
      };
    case 'scanned':
      return {
        badge: '已扫码，待确认',
        placeholder: '暂未获取到二维码',
        hint: '已扫码，请在手机上点击「确认登录」',
      };
    case 'confirming':
      return {
        badge: '正在获取授权',
        placeholder: '暂未获取到二维码',
        hint: confirmingHint,
      };
    case 'loading':
      return {
        badge: '',
        placeholder: '正在获取登录二维码…',
        hint: '正在连接小米登录服务…',
      };
    case 'expired':
      return {
        badge: '',
        placeholder: '等待重新扫码',
        hint: '', // The modal alert already names the action to retry.
      };
    case 'error':
      return {
        badge: '',
        placeholder: '暂未获取到二维码',
        hint: '未能完成扫码登录，请刷新二维码或改用其他方式',
      };
    default:
      return {
        badge: '',
        placeholder: '暂未获取到二维码',
        hint: '',
      };
  }
}

export interface PopupWindowDocument {
  head?: { appendChild: (node: unknown) => void } | null;
  body?: { appendChild: (node: unknown) => void } | null;
  documentElement?: { appendChild: (node: unknown) => void } | null;
  createElement?: (tag: string) => Record<string, unknown>;
}

export interface PopupWindowHandle {
  opener?: unknown;
  closed?: boolean;
  document?: PopupWindowDocument | null;
  location?: { replace: (url: string) => void };
  close?: () => void;
}

interface PopupHostWindow {
  screenX?: number;
  screenY?: number;
  outerWidth?: number;
  outerHeight?: number;
  open?: (url: string, target: string, features: string) => unknown;
}

function buildCenteredPopupFeatures(targetWin: PopupHostWindow, extra = ''): string {
  const width = 480;
  const height = 680;
  const screenX = Number.isFinite(targetWin.screenX) ? Number(targetWin.screenX) : 0;
  const screenY = Number.isFinite(targetWin.screenY) ? Number(targetWin.screenY) : 0;
  const outerWidth = Number.isFinite(targetWin.outerWidth) && Number(targetWin.outerWidth) > 0
    ? Number(targetWin.outerWidth) : width;
  const outerHeight = Number.isFinite(targetWin.outerHeight) && Number(targetWin.outerHeight) > 0
    ? Number(targetWin.outerHeight) : height;
  const left = Math.max(0, Math.round(screenX + (outerWidth - width) / 2));
  const top = Math.max(0, Math.round(screenY + (outerHeight - height) / 2));
  return `popup=yes,width=${width},height=${height},left=${left},top=${top},resizable=yes,scrollbars=yes${extra}`;
}

export function openXiaomiAuthPopup(url: string, win?: PopupHostWindow): boolean {
  if (!XIAOMI_AUTH_URL_RE.test(url)) return false;
  const targetWin = win ?? (typeof window !== 'undefined' ? window : undefined);
  if (!targetWin || typeof targetWin.open !== 'function') return false;
  targetWin.open(url, '_blank', buildCenteredPopupFeatures(targetWin, ',noopener,noreferrer'));
  return true;
}

interface AnchorHostDocument {
  body?: { appendChild: (node: unknown) => void; removeChild?: (node: unknown) => void } | null;
  documentElement?: { appendChild: (node: unknown) => void; removeChild?: (node: unknown) => void } | null;
  createElement?: (tag: string) => Record<string, unknown>;
}

/**
 * Open a validated Xiaomi auth URL in a new tab/window using a transient anchor
 * click (with `referrerPolicy="no-referrer"`). Uses `appendChild`/`removeChild`
 * rather than `.append()`/`.remove()` for Electron micro-app compatibility.
 */
export function openXiaomiAuthTab(url: string, doc?: AnchorHostDocument): boolean {
  if (!XIAOMI_AUTH_URL_RE.test(url)) return false;
  const targetDoc = doc ?? (typeof document !== 'undefined' ? (document as unknown as AnchorHostDocument) : undefined);
  if (!targetDoc || typeof targetDoc.createElement !== 'function') return false;
  const container = targetDoc.body ?? targetDoc.documentElement;
  if (!container || typeof container.appendChild !== 'function') return false;
  const anchor = targetDoc.createElement('a');
  anchor.href = url;
  anchor.target = '_blank';
  anchor.rel = 'noopener noreferrer';
  anchor.referrerPolicy = 'no-referrer';
  if (anchor.style && typeof anchor.style === 'object') {
    (anchor.style as Record<string, unknown>).display = 'none';
  } else {
    anchor.style = { display: 'none' };
  }
  try {
    container.appendChild(anchor);
    if (typeof anchor.click !== 'function') return false;
    (anchor.click as () => void)();
    return true;
  } catch {
    return false;
  } finally {
    try {
      const parent = anchor.parentNode as { removeChild?: (node: unknown) => void } | null | undefined;
      if (parent && typeof parent.removeChild === 'function') {
        parent.removeChild(anchor);
      } else if (typeof container.removeChild === 'function') {
        container.removeChild(anchor);
      }
    } catch {
      // Ignore cleanup errors in restricted WebViews.
    }
  }
}

/**
 * Synchronously reserve a centered popup window inside the click gesture so
 * browsers do not block the popup after the async session-start request.
 * Callers must sever `opener` before navigating and close it on any failure.
 */
export function reserveXiaomiAuthPopup(win?: PopupHostWindow): PopupWindowHandle | null {
  const targetWin = win ?? (typeof window !== 'undefined' ? window : undefined);
  if (!targetWin || typeof targetWin.open !== 'function') return null;
  try {
    const opened = targetWin.open('about:blank', '_blank', buildCenteredPopupFeatures(targetWin));
    if (!opened || typeof opened !== 'object') return null;
    return opened as PopupWindowHandle;
  } catch {
    return null;
  }
}

export function navigateReservedXiaomiAuthPopup(popup: PopupWindowHandle | null, url: string): boolean {
  if (!popup || popup.closed || !XIAOMI_AUTH_URL_RE.test(url)) return false;
  try {
    popup.opener = null;
  } catch {
    // Some embedded WebViews expose read-only opener; still avoid crashing.
  }
  try {
    const doc = popup.document;
    if (doc && typeof doc.createElement === 'function') {
      const headContainer = doc.head ?? doc.documentElement;
      const bodyContainer = doc.body ?? doc.documentElement;
      if (headContainer && bodyContainer) {
        // Navigate from inside the popup document with no-referrer so Xiaomi's
        // /longPolling/login endpoint does not receive the NAS panel Referer
        // (which triggers code=10012 and invalidates the login ticket).
        const meta = doc.createElement('meta');
        meta.name = 'referrer';
        meta.content = 'no-referrer';
        headContainer.appendChild(meta);
        const anchor = doc.createElement('a');
        anchor.href = url;
        anchor.rel = 'noreferrer';
        anchor.referrerPolicy = 'no-referrer';
        bodyContainer.appendChild(anchor);
        if (typeof anchor.click === 'function') {
          (anchor.click as () => void)();
          return true;
        }
      }
      // Do not fall back to popup.location.replace(url) here: it inherits the
      // opener's Referer header and burns the Xiaomi ticket.
      closeReservedXiaomiAuthPopup(popup);
      return false;
    }
    if (popup.location && typeof popup.location.replace === 'function') {
      popup.location.replace(url);
      return true;
    }
  } catch {
    closeReservedXiaomiAuthPopup(popup);
  }
  return false;
}

export function closeReservedXiaomiAuthPopup(popup: PopupWindowHandle | null): void {
  if (!popup || popup.closed) return;
  try {
    popup.close?.();
  } catch {
    // Ignore cross-origin or already-closed handle errors.
  }
}

export function acceptLoginEnter(event: KeyboardEvent<HTMLInputElement>): boolean {
  if (
    event.key !== 'Enter' || event.defaultPrevented
    || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey
    || event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229
  ) return false;
  event.preventDefault();
  return !event.repeat;
}
