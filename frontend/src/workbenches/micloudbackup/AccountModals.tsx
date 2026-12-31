import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { KeyboardEvent } from 'react';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import { HyperGlassTextarea } from '../../components/HyperGlassTextarea';
import { SegmentedControl } from '../../components/SegmentedControl';
import { acceptLoginEnter, XiaomiAccountLoginModal, XiaomiLoginQrPanel, XiaomiLoginCaptchaField } from '../../components/XiaomiAccountLoginModal';
import { mcbGet, mcbPost, MiCloudApiError } from './client';
import type { MiCloudAccountSummary } from './types';

type LoginTab = 'qr' | 'password' | 'import';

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
      return { flowId, status: 'expired', error: '扫码会话已失效，请刷新二维码。', account: null };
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

export type TwofaChannel = 'device_push' | 'device_code' | 'phone' | 'email';

export interface TwofaChannelOption {
  channel: TwofaChannel;
  label: string;
  maskedTarget?: string;
  devices?: string[];
}

export function twofaChannelShortLabel(channel: TwofaChannel): string {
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

// Keep the entered code only when the same login flow confirms that the
// previously sent channel is still available after a failed send.
export function preserveTwofaCodeAfterSelect(
  resp: Pick<PasswordStartResp, 'challengeSent' | 'channel' | 'sendError'>,
  sentChannel: TwofaChannel | null,
): boolean {
  return sentChannel !== null && resp.challengeSent === true && Boolean(resp.sendError) && resp.channel === sentChannel;
}

// Absolute deadline: inactive tabs may throttle timers. An absent/invalid
// hint must not disable sending, and it never disables entering a code.
export function twofaResendDeadline(seconds: number | undefined, now: number): number {
  return seconds !== undefined && Number.isInteger(seconds) && seconds > 0 && seconds <= 86400
    ? now + seconds * 1000 : 0;
}

export interface AccountLoginModalProps {
  isOpen: boolean;
  reloginAccount: MiCloudAccountSummary | null;
  onClose: () => void;
  onSuccess: (account: MiCloudAccountSummary) => void;
}

export function AccountLoginModal({
  isOpen,
  reloginAccount,
  onClose,
  onSuccess,
}: AccountLoginModalProps) {
  const [tab, setTab] = useState<LoginTab>('qr');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [errorSeq, setErrorSeq] = useState(0);

  const showError = useCallback((msg: string) => {
    setError(msg);
    setErrorSeq((s) => s + 1);
  }, []);

  // QR state
  const [qrFlowId, setQrFlowId] = useState('');
  const [qrDataUrl, setQrDataUrl] = useState('');
  const [qrStatus, setQrStatus] = useState<string>('');
  const cancelQrPollRef = useRef<(() => void) | null>(null);
  const activeFlowRef = useRef<string>('');
  const qrReqSeqRef = useRef(0);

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
  const [focusSeq, setFocusSeq] = useState(0);

  const requestFocus = useCallback((target: 'captcha' | 'twofa-enter' | 'twofa-sent') => {
    pendingFocusRef.current = target;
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
    stopQrPolling(true);
    credentialRequests.current.cancel();
    setError('');
    setBusy(false);
    setQrFlowId('');
    setQrDataUrl('');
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
        ? (twofaStackRef.current?.querySelector<HTMLElement>('[role="tablist"] [tabindex="0"]') ?? null)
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
    pendingFocusRef.current = null;
    focusTarget.focus({ preventScroll: true });
  }, [isOpen, focusSeq, busy, tab, pwFlowId, captchaUrl, twofaChannel, twofaSent, twofaOptions.length, waitSec]);

  const startQr = useCallback(async () => {
    stopQrPolling(true);
    const seq = qrReqSeqRef.current;
    setError('');
    setBusy(true);
    setQrStatus('loading');
    try {
      const resp = await mcbPost<QrStartResp>('accounts/login-qr/start', {
        reloginAccountId: reloginAccount?.accountId,
      });
      if (qrReqSeqRef.current !== seq) {
        void mcbPost('accounts/login-qr/cancel', { flowId: resp.flowId }).catch(() => {});
        return;
      }
      setQrFlowId(resp.flowId);
      activeFlowRef.current = resp.flowId;
      setQrDataUrl(resp.qrDataUrl || '');
      setQrStatus('waiting');
      cancelQrPollRef.current = startLoginStatusPolling((signal) => pollQrLoginStatus(resp.flowId, mcbGet, signal), (st) => {
        if (activeFlowRef.current !== resp.flowId || qrReqSeqRef.current !== seq) return;
        setQrStatus(st.status);
        if (st.status === 'completed' && st.account) {
          stopQrPolling(false);
          onSuccess(st.account);
        } else if (st.status === 'expired' || st.status === 'error' || st.status === 'cancelled') {
          stopQrPolling(false);
          showError(st.error || '扫码登录未完成，请刷新二维码。');
        }
      });
    } catch (e) {
      if (qrReqSeqRef.current !== seq) return;
      setQrStatus('error');
      showError(e instanceof Error ? e.message : '获取二维码失败');
    } finally {
      if (qrReqSeqRef.current === seq) {
        setBusy(false);
      }
    }
  }, [onSuccess, reloginAccount?.accountId, showError, stopQrPolling]);

  useEffect(() => {
    if (isOpen && tab === 'qr' && !qrFlowId && !qrStatus) {
      void startQr();
    }
  }, [isOpen, tab, qrFlowId, qrStatus, startQr]);

  const handleTabChange = (next: string) => {
    const nextTab = next as LoginTab;
    if (nextTab === tab) return;
    credentialRequests.current.cancel();
    setBusy(false);
    if (tab === 'password') clearPasswordChallenge();
    if (nextTab !== 'qr') {
      stopQrPolling(true);
      setQrFlowId('');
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
          requestFocus('captcha');
        }
      } else if (resp.status === 'twofa_required' && resp.flowId) {
        applyTwofaResp(resp);
        requestFocus('twofa-enter');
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
        requestFocus('twofa-sent');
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
      requestFocus('captcha');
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
  const actions = (
    tab === 'qr' ? (
      <button
        type="button"
        className="hg-btn hg-btn-primary"
        onClick={() => void startQr()}
        disabled={busy}
        data-testid="mcb-qr-refresh-btn"
      >
        刷新二维码
      </button>
    ) : tab === 'password' ? (
      twofaChannel && !twofaSent ? (
        <button
          ref={twofaSendBtnRef}
          type="button"
          className="hg-btn hg-btn-primary"
          onClick={() => void handleTwofaSelect(twofaChannel)}
          disabled={busy}
          data-testid="mcb-2fa-send-btn"
        >
          {twofaChannel === 'device_push'
            ? (busy ? '推送中…' : '推送登录确认')
            : (busy ? '发送中…' : '发送验证码')}
        </button>
      ) : twofaChannel === 'device_push' ? (
        <button
          ref={twofaResendBtnRef}
          type="button"
          className="hg-btn hg-btn-primary"
          onClick={() => void handleTwofaSelect('device_push')}
          disabled={busy || waitSec > 0}
          data-testid="mcb-2fa-resend-btn"
        >
          {waitSec > 0 ? `${waitSec} 秒后可重推` : busy ? '推送中…' : '重新推送'}
        </button>
      ) : twofaChannel ? (
        <button
          type="button"
          className="hg-btn hg-btn-primary"
          onClick={() => void handleTwofaVerify()}
          disabled={twofaSubmitDisabled}
          data-testid="mcb-2fa-submit-btn"
        >
          {busy ? '验证中…' : '提交验证码'}
        </button>
      ) : (
        <button
          type="button"
          className="hg-btn hg-btn-primary"
          onClick={() => void handlePasswordSubmit()}
          disabled={passwordSubmitDisabled}
          data-testid="mcb-pw-submit-btn"
        >
          {captchaRefreshing ? '刷新中…' : busy ? '登录中…' : '登录'}
        </button>
      )
    ) : (
      <button
        type="button"
        className="hg-btn hg-btn-primary"
        onClick={() => void handleImportSubmit()}
        disabled={busy || (!curlText.trim() && (!manualUid.trim() || !manualPassToken.trim()))}
        data-testid="mcb-import-submit-btn"
      >
        {busy ? '校验并保存…' : '验证并导入'}
      </button>
    )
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
      tabs={[
        { id: 'qr', label: '扫码登录' },
        { id: 'password', label: '账号密码' },
        { id: 'import', label: '导入登录凭据' },
      ]}
      tab={tab}
      onTabChange={handleTabChange}
      actions={actions}
    >
      {tab === 'qr' ? (
        <XiaomiLoginQrPanel
          image={visibleQrImage}
          placeholder={qrStatus === 'loading' ? '正在获取登录二维码…' : '暂未获取到二维码'}
          statusMessage={({
            waiting: '请使用小米手机「扫一扫」或「设置 → 小米账号」扫码确认',
            scanned: '已扫码，请在手机上点击「确认登录」',
            expired: '二维码已过期，请点击下方「刷新二维码」',
            error: '未能完成扫码登录，请刷新二维码或改用其他方式',
            loading: '正在连接小米登录服务…',
          } as Record<string, string>)[qrStatus] ?? ''}
        />
      ) : null}

      {tab === 'password' ? (
        twofaChannel ? (
          <div ref={twofaStackRef} className="mcb-form-stack">
            {twofaOptions.length > 1 ? (
              <SegmentedControl
                options={twofaOptions.map((opt) => ({
                  id: opt.channel,
                  label: twofaChannelShortLabel(opt.channel),
                }))}
                value={twofaChannel}
                onChange={(next) => {
                  if (busy || next === twofaChannel) return;
                  const chosen = twofaOptions.find((opt) => opt.channel === next);
                  if (!chosen) return;
                  // Browsing another method does not replace a server challenge.
                  // Retain the current channel's code until a send changes it.
                  displayTwofaOption(chosen);
                  setNow(Date.now());
                  setError('');
                }}
                ariaLabel="安全验证方式"
              />
            ) : null}
            {!twofaSent ? (
              <p className="hg-modal-info-box">
                {twofaChannel === 'device_push'
                  ? `点击下方「推送登录确认」后，将向您其他已登录的小米设备${twofaDevices.length > 0 ? `（${twofaDevices.join('、')}）` : ''}弹出登录确认请求。`
                  : twofaChannel === 'device_code'
                    ? `点击下方「发送验证码」后，将向您其他已登录的小米设备${twofaDevices.length > 0 ? `（${twofaDevices.join('、')}）` : ''}推送 6 位验证码。`
                    : `点击下方「发送验证码」后，将向已绑定${twofaChannel === 'phone' ? '手机' : '邮箱'}（${twofaTarget || '已绑定目标'}）发送二次验证码。`}
              </p>
            ) : twofaChannel === 'device_push' ? (
              <>
                <p className="hg-modal-info-box">
                  该账号已开启安全验证，已向您其他已登录小米账号的设备
                  {twofaDevices.length > 0 ? `（${twofaDevices.join('、')}）` : ''}
                  发送登录确认弹窗，请在设备上点击「允许」。
                </p>
                <p className="mcb-field-hint" role="status">
                  {twofaPushStatus === 'waiting' && '正在等待设备确认…确认后将继续登录。'}
                  {twofaPushStatus === 'expired' && '等待确认已超时或失效，请点击下方「重新推送」或切换其他验证方式。'}
                  {twofaPushStatus === 'error' && '未能完成设备推送或确认，请点击「重新推送」或切换其他验证方式。'}
                  {!twofaPushStatus && '如未收到弹窗，请点击下方「重新推送」或切换其他验证方式。'}
                </p>
              </>
            ) : (
              <>
                <p className="hg-modal-info-box">
                  {twofaChannel === 'device_code'
                    ? `该账号已开启安全验证，已向您其他已登录的小米设备${twofaDevices.length > 0 ? `（${twofaDevices.join('、')}）` : ''}推送 6 位验证码。`
                    : `该账号已开启安全验证，验证码已发送至${twofaChannel === 'phone' ? '手机' : '邮箱'}（${twofaTarget || '已绑定目标'}）。`}
                </p>
                <label className="mcb-field">
                  <span className="mcb-field-label">二次验证码</span>
                  <div className="mcb-twofa-code-row">
                    <input
                      ref={twofaInputRef}
                      type="text"
                      className="hg-input mcb-code-input mcb-grow"
                      value={twofaCode}
                      onChange={(e) => setTwofaCode(e.target.value)}
                      onKeyDown={handleCredentialKeyDown}
                      disabled={busy}
                      placeholder="请输入验证码"
                      autoComplete="one-time-code"
                      data-testid="mcb-2fa-input"
                    />
                    <button
                      type="button"
                      className="hg-btn"
                      onClick={() => void handleTwofaSelect(twofaChannel)}
                      disabled={busy || waitSec > 0}
                      data-testid="mcb-2fa-resend-btn"
                    >
                      {waitSec > 0 ? `${waitSec} 秒后可重发` : '重新发送'}
                    </button>
                  </div>
                </label>
              </>
            )}
          </div>
        ) : (
          <div className="mcb-form-stack">
            <label className="mcb-field">
              <span className="mcb-field-label">小米账号</span>
              <input
                type="text"
                className="hg-input"
                value={accountInput}
                onChange={(e) => {
                  if (e.target.value !== accountInput && pwFlowId) {
                    clearPasswordChallenge();
                    setError('');
                  }
                  setAccountInput(e.target.value);
                }}
                onKeyDown={handleCredentialKeyDown}
                disabled={busy}
                placeholder="手机号 / 邮箱 / 小米 ID"
                autoComplete="username"
                data-testid="mcb-pw-account-input"
              />
            </label>
            <label className="mcb-field">
              <span className="mcb-field-label">密码</span>
              <input
                type="password"
                className="hg-input"
                value={passwordInput}
                onChange={(e) => {
                  if (e.target.value !== passwordInput && pwFlowId) {
                    clearPasswordChallenge();
                    setError('');
                  }
                  setPasswordInput(e.target.value);
                }}
                onKeyDown={handleCredentialKeyDown}
                disabled={busy}
                placeholder="输入小米账号密码"
                autoComplete="current-password"
                data-testid="mcb-pw-password-input"
              />
            </label>
            {pwFlowId ? (
              <XiaomiLoginCaptchaField
                image={captchaUrl}
                code={captchaCode}
                busy={busy}
                refreshing={captchaRefreshing}
                onRefresh={() => void handleCaptchaRefresh()}
                onCodeChange={setCaptchaCode}
                onKeyDown={handleCredentialKeyDown}
                refreshTestId="mcb-captcha-refresh-btn"
                inputTestId="mcb-captcha-input"
                inputRef={captchaInputRef}
              />
            ) : null}
            <p className="mcb-field-hint">
              密码仅用于向小米官方接口计算哈希并换取会话令牌，NAS 不会保存明文密码。
            </p>
          </div>
        )
      ) : null}

      {tab === 'import' ? (
        <div className="mcb-form-stack">
          <label className="mcb-field">
            <span className="mcb-field-label">粘贴 DevTools cURL（可选，推荐）</span>
            <HyperGlassTextarea
              rows={4}
              variant="code"
              value={curlText}
              onChange={(e) => setCurlText(e.target.value)}
              placeholder="在浏览器登录 i.mi.com 后，复制任意请求的 cURL (bash/cmd/PowerShell) 粘贴到这里"
              data-testid="mcb-import-curl-input"
            />
          </label>
          <p className="mcb-field-hint">或手动填写 userId 与 passToken（兼容只导出部分 Cookie 的场景）：</p>
          <div className="mcb-field-row">
            <label className="mcb-field mcb-grow">
              <span className="mcb-field-label">userId</span>
              <input
                type="text"
                className="hg-input"
                value={manualUid}
                onChange={(e) => setManualUid(e.target.value)}
                placeholder="数字 ID"
              />
            </label>
            <label className="mcb-field mcb-grow">
              <span className="mcb-field-label">deviceId（可选）</span>
              <input
                type="text"
                className="hg-input"
                value={manualDeviceId}
                onChange={(e) => setManualDeviceId(e.target.value)}
                placeholder="留空自动生成"
              />
            </label>
          </div>
          <label className="mcb-field">
            <span className="mcb-field-label">passToken</span>
            <input
              type="password"
              className="hg-input"
              value={manualPassToken}
              onChange={(e) => setManualPassToken(e.target.value)}
              placeholder="粘贴 passToken"
            />
          </label>
        </div>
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
  const codeInputRef = useRef<HTMLInputElement | null>(null);
  const pendingFocusCodeRef = useRef(false);
  const [focusSeq, setFocusSeq] = useState(0);

  const showError = useCallback((msg: string) => {
    setError(msg);
    setErrorSeq((s) => s + 1);
  }, []);

  useEffect(() => {
    pendingFocusCodeRef.current = false;
    setCode('');
    setPushed(false);
    setError('');
    setBusy(false);
  }, [account?.accountId]);

  useLayoutEffect(() => {
    if (!account || busy || !pendingFocusCodeRef.current) {
      return;
    }
    const inputEl = codeInputRef.current;
    if (inputEl && inputEl.isConnected && !inputEl.disabled) {
      pendingFocusCodeRef.current = false;
      inputEl.focus({ preventScroll: true });
    }
  }, [account, busy, focusSeq]);

  const handlePush = async () => {
    if (!account) return;
    setError('');
    setBusy(true);
    try {
      await mcbPost('accounts/e2ee/push', { accountId: account.accountId });
      setPushed(true);
      pendingFocusCodeRef.current = true;
      setFocusSeq((s) => s + 1);
    } catch (e) {
      showError(e instanceof Error ? e.message : '推送验证码失败，请重试');
    } finally {
      setBusy(false);
    }
  };

  const handleUnlock = async () => {
    if (!account) return;
    setError('');
    setBusy(true);
    try {
      const resp = await mcbPost<{ account: MiCloudAccountSummary }>('accounts/e2ee/unlock', {
        accountId: account.accountId,
        code: code.trim(),
      });
      onUnlocked(resp.account);
    } catch (e) {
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
              disabled={busy || !/^\d{6}$/.test(code.trim())}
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
            onChange={(e) => setCode(e.target.value.replace(/\D/g, '').slice(0, 6))}
            placeholder="000000"
            data-testid="mcb-e2ee-code-input"
          />
        </label>
      </div>
    </HyperGlassModal>
  );
}
