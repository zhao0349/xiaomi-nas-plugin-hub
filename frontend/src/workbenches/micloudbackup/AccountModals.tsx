import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type { KeyboardEvent } from 'react';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import { focusIfUninterrupted, getActiveElementInRoot } from '../../components/useModalKeyboardFocus';
import { buildFieldAriaProps } from '../../lib/useFormValidation';
import {
  acceptLoginEnter,
  closeReservedXiaomiAuthPopup,
  getXiaomiQrPresentation,
  isQrBackedXiaomiLoginTab,
  navigateReservedXiaomiAuthPopup,
  openXiaomiAuthPopup,
  openXiaomiAuthTab,
  preserveTwofaCodeAfterSelect as sharedPreserveTwofaCodeAfterSelect,
  reserveXiaomiAuthPopup,
  twofaChannelShortLabel as sharedTwofaChannelShortLabel,
  twofaResendDeadline as sharedTwofaResendDeadline,
  XIAOMI_AUTH_URL_RE,
  XIAOMI_LOGIN_TABS,
  xiaomiLoginExpiredMessage,
  XiaomiAccountLoginModal,
  XiaomiLoginFooterPrimaryActions,
  XiaomiLoginImportPanel,
  XiaomiLoginPasswordPanel,
  XiaomiLoginQrPanel,
  XiaomiLoginRedirectPanel,
  type PopupWindowHandle,
  type XiaomiLoginTab,
  type XiaomiTwofaChannel,
  type XiaomiTwofaChannelOption,
} from '../../components/XiaomiAccountLoginModal';
import { detectFrontendHostChannel, type FrontendHostChannel } from '../../lib/navigation';
import { mcbGet, mcbPost, MiCloudApiError } from './client';
import type { MiCloudAccountSummary } from './types';

type LoginTab = XiaomiLoginTab;

/** One in-flight credential request; aborted/older requests cannot publish UI state. */
export class LoginRequestGate {
  private active: AbortController | null = null;

  begin(): AbortController | null {
    if (this.active) return null;
    this.active = new AbortController();
    return this.active;
  }

  isCurrent(request: AbortController): boolean {
    return this.active === request && !request.signal.aborted;
  }

  finish(request: AbortController): boolean {
    if (!this.isCurrent(request)) return false;
    this.active = null;
    return true;
  }

  cancel(): void {
    const request = this.active;
    this.active = null;
    request?.abort();
  }
}

interface QrStartResp {
  flowId: string;
  status: string;
  qrDataUrl: string;
  loginUrl?: string;
  timeoutSec: number;
}

interface QrStatusResp {
  flowId: string;
  status: 'waiting' | 'scanned' | 'completed' | 'expired' | 'error' | 'cancelled';
  error: string | null;
  account: MiCloudAccountSummary | null;
}

export function activeQrImage(status: string, url: string): string {
  return status === 'waiting' || status === 'scanned' ? url : '';
}

export async function pollQrLoginStatus(flowId: string, get = mcbGet, signal?: AbortSignal): Promise<QrStatusResp | null> {
  try {
    return await get<QrStatusResp>(`accounts/login-qr/status?flowId=${encodeURIComponent(flowId)}`, signal);
  } catch (error) {
    if (error instanceof MiCloudApiError && error.code === 'QR_FLOW_NOT_FOUND') {
      return { flowId, status: 'expired', error: null, account: null };
    }
    return null; // Keep polling on a transient network failure.
  }
}

// A browser-side timeout or malformed response cannot tell us whether the
// backend consumed the challenge. Never resubmit the previous image or ticket.
export function passwordAttemptRecovery(
  error: unknown,
  stage: 'captcha' | 'twofa',
): 'keep' | 'restart' | 'refresh' | 'check-account' {
  if (error instanceof MiCloudApiError && error.status > 0 && error.code !== null) {
    return ['LOGIN_FLOW_BUSY', 'LOGIN_INVALID_CODE', 'LOGIN_2FA_WRONG'].includes(error.code)
      ? 'keep' : 'restart';
  }
  return stage === 'captcha' ? 'refresh' : 'check-account';
}

export type TwofaChannel = XiaomiTwofaChannel;
export type TwofaChannelOption = XiaomiTwofaChannelOption;
export const twofaChannelShortLabel = sharedTwofaChannelShortLabel;

export interface TwofaStatusResp {
  flowId: string;
  channel: TwofaChannel | null;
  status: 'idle' | 'waiting' | 'completed' | 'expired' | 'error' | 'cancelled' | 'twofa_required';
  challenge?: PasswordStartResp;
  terminal?: boolean;
  error: string | null;
  account: MiCloudAccountSummary | null;
}

export async function pollTwofaPushStatus(flowId: string, get = mcbGet, signal?: AbortSignal): Promise<TwofaStatusResp | null> {
  try {
    return await get<TwofaStatusResp>(`accounts/login-password/twofa-status?flowId=${encodeURIComponent(flowId)}`, signal);
  } catch (error) {
    if (error instanceof MiCloudApiError && error.code === 'LOGIN_FLOW_NOT_FOUND') {
      return {
        flowId,
        channel: 'device_push',
        status: 'expired',
        terminal: true,
        error: '验证会话已过期，请重新提交账号密码登录。',
        account: null,
      };
    }
    return null; // Keep polling on a transient network failure.
  }
}

// Schedule only after the preceding response. Cancelling also aborts any
// in-flight request and prevents a late response from publishing state.
export function startLoginStatusPolling<T>(
  poll: (signal: AbortSignal) => Promise<T | null>,
  onStatus: (status: T) => void,
  intervalMs = 2000,
): () => void {
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout>;
  const tick = async () => {
    if (controller.signal.aborted) return;
    const status = await poll(controller.signal);
    if (controller.signal.aborted) return;
    if (status !== null) onStatus(status);
    if (!controller.signal.aborted) timer = setTimeout(() => void tick(), intervalMs);
  };
  timer = setTimeout(() => void tick(), intervalMs);
  return () => {
    controller.abort();
    clearTimeout(timer);
  };
}

interface PasswordStartResp {
  status: 'completed' | 'captcha_required' | 'twofa_required';
  flowId?: string;
  captchaDataUrl?: string;
  channel?: TwofaChannel;
  maskedTarget?: string;
  devices?: string[];
  challengeSent?: boolean;
  resendCooldownSec?: number;
  availableChannels?: TwofaChannelOption[];
  sendError?: string;
  account?: MiCloudAccountSummary;
}

export const preserveTwofaCodeAfterSelect = sharedPreserveTwofaCodeAfterSelect;
export const twofaResendDeadline = sharedTwofaResendDeadline;

export interface AccountLoginModalProps {
  isOpen: boolean;
  reloginAccount: MiCloudAccountSummary | null;
  onClose: () => void;
  onSuccess: (account: MiCloudAccountSummary) => void;
  hostChannel?: FrontendHostChannel;
}

export function AccountLoginModal({
  isOpen,
  reloginAccount,
  onClose,
  onSuccess,
  hostChannel,
}: AccountLoginModalProps) {
  const channel = useMemo(() => hostChannel ?? detectFrontendHostChannel(), [hostChannel]);
  const [tab, setTab] = useState<LoginTab>('qr');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [errorSeq, setErrorSeq] = useState(0);

  const showError = useCallback((msg: string) => {
    setError(msg);
    setErrorSeq((s) => s + 1);
  }, []);

  // QR / Redirect state
  const [qrFlowId, setQrFlowId] = useState('');
  const [qrDataUrl, setQrDataUrl] = useState('');
  const [redirectUrl, setRedirectUrl] = useState('');
  const [qrStatus, setQrStatus] = useState<string>('');
  const cancelQrPollRef = useRef<(() => void) | null>(null);
  const activeFlowRef = useRef<string>('');
  const qrReqSeqRef = useRef(0);
  const reservedPopupRef = useRef<PopupWindowHandle | null>(null);

  // Password state
  const [accountInput, setAccountInput] = useState('');
  const [passwordInput, setPasswordInput] = useState('');
  const [captchaUrl, setCaptchaUrl] = useState('');
  const [captchaCode, setCaptchaCode] = useState('');
  const [captchaRefreshing, setCaptchaRefreshing] = useState(false);
  const credentialRequests = useRef(new LoginRequestGate());
  const [pwFlowId, setPwFlowId] = useState('');
  const pwFlowRef = useRef('');
  const [twofaChannel, setTwofaChannel] = useState<TwofaChannel | null>(null);
  const [twofaTarget, setTwofaTarget] = useState('');
  const [twofaDevices, setTwofaDevices] = useState<string[]>([]);
  const [twofaOptions, setTwofaOptions] = useState<TwofaChannelOption[]>([]);
  const [sentChannel, setSentChannel] = useState<TwofaChannel | null>(null);
  const twofaSent = twofaChannel !== null && twofaChannel === sentChannel;
  const [resendDeadline, setResendDeadline] = useState(0);
  const [now, setNow] = useState(Date.now);
  const waitSec = twofaSent ? Math.max(0, Math.ceil((resendDeadline - now) / 1000)) : 0;
  useEffect(() => {
    if (!resendDeadline || !isOpen) return;
    const tick = () => {
      const current = Date.now();
      setNow(current);
      if (current >= resendDeadline) window.clearInterval(timer);
    };
    const timer = window.setInterval(tick, 1000);
    tick();
    return () => window.clearInterval(timer);
  }, [resendDeadline, isOpen]);
  const [twofaPushStatus, setTwofaPushStatus] = useState<string>('');
  const [twofaCode, setTwofaCode] = useState('');
  const cancelPushPollRef = useRef<(() => void) | null>(null);
  const cancelBtnRef = useRef<HTMLButtonElement | null>(null);
  const captchaInputRef = useRef<HTMLInputElement | null>(null);
  const twofaStackRef = useRef<HTMLDivElement | null>(null);
  const twofaSendBtnRef = useRef<HTMLButtonElement | null>(null);
  const twofaResendBtnRef = useRef<HTMLButtonElement | null>(null);
  const twofaInputRef = useRef<HTMLInputElement | null>(null);
  const pendingFocusRef = useRef<null | 'captcha' | 'twofa-enter' | 'twofa-sent'>(null);
  const pendingFocusOriginRef = useRef<HTMLElement | null>(null);
  const [focusSeq, setFocusSeq] = useState(0);

  const requestFocus = useCallback((
    target: 'captcha' | 'twofa-enter' | 'twofa-sent',
    origin: HTMLElement | null = null,
  ) => {
    pendingFocusRef.current = target;
    pendingFocusOriginRef.current = origin;
    setFocusSeq((s) => s + 1);
  }, []);

  // Import state
  const [curlText, setCurlText] = useState('');
  const [manualUid, setManualUid] = useState('');
  const [manualPassToken, setManualPassToken] = useState('');
  const [manualDeviceId, setManualDeviceId] = useState('');

  const stopQrPolling = useCallback((cancelRemote: boolean) => {
    qrReqSeqRef.current += 1;
    cancelQrPollRef.current?.();
    cancelQrPollRef.current = null;
    closeReservedXiaomiAuthPopup(reservedPopupRef.current);
    reservedPopupRef.current = null;
    const fid = activeFlowRef.current;
    activeFlowRef.current = '';
    if (cancelRemote && fid) {
      void mcbPost('accounts/login-qr/cancel', { flowId: fid }).catch(() => {});
    }
  }, []);

  const stopPushPolling = useCallback(() => {
    cancelPushPollRef.current?.();
    cancelPushPollRef.current = null;
  }, []);

  const cancelPasswordFlowRemote = useCallback(() => {
    const fid = pwFlowRef.current;
    pwFlowRef.current = '';
    if (fid) {
      void mcbPost('accounts/login-password/cancel', { flowId: fid }).catch(() => {});
    }
  }, []);

  const clearPasswordChallenge = useCallback((cancelRemote = true) => {
    stopPushPolling();
    if (cancelRemote) cancelPasswordFlowRemote();
    else pwFlowRef.current = '';
    setCaptchaUrl('');
    setCaptchaCode('');
    setCaptchaRefreshing(false);
    setPwFlowId('');
    setTwofaChannel(null);
    setTwofaTarget('');
    setTwofaDevices([]);
    setTwofaOptions([]);
    setSentChannel(null);
    setResendDeadline(0);
    setTwofaPushStatus('');
    setTwofaCode('');
  }, [stopPushPolling, cancelPasswordFlowRemote]);

  const showChallenge = useCallback((resp: PasswordStartResp, preserveCode = false) => {
    if (!resp.flowId) return;
    const nextChannel: TwofaChannel = resp.channel || 'phone';
    const sent = resp.challengeSent === true || (resp.challengeSent === undefined && !resp.sendError);
    setError('');
    pwFlowRef.current = resp.flowId;
    setPwFlowId(resp.flowId);
    setCaptchaUrl('');
    setCaptchaCode('');
    setTwofaChannel(nextChannel);
    setTwofaTarget(resp.maskedTarget || '');
    setTwofaDevices(Array.isArray(resp.devices) ? resp.devices : []);
    setTwofaOptions(Array.isArray(resp.availableChannels) ? resp.availableChannels : []);
    setSentChannel(sent ? nextChannel : null);
    const time = Date.now();
    setNow(time);
    setResendDeadline(sent ? twofaResendDeadline(resp.resendCooldownSec, time) : 0);
    if (!sent || !preserveCode) setTwofaCode('');
    setTwofaPushStatus('');
  }, []);

  const startPushPolling = useCallback((flowId: string) => {
    stopPushPolling();
    setTwofaPushStatus('waiting');
    cancelPushPollRef.current = startLoginStatusPolling((signal) => pollTwofaPushStatus(flowId, mcbGet, signal), (st) => {
      if (pwFlowRef.current !== flowId) return;
      if (st.status === 'completed' && st.account) {
        stopPushPolling();
        pwFlowRef.current = '';
        onSuccess(st.account);
      } else if (st.status === 'twofa_required' && st.challenge?.flowId === flowId && st.challenge.challengeSent === false) {
        stopPushPolling();
        showChallenge(st.challenge);
        if (st.challenge.sendError) showError(st.challenge.sendError);
      } else if (st.terminal || st.status === 'twofa_required') {
        clearPasswordChallenge(!st.terminal);
        showError(st.error || '验证响应不完整，请重新登录。');
      } else if (st.status === 'expired' || st.status === 'error' || st.status === 'cancelled') {
        stopPushPolling();
        setTwofaPushStatus(st.status);
        showError(st.error || '设备确认未完成，请点击「重新推送」或切换其他验证方式。');
      } else {
        setTwofaPushStatus(st.status);
      }
    });
  }, [onSuccess, showError, showChallenge, clearPasswordChallenge, stopPushPolling]);

  const resetAll = useCallback(() => {
    pendingFocusRef.current = null;
    pendingFocusOriginRef.current = null;
    stopQrPolling(true);
    credentialRequests.current.cancel();
    setError('');
    setBusy(false);
    setQrFlowId('');
    setQrDataUrl('');
    setRedirectUrl('');
    setQrStatus('');
    setAccountInput('');
    setPasswordInput('');
    clearPasswordChallenge(true);
    setCurlText('');
    setManualUid('');
    setManualPassToken('');
    setManualDeviceId('');
  }, [stopQrPolling, clearPasswordChallenge]);

  // Invalidate on the commit that closes or retargets the dialog, before any
  // queued credential response can publish state into a subsequent opening.
  useLayoutEffect(() => () => {
    credentialRequests.current.cancel();
    stopQrPolling(true);
    stopPushPolling();
    cancelPasswordFlowRemote();
  }, [isOpen, reloginAccount?.accountId, stopQrPolling, stopPushPolling, cancelPasswordFlowRemote]);

  useEffect(() => {
    resetAll();
    if (!isOpen) return;
    setTab('qr');
  }, [isOpen, reloginAccount?.accountId, resetAll]);

  useLayoutEffect(() => {
    if (!isOpen || tab !== 'password' || busy) {
      return;
    }
    const target = pendingFocusRef.current;
    if (!target) {
      return;
    }

    const isEnabled = (el: HTMLElement | null): el is HTMLElement =>
      Boolean(el && el.isConnected && !('disabled' in el && (el as HTMLButtonElement | HTMLInputElement).disabled));

    let focusTarget: HTMLElement | null = null;
    if (target === 'captcha') {
      if (!pwFlowId || twofaChannel) {
        pendingFocusRef.current = null;
        return;
      }
      if (captchaUrl && isEnabled(captchaInputRef.current)) {
        focusTarget = captchaInputRef.current;
      }
    } else if (target === 'twofa-enter') {
      if (!twofaChannel) {
        pendingFocusRef.current = null;
        return;
      }
      const selectorBtn = twofaOptions.length > 1
        ? (twofaStackRef.current?.querySelector<HTMLElement>(
            '[role="radiogroup"] [tabindex="0"], [role="tablist"] [tabindex="0"]',
          ) ?? null)
        : null;
      if (isEnabled(selectorBtn)) {
        focusTarget = selectorBtn;
      } else if (!twofaSent && isEnabled(twofaSendBtnRef.current)) {
        focusTarget = twofaSendBtnRef.current;
      } else if (twofaSent && twofaChannel !== 'device_push' && isEnabled(twofaInputRef.current)) {
        focusTarget = twofaInputRef.current;
      } else if (twofaSent && twofaChannel === 'device_push' && waitSec === 0 && isEnabled(twofaResendBtnRef.current)) {
        focusTarget = twofaResendBtnRef.current;
      } else if (isEnabled(cancelBtnRef.current)) {
        focusTarget = cancelBtnRef.current;
      }
    } else if (target === 'twofa-sent') {
      if (!twofaChannel) {
        pendingFocusRef.current = null;
        return;
      }
      if (twofaSent && twofaChannel !== 'device_push' && isEnabled(twofaInputRef.current)) {
        focusTarget = twofaInputRef.current;
      } else if (twofaSent && twofaChannel === 'device_push') {
        focusTarget = waitSec > 0
          ? (isEnabled(cancelBtnRef.current) ? cancelBtnRef.current : null)
          : (isEnabled(twofaResendBtnRef.current) ? twofaResendBtnRef.current : isEnabled(cancelBtnRef.current) ? cancelBtnRef.current : null);
      } else if (!twofaSent && isEnabled(twofaSendBtnRef.current)) {
        focusTarget = twofaSendBtnRef.current;
      } else if (isEnabled(cancelBtnRef.current)) {
        focusTarget = cancelBtnRef.current;
      }
    }

    if (!focusTarget) {
      return;
    }
    const originEl = pendingFocusOriginRef.current;
    pendingFocusRef.current = null;
    pendingFocusOriginRef.current = null;
    focusIfUninterrupted(focusTarget, originEl);
  }, [isOpen, focusSeq, busy, tab, pwFlowId, captchaUrl, twofaChannel, twofaSent, twofaOptions.length, waitSec]);

  const startQr = useCallback(async (mode: 'qr' | 'redirect' = 'qr', popup: PopupWindowHandle | null = null) => {
    stopQrPolling(true);
    reservedPopupRef.current = popup;
    const seq = qrReqSeqRef.current;
    setError('');
    setBusy(true);
    setQrFlowId('');
    setQrDataUrl('');
    setRedirectUrl('');
    setQrStatus('loading');
    try {
      const resp = await mcbPost<QrStartResp>('accounts/login-qr/start', {
        reloginAccountId: reloginAccount?.accountId,
      });
      if (qrReqSeqRef.current !== seq) {
        closeReservedXiaomiAuthPopup(popup);
        void mcbPost('accounts/login-qr/cancel', { flowId: resp.flowId }).catch(() => {});
        return;
      }
      const loginUrl = XIAOMI_AUTH_URL_RE.test(resp.loginUrl || '') ? String(resp.loginUrl) : '';
      if (mode === 'redirect') {
        if (!loginUrl) {
          closeReservedXiaomiAuthPopup(popup);
          reservedPopupRef.current = null;
          setQrStatus('error');
          showError('未能获取有效的小米官方授权链接，请重试。');
          void mcbPost('accounts/login-qr/cancel', { flowId: resp.flowId }).catch(() => {});
          return;
        }
        if (popup) {
          navigateReservedXiaomiAuthPopup(popup, loginUrl);
          reservedPopupRef.current = null;
        } else if (channel === 'desktop_micro_app') {
          openXiaomiAuthTab(loginUrl);
        }
        setRedirectUrl(loginUrl);
      } else {
        setQrDataUrl(resp.qrDataUrl || '');
      }
      setQrFlowId(resp.flowId);
      activeFlowRef.current = resp.flowId;
      setQrStatus('waiting');
      cancelQrPollRef.current = startLoginStatusPolling((signal) => pollQrLoginStatus(resp.flowId, mcbGet, signal), (st) => {
        if (activeFlowRef.current !== resp.flowId || qrReqSeqRef.current !== seq) return;
        setQrStatus(st.status);
        if (st.status === 'completed' && st.account) {
          stopQrPolling(false);
          setRedirectUrl('');
          onSuccess(st.account);
        } else if (st.status === 'expired' || st.status === 'error' || st.status === 'cancelled') {
          stopQrPolling(false);
          setQrFlowId('');
          setQrDataUrl('');
          setRedirectUrl('');
          showError(st.status === 'expired' ? xiaomiLoginExpiredMessage(mode, channel)
            : st.error || (mode === 'redirect' ? '授权登录未完成，请重试。' : '扫码登录未完成，请刷新二维码。'));
        }
      });
    } catch (e) {
      if (qrReqSeqRef.current !== seq) {
        closeReservedXiaomiAuthPopup(popup);
        return;
      }
      closeReservedXiaomiAuthPopup(popup);
      reservedPopupRef.current = null;
      setRedirectUrl('');
      setQrStatus('error');
      showError(e instanceof Error ? e.message : (mode === 'redirect' ? '获取授权链接失败' : '获取二维码失败'));
    } finally {
      if (qrReqSeqRef.current === seq) {
        setBusy(false);
      }
    }
  }, [channel, onSuccess, reloginAccount?.accountId, showError, stopQrPolling]);

  const handleRedirectOpen = useCallback(() => {
    if (redirectUrl && (qrStatus === 'waiting' || qrStatus === 'scanned')) {
      if (channel === 'desktop_micro_app') {
        openXiaomiAuthTab(redirectUrl);
      } else {
        openXiaomiAuthPopup(redirectUrl);
      }
      return;
    }
    const popup = channel === 'lan_browser' ? reserveXiaomiAuthPopup() : null;
    void startQr('redirect', popup);
  }, [channel, qrStatus, redirectUrl, startQr]);

  useEffect(() => {
    if (isOpen && tab === 'qr' && !qrFlowId && !qrStatus) {
      void startQr('qr');
    }
  }, [isOpen, tab, qrFlowId, qrStatus, startQr]);

  const handleTabChange = (next: string) => {
    const nextTab = next as LoginTab;
    if (nextTab === tab) return;
    pendingFocusRef.current = null;
    pendingFocusOriginRef.current = null;
    credentialRequests.current.cancel();
    setBusy(false);
    if (tab === 'password') clearPasswordChallenge();
    if (isQrBackedXiaomiLoginTab(tab) || isQrBackedXiaomiLoginTab(nextTab)) {
      stopQrPolling(true);
      setQrFlowId('');
      setQrDataUrl('');
      setRedirectUrl('');
      setQrStatus('');
    }
    setError('');
    setTab(nextTab);
  };

  const handleClose = () => {
    credentialRequests.current.cancel();
    stopQrPolling(true);
    stopPushPolling();
    cancelPasswordFlowRemote();
    onClose();
  };

  const applyTwofaResp = (resp: PasswordStartResp, preserveCode = false) => {
    stopPushPolling();
    showChallenge(resp, preserveCode);
    if (resp.sendError) showError(resp.sendError);
    else if (resp.flowId && resp.channel === 'device_push' && resp.challengeSent !== false) {
      startPushPolling(resp.flowId);
    }
  };

  const handlePasswordError = (error: unknown, fallback: string, submitted?: 'captcha' | 'twofa'): boolean => {
    let message = error instanceof Error ? error.message : fallback;
    if (error instanceof MiCloudApiError && error.code === 'LOGIN_FLOW_NOT_FOUND') {
      clearPasswordChallenge(false);
      showError(message);
      return true;
    }
    if (submitted) {
      const recovery = passwordAttemptRecovery(error, submitted);
      if (recovery === 'restart' || recovery === 'check-account') {
        clearPasswordChallenge(false);
      } else if (recovery === 'refresh') {
        setCaptchaUrl('');
        setCaptchaCode('');
      }
      if (recovery === 'refresh') {
        message += '（验证码状态未知，请先刷新验证码再继续；也可关闭窗口查看账号是否已登录。）';
      } else if (recovery === 'check-account') {
        message += '（登录结果未知，请先关闭窗口查看账号列表，确认未登录后再登录。）';
      }
    }
    showError(message);
    return false;
  };

  const handlePasswordSubmit = async () => {
    if (!accountInput.trim() || !passwordInput || (pwFlowId && (!captchaUrl || !captchaCode.trim()))) return;
    const request = credentialRequests.current.begin();
    if (!request) return;
    const originEl = getActiveElementInRoot(cancelBtnRef.current);
    setError('');
    setBusy(true);
    try {
      const resp = await mcbPost<PasswordStartResp>('accounts/login-password/start', {
        account: accountInput.trim(),
        password: passwordInput,
        captchaCode: captchaCode.trim(),
        flowId: pwFlowId || undefined,
        reloginAccountId: reloginAccount?.accountId,
      }, request.signal);
      if (!credentialRequests.current.isCurrent(request)) return;
      if (resp.status === 'completed' && resp.account) {
        pwFlowRef.current = '';
        onSuccess(resp.account);
      } else if (resp.status === 'captcha_required' && resp.flowId) {
        pwFlowRef.current = resp.flowId;
        setPwFlowId(resp.flowId);
        setCaptchaUrl(resp.captchaDataUrl || '');
        setCaptchaCode('');
        if (resp.captchaDataUrl) {
          requestFocus('captcha', originEl);
        }
      } else if (resp.status === 'twofa_required' && resp.flowId) {
        applyTwofaResp(resp);
        requestFocus('twofa-enter', originEl);
      } else {
        clearPasswordChallenge();
        showError('登录验证响应不完整，请重新点击「登录」。');
      }
    } catch (e) {
      if (credentialRequests.current.isCurrent(request)) {
        handlePasswordError(e, '登录失败，请检查账号和密码', pwFlowId ? 'captcha' : undefined);
      }
    } finally {
      if (credentialRequests.current.finish(request)) setBusy(false);
    }
  };

  const displayTwofaOption = (option: TwofaChannelOption) => {
    setTwofaChannel(option.channel);
    setTwofaTarget(option.maskedTarget || '');
    setTwofaDevices(Array.isArray(option.devices) ? option.devices : []);
  };

  const handleTwofaSelect = async (channel: TwofaChannel) => {
    if (!pwFlowId || (channel === sentChannel && resendDeadline > Date.now())) return;
    const request = credentialRequests.current.begin();
    if (!request) return;
    const originEl = getActiveElementInRoot(cancelBtnRef.current);
    stopPushPolling();
    setError('');
    setBusy(true);
    try {
      const resp = await mcbPost<PasswordStartResp>('accounts/login-password/twofa-select', {
        flowId: pwFlowId,
        channel,
      }, request.signal);
      if (!credentialRequests.current.isCurrent(request)) return;
      if (resp.status === 'twofa_required' && resp.flowId === pwFlowId) {
        // A rejected send may restore the previously confirmed channel even
        // when the user asked to switch. Trust the returned channel, not the request.
        applyTwofaResp(resp, preserveTwofaCodeAfterSelect(resp, sentChannel));
        requestFocus('twofa-sent', originEl);
      } else {
        clearPasswordChallenge();
        showError('切换验证方式响应不完整，请重新提交账号密码登录。');
      }
    } catch (e) {
      if (!credentialRequests.current.isCurrent(request)) return;
      if (e instanceof MiCloudApiError && e.code === 'LOGIN_FLOW_NOT_FOUND') {
        clearPasswordChallenge(false);
      } else if (e instanceof MiCloudApiError && (e.code === 'LOGIN_FLOW_BUSY'
        || (sentChannel === 'device_push' && e.code === 'LOGIN_INVALID_INPUT'))) {
        if (sentChannel === 'device_push') {
          // A busy handoff leaves the original push active; invalid input may mean a new stage.
          if (e.code === 'LOGIN_FLOW_BUSY') {
            const push = twofaOptions.find((option) => option.channel === 'device_push');
            if (push) displayTwofaOption(push);
          }
          startPushPolling(pwFlowId);
        }
      } else {
        // Selecting a method may already have invalidated the previous challenge.
        setSentChannel(null);
        setResendDeadline(0);
        setTwofaCode('');
      }
      showError(e instanceof Error ? e.message : '切换或发送验证码失败，请重试');
    } finally {
      if (credentialRequests.current.finish(request)) setBusy(false);
    }
  };

  const handleCaptchaRefresh = async () => {
    if (!pwFlowId || twofaChannel) return;
    const request = credentialRequests.current.begin();
    if (!request) return;
    const originEl = getActiveElementInRoot(cancelBtnRef.current);
    setError('');
    setBusy(true);
    setCaptchaRefreshing(true);
    try {
      const resp = await mcbPost<{ flowId: string; captchaDataUrl: string }>(
        'accounts/login-password/captcha-refresh',
        { flowId: pwFlowId },
        request.signal,
      );
      if (!credentialRequests.current.isCurrent(request)) return;
      if (!resp.flowId || !resp.captchaDataUrl) {
        clearPasswordChallenge();
        showError('刷新验证码响应不完整，请重新点击「登录」。');
        return;
      }
      pwFlowRef.current = resp.flowId;
      setPwFlowId(resp.flowId);
      setCaptchaUrl(resp.captchaDataUrl);
      setCaptchaCode('');
      requestFocus('captcha', originEl);
    } catch (e) {
      if (!credentialRequests.current.isCurrent(request)) return;
      if (handlePasswordError(e, '验证码刷新失败，请重试')) return;
      // A transport failure could have arrived after the server changed the
      // challenge. Do not allow the old image/code to be submitted, but allow
      // another explicit refresh. A definite flow-busy response did not refresh.
      if (!(e instanceof MiCloudApiError && e.code === 'LOGIN_FLOW_BUSY')) {
        setCaptchaUrl('');
        setCaptchaCode('');
      }
    } finally {
      if (credentialRequests.current.finish(request)) {
        setBusy(false);
        setCaptchaRefreshing(false);
      }
    }
  };

  const handleTwofaVerify = async () => {
    if (!pwFlowId || !twofaCode.trim()) return;
    const request = credentialRequests.current.begin();
    if (!request) return;
    setError('');
    setBusy(true);
    try {
      const resp = await mcbPost<PasswordStartResp>('accounts/login-password/verify', {
        flowId: pwFlowId,
        code: twofaCode.trim(),
      }, request.signal);
      if (!credentialRequests.current.isCurrent(request)) return;
      if (resp.status === 'twofa_required' && resp.flowId === pwFlowId) {
        applyTwofaResp(resp);
      } else if (resp.status === 'completed' && resp.account) {
        stopPushPolling();
        pwFlowRef.current = '';
        onSuccess(resp.account);
      } else {
        clearPasswordChallenge();
        showError('验证响应不完整，请查看账号列表后重新登录。');
      }
    } catch (e) {
      if (credentialRequests.current.isCurrent(request)) handlePasswordError(e, '二次验证失败，请重试', 'twofa');
    } finally {
      if (credentialRequests.current.finish(request)) setBusy(false);
    }
  };

  const handleImportSubmit = async () => {
    const request = credentialRequests.current.begin();
    if (!request) return;
    setError('');
    setBusy(true);
    try {
      const resp = await mcbPost<{ account: MiCloudAccountSummary }>('accounts/import-credentials', {
        curlText: curlText.trim() || undefined,
        userId: manualUid.trim() || undefined,
        passToken: manualPassToken.trim() || undefined,
        deviceId: manualDeviceId.trim() || undefined,
        reloginAccountId: reloginAccount?.accountId,
      }, request.signal);
      if (credentialRequests.current.isCurrent(request)) {
        stopPushPolling();
        pwFlowRef.current = '';
        onSuccess(resp.account);
      }
    } catch (e) {
      if (credentialRequests.current.isCurrent(request)) {
        showError(e instanceof Error ? e.message : '导入凭据验证失败');
      }
    } finally {
      if (credentialRequests.current.finish(request)) setBusy(false);
    }
  };

  const passwordSubmitDisabled = busy || !accountInput.trim() || !passwordInput
    || Boolean(pwFlowId && (!captchaUrl || !captchaCode.trim()));
  const twofaSubmitDisabled = busy || !twofaCode.trim();

  const handleCredentialKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    if (!acceptLoginEnter(e)) return;
    if (twofaChannel) {
      if (twofaSent && twofaChannel !== 'device_push' && !twofaSubmitDisabled) void handleTwofaVerify();
    } else if (!passwordSubmitDisabled) {
      void handlePasswordSubmit();
    }
  };

  const visibleQrImage = activeQrImage(qrStatus, qrDataUrl);
  const qrView = getXiaomiQrPresentation(qrStatus, '已确认，正在获取小米云服务授权…');
  const activeRedirectUrl = (qrStatus === 'waiting' || qrStatus === 'scanned') ? redirectUrl : '';
  const actions = (
    <XiaomiLoginFooterPrimaryActions
      tab={tab}
      hostChannel={channel}
      redirectReady={Boolean(activeRedirectUrl)}
      testIdPrefix="mcb"
      qrBusy={busy}
      redirectBusy={busy && tab === 'redirect'}
      credBusy={busy}
      captchaRefreshing={captchaRefreshing}
      twofaChannel={twofaChannel}
      twofaSent={twofaSent}
      waitSec={waitSec}
      passwordSubmitDisabled={passwordSubmitDisabled}
      twofaSubmitDisabled={twofaSubmitDisabled}
      importSubmitDisabled={busy || (!curlText.trim() && (!manualUid.trim() || !manualPassToken.trim()))}
      importLabel="验证并导入"
      importBusyLabel="校验并保存…"
      onQrRefresh={() => void startQr('qr')}
      onRedirectOpen={handleRedirectOpen}
      onTwofaSelect={(ch) => void handleTwofaSelect(ch)}
      onTwofaVerify={() => void handleTwofaVerify()}
      onPasswordSubmit={() => void handlePasswordSubmit()}
      onImportSubmit={() => void handleImportSubmit()}
      twofaSendBtnRef={twofaSendBtnRef}
      twofaResendBtnRef={twofaResendBtnRef}
    />
  );

  return (
    <XiaomiAccountLoginModal
      isOpen={isOpen}
      modalId="mcb-login-modal"
      title={reloginAccount ? `重新登录：${reloginAccount.nickname}` : '添加小米账号'}
      subtitle="凭据仅存储在 NAS 本地 0600 文件中，支持多账号独立隔离。"
      onClose={handleClose}
      cancelDisabled={busy && tab === 'qr'}
      cancelButtonRef={cancelBtnRef}
      dialogTestId="mcb-login-dialog"
      errorTestId="mcb-login-error"
      error={error}
      errorSequence={errorSeq}
      tabs={XIAOMI_LOGIN_TABS}
      tab={tab}
      onTabChange={handleTabChange}
      actions={actions}
    >
      {tab === 'qr' ? (
        <XiaomiLoginQrPanel
          image={visibleQrImage}
          placeholder={qrView.placeholder}
          statusBadge={qrView.badge}
          statusMessage={qrView.hint}
        />
      ) : null}

      {tab === 'redirect' ? (
        <XiaomiLoginRedirectPanel
          loginUrl={activeRedirectUrl}
          flowKey={qrFlowId}
          statusBadge={qrStatus === 'scanned' ? '已扫码，待确认' : '等待授权中'}
          completionVerb="登录"
          testIdPrefix="mcb"
          hostChannel={channel}
        />
      ) : null}

      {tab === 'password' ? (
        <XiaomiLoginPasswordPanel
          testIdPrefix="mcb"
          busy={busy}
          passwordHint="密码仅用于向小米官方接口计算哈希并换取会话令牌，NAS 不会保存明文密码。"
          accountInput={accountInput}
          passwordInput={passwordInput}
          pwFlowId={pwFlowId}
          captchaUrl={captchaUrl}
          captchaCode={captchaCode}
          captchaRefreshing={captchaRefreshing}
          onAccountChange={(value) => {
            if (value !== accountInput && pwFlowId) {
              clearPasswordChallenge();
              setError('');
            }
            setAccountInput(value);
          }}
          onPasswordChange={(value) => {
            if (value !== passwordInput && pwFlowId) {
              clearPasswordChallenge();
              setError('');
            }
            setPasswordInput(value);
          }}
          onCaptchaCodeChange={setCaptchaCode}
          onCaptchaRefresh={() => void handleCaptchaRefresh()}
          onKeyDown={handleCredentialKeyDown}
          twofaChannel={twofaChannel}
          twofaTarget={twofaTarget}
          twofaDevices={twofaDevices}
          twofaOptions={twofaOptions}
          twofaSent={twofaSent}
          twofaPushStatus={twofaPushStatus}
          twofaCode={twofaCode}
          waitSec={waitSec}
          completionVerb="登录"
          onTwofaOptionBrowse={(chosen) => {
            displayTwofaOption(chosen);
            setNow(Date.now());
            setError('');
          }}
          onTwofaCodeChange={setTwofaCode}
          onTwofaResend={(ch) => void handleTwofaSelect(ch)}
          captchaInputRef={captchaInputRef}
          twofaStackRef={twofaStackRef}
          twofaInputRef={twofaInputRef}
        />
      ) : null}

      {tab === 'import' ? (
        <XiaomiLoginImportPanel
          testIdPrefix="mcb"
          curlPlaceholder="在浏览器登录 i.mi.com 后，复制任意请求的 cURL (bash/cmd/PowerShell) 粘贴到这里"
          manualHint="或手动填写 userId 与 passToken（兼容只导出部分 Cookie 的场景）："
          curlText={curlText}
          manualUid={manualUid}
          manualPassToken={manualPassToken}
          manualDeviceId={manualDeviceId}
          onCurlChange={setCurlText}
          onUidChange={setManualUid}
          onDeviceIdChange={setManualDeviceId}
          onPassTokenChange={setManualPassToken}
        />
      ) : null}
    </XiaomiAccountLoginModal>
  );
}

export interface E2eeUnlockModalProps {
  account: MiCloudAccountSummary | null;
  onClose: () => void;
  onUnlocked: (account: MiCloudAccountSummary) => void;
}

export function E2eeUnlockModal({ account, onClose, onUnlocked }: E2eeUnlockModalProps) {
  const [code, setCode] = useState('');
  const [pushed, setPushed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [errorSeq, setErrorSeq] = useState(0);
  const [codeInvalid, setCodeInvalid] = useState(false);
  const e2eeErrorId = useId();
  const codeInputRef = useRef<HTMLInputElement | null>(null);
  const pendingFocusCodeRef = useRef(false);
  const pendingFocusOriginRef = useRef<HTMLElement | null>(null);
  const [focusSeq, setFocusSeq] = useState(0);

  const showError = useCallback((msg: string) => {
    setError(msg);
    setErrorSeq((s) => s + 1);
  }, []);

  useEffect(() => {
    pendingFocusCodeRef.current = false;
    pendingFocusOriginRef.current = null;
    setCode('');
    setPushed(false);
    setError('');
    setCodeInvalid(false);
    setBusy(false);
  }, [account?.accountId]);

  useLayoutEffect(() => {
    if (!account || busy || !pendingFocusCodeRef.current) {
      return;
    }
    const inputEl = codeInputRef.current;
    if (inputEl && inputEl.isConnected && !inputEl.disabled) {
      const originEl = pendingFocusOriginRef.current;
      pendingFocusCodeRef.current = false;
      pendingFocusOriginRef.current = null;
      focusIfUninterrupted(inputEl, originEl);
    }
  }, [account, busy, focusSeq]);

  const handlePush = async () => {
    if (!account) return;
    const originEl = getActiveElementInRoot(codeInputRef.current);
    setError('');
    setBusy(true);
    try {
      await mcbPost('accounts/e2ee/push', { accountId: account.accountId });
      setPushed(true);
      pendingFocusCodeRef.current = true;
      pendingFocusOriginRef.current = originEl;
      setFocusSeq((s) => s + 1);
    } catch (e) {
      showError(e instanceof Error ? e.message : '推送验证码失败，请重试');
    } finally {
      setBusy(false);
    }
  };

  const handleUnlock = async () => {
    if (!account) return;
    if (!/^\d{6}$/.test(code.trim())) {
      setCodeInvalid(true);
      showError('请输入 6 位数字验证码');
      codeInputRef.current?.focus();
      return;
    }
    setError('');
    setCodeInvalid(false);
    setBusy(true);
    try {
      const resp = await mcbPost<{ account: MiCloudAccountSummary }>('accounts/e2ee/unlock', {
        accountId: account.accountId,
        code: code.trim(),
      });
      onUnlocked(resp.account);
    } catch (e) {
      setCodeInvalid(true);
      showError(e instanceof Error ? e.message : '解锁失败，请核对 6 位验证码');
    } finally {
      setBusy(false);
    }
  };

  return (
    <HyperGlassModal
      isOpen={Boolean(account)}
      modalId="mcb-e2ee-modal"
      title={`解锁端到端加密：${account?.nickname || ''}`}
      subtitle="此账号已开启小米云「高级数据保护」，需通过推送至您小米设备的 6 位验证码获取解密密钥。"
      onClose={onClose}
      dialogTestId="mcb-e2ee-dialog"
      footer={
        <div className="mcb-modal-footer-stack">
          {error ? (
            <div
              key={errorSeq}
              id={e2eeErrorId}
              role="alert"
              className="hg-modal-danger-box mcb-footer-alert is-attention-highlight"
              data-testid="mcb-e2ee-error"
            >
              <p className="mcb-footer-alert-text">{error}</p>
            </div>
          ) : null}
          <div className="mcb-modal-footer-actions">
            <button type="button" className="hg-btn" onClick={onClose} disabled={busy}>
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              onClick={() => void handleUnlock()}
              disabled={busy}
              data-testid="mcb-e2ee-submit-btn"
            >
              {busy ? '正在解锁…' : '验证并解锁'}
            </button>
          </div>
        </div>
      }
    >
      <div className="mcb-form-stack">
        <div className="hg-modal-info-box">
          <strong>第 1 步</strong>：点击下方按钮向您已登录的小米手机或平板推送 6 位验证码。解锁成功后，密钥仅保存在 NAS 本地 0600 状态文件中，仅当云端密钥版本更新时才需再次验证。
        </div>
        <div className="mcb-field-row">
          <button
            type="button"
            className="hg-btn"
            onClick={() => void handlePush()}
            disabled={busy}
            data-testid="mcb-e2ee-push-btn"
          >
            {pushed ? '重新推送 6 位验证码' : '推送 6 位验证码到设备'}
          </button>
          {pushed ? <span className="mcb-badge mcb-badge-success">已推送</span> : null}
        </div>
        <label className="mcb-field">
          <span className="mcb-field-label">第 2 步：输入 6 位数字验证码</span>
          <input
            ref={codeInputRef}
            type="text"
            inputMode="numeric"
            maxLength={6}
            className="hg-input mcb-code-input"
            value={code}
            {...buildFieldAriaProps({ invalid: codeInvalid && Boolean(error), errorId: e2eeErrorId })}
            onChange={(e) => {
              setCode(e.target.value.replace(/\D/g, '').slice(0, 6));
              setCodeInvalid(false);
              if (error) setError('');
            }}
            placeholder="000000"
            data-testid="mcb-e2ee-code-input"
          />
        </label>
      </div>
    </HyperGlassModal>
  );
}
