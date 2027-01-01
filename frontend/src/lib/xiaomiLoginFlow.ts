import { useCallback, useEffect, useRef, useState } from 'react';
import type { KeyboardEvent } from 'react';
import {
  acceptLoginEnter,
  preserveTwofaCodeAfterSelect,
  twofaResendDeadline,
  type XiaomiTwofaChannel,
  type XiaomiTwofaChannelOption,
} from '../components/XiaomiAccountLoginModal';

export interface XiaomiLoginApiErrorLike {
  code: string | null;
  status: number;
}

export function isXiaomiLoginApiError(error: unknown): error is Error & XiaomiLoginApiErrorLike {
  if (!(error instanceof Error) || !('code' in error) || !('status' in error)) {
    return false;
  }
  const candidate = error as { code: unknown; status: unknown };
  return (typeof candidate.code === 'string' || candidate.code === null)
    && typeof candidate.status === 'number';
}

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

export interface PasswordStartResp<TAccount = unknown> {
  status: 'completed' | 'captcha_required' | 'twofa_required';
  flowId?: string;
  captchaDataUrl?: string;
  channel?: XiaomiTwofaChannel;
  maskedTarget?: string;
  devices?: string[];
  challengeSent?: boolean;
  resendCooldownSec?: number;
  availableChannels?: XiaomiTwofaChannelOption[];
  sendError?: string;
  account?: TAccount;
}

export interface TwofaStatusResp<TAccount = unknown> {
  flowId: string;
  channel: XiaomiTwofaChannel | null;
  status: 'idle' | 'waiting' | 'completed' | 'expired' | 'error' | 'cancelled' | 'twofa_required';
  challenge?: PasswordStartResp<TAccount>;
  terminal?: boolean;
  error: string | null;
  account: TAccount | null;
}

// A browser-side timeout or malformed response cannot tell us whether the
// backend consumed the challenge. Never resubmit the previous image or ticket.
export function passwordAttemptRecovery(
  error: unknown,
  stage: 'captcha' | 'twofa',
): 'keep' | 'restart' | 'refresh' | 'check-account' {
  if (isXiaomiLoginApiError(error) && error.status > 0 && error.code !== null) {
    return ['LOGIN_FLOW_BUSY', 'LOGIN_INVALID_CODE', 'LOGIN_2FA_WRONG'].includes(error.code)
      ? 'keep' : 'restart';
  }
  return stage === 'captcha' ? 'refresh' : 'check-account';
}

export async function pollTwofaPushStatus<TAccount = unknown>(
  flowId: string,
  endpoint: string,
  get: (path: string, signal?: AbortSignal) => Promise<TwofaStatusResp<TAccount>>,
  signal?: AbortSignal,
): Promise<TwofaStatusResp<TAccount> | null> {
  try {
    return await get(`${endpoint}?flowId=${encodeURIComponent(flowId)}`, signal);
  } catch (error) {
    if (isXiaomiLoginApiError(error) && error.code === 'LOGIN_FLOW_NOT_FOUND') {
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
export function startSerialPolling<T>(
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

export interface XiaomiCredentialLoginEndpoints {
  passwordStart: string;
  passwordCancel: string;
  captchaRefresh: string;
  twofaSelect: string;
  twofaStatus: string;
  twofaVerify: string;
  importCredentials: string;
}

export interface XiaomiCredentialRecoveryMessages {
  refresh: string;
  checkAccount: string;
}

const DEFAULT_RECOVERY_MESSAGES: XiaomiCredentialRecoveryMessages = {
  refresh: '（验证码状态未知，请先刷新验证码再继续；也可关闭窗口查看账号是否已登录。）',
  checkAccount: '（登录结果未知，请先关闭窗口查看账号列表，确认未登录后再登录。）',
};

export type XiaomiCredentialFocusTarget = 'captcha' | 'twofa-enter' | 'twofa-sent';

export interface UseXiaomiCredentialLoginOptions<TAccount> {
  isOpen: boolean;
  endpoints: XiaomiCredentialLoginEndpoints;
  get: <T>(path: string, signal: AbortSignal) => Promise<T>;
  post: <T>(path: string, body?: unknown, signal?: AbortSignal) => Promise<T>;
  reloginAccountId?: string;
  onSuccess: (account: TAccount) => void;
  onError: (message: string) => void;
  onClearError: () => void;
  busy?: boolean;
  onBusyChange?: (busy: boolean) => void;
  /** Whether binding POST requests (passwordStart, twofaVerify, importCredentials) forward AbortSignal. Defaults to true. */
  abortBindingRequests?: boolean;
  /** Called when a request ends in an uncertain state and the caller may need to refresh accounts on close. */
  onUncertainOutcome?: () => void;
  /** Called when a non-aborted binding request settles after the local request gate was cancelled. */
  onSettledAfterCancel?: () => void;
  recoveryMessages?: Partial<XiaomiCredentialRecoveryMessages>;
  /** Optional getter to capture the active element before an async login step begins. */
  getFocusOrigin?: () => HTMLElement | null;
  /** Optional callback to hand off focus after a captcha or 2FA step transition. */
  onFocusRequest?: (target: XiaomiCredentialFocusTarget, origin: HTMLElement | null) => void;
}

export function useXiaomiCredentialLogin<TAccount>(options: UseXiaomiCredentialLoginOptions<TAccount>) {
  const optionsRef = useRef(options);
  optionsRef.current = options;

  const [internalBusy, setInternalBusy] = useState(false);
  const busy = options.busy !== undefined ? options.busy : internalBusy;

  const setBusyState = useCallback((next: boolean) => {
    if (optionsRef.current.onBusyChange) {
      optionsRef.current.onBusyChange(next);
    } else {
      setInternalBusy(next);
    }
  }, []);

  // Password / captcha / 2FA state
  const [accountInput, setAccountInput] = useState('');
  const [passwordInput, setPasswordInput] = useState('');
  const [captchaUrl, setCaptchaUrl] = useState('');
  const [captchaCode, setCaptchaCode] = useState('');
  const [captchaRefreshing, setCaptchaRefreshing] = useState(false);
  const credentialRequests = useRef(new LoginRequestGate());
  const [pwFlowId, setPwFlowId] = useState('');
  const pwFlowRef = useRef('');
  const [twofaChannel, setTwofaChannel] = useState<XiaomiTwofaChannel | null>(null);
  const [twofaTarget, setTwofaTarget] = useState('');
  const [twofaDevices, setTwofaDevices] = useState<string[]>([]);
  const [twofaOptions, setTwofaOptions] = useState<XiaomiTwofaChannelOption[]>([]);
  const [sentChannel, setSentChannel] = useState<XiaomiTwofaChannel | null>(null);
  const twofaSent = twofaChannel !== null && twofaChannel === sentChannel;
  const [resendDeadline, setResendDeadline] = useState(0);
  const [now, setNow] = useState(Date.now);
  const waitSec = twofaSent ? Math.max(0, Math.ceil((resendDeadline - now) / 1000)) : 0;
  const [twofaPushStatus, setTwofaPushStatus] = useState('');
  const [twofaCode, setTwofaCode] = useState('');
  const cancelPushPollRef = useRef<(() => void) | null>(null);

  // Import state
  const [curlText, setCurlText] = useState('');
  const [manualUid, setManualUid] = useState('');
  const [manualPassToken, setManualPassToken] = useState('');
  const [manualDeviceId, setManualDeviceId] = useState('');

  useEffect(() => {
    if (!resendDeadline || !options.isOpen) return;
    const tick = () => {
      const current = Date.now();
      setNow(current);
      if (current >= resendDeadline) window.clearInterval(timer);
    };
    const timer = window.setInterval(tick, 1000);
    tick();
    return () => window.clearInterval(timer);
  }, [resendDeadline, options.isOpen]);

  const stopPushPolling = useCallback(() => {
    cancelPushPollRef.current?.();
    cancelPushPollRef.current = null;
  }, []);

  const cancelPasswordFlowRemote = useCallback(() => {
    const fid = pwFlowRef.current;
    pwFlowRef.current = '';
    if (fid) {
      void optionsRef.current.post(optionsRef.current.endpoints.passwordCancel, { flowId: fid }).catch(() => {});
    }
  }, []);

  const cancelRequests = useCallback((clearBusy = false) => {
    credentialRequests.current.cancel();
    if (clearBusy) setBusyState(false);
  }, [setBusyState]);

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

  const resetForms = useCallback(() => {
    credentialRequests.current.cancel();
    setBusyState(false);
    optionsRef.current.onClearError();
    setAccountInput('');
    setPasswordInput('');
    clearPasswordChallenge(true);
    setCurlText('');
    setManualUid('');
    setManualPassToken('');
    setManualDeviceId('');
  }, [clearPasswordChallenge, setBusyState]);

  const completeFlow = useCallback(() => {
    stopPushPolling();
    pwFlowRef.current = '';
    setBusyState(false);
    optionsRef.current.onClearError();
    clearPasswordChallenge(false);
    setAccountInput('');
    setPasswordInput('');
    setCurlText('');
    setManualUid('');
    setManualPassToken('');
    setManualDeviceId('');
  }, [stopPushPolling, clearPasswordChallenge, setBusyState]);

  const showChallenge = useCallback((resp: PasswordStartResp<TAccount>, preserveCode = false) => {
    if (!resp.flowId) return;
    const nextChannel: XiaomiTwofaChannel = resp.channel || 'phone';
    const sent = resp.challengeSent === true || (resp.challengeSent === undefined && !resp.sendError);
    optionsRef.current.onClearError();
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
    cancelPushPollRef.current = startSerialPolling(
      (signal) => pollTwofaPushStatus<TAccount>(
        flowId,
        optionsRef.current.endpoints.twofaStatus,
        (path, sig) => optionsRef.current.get<TwofaStatusResp<TAccount>>(path, sig ?? signal),
        signal,
      ),
      (st) => {
        if (pwFlowRef.current !== flowId) return;
        if (st.status === 'completed' && st.account) {
          stopPushPolling();
          pwFlowRef.current = '';
          optionsRef.current.onSuccess(st.account);
        } else if (st.status === 'twofa_required' && st.challenge?.flowId === flowId && st.challenge.challengeSent === false) {
          stopPushPolling();
          showChallenge(st.challenge);
          if (st.challenge.sendError) optionsRef.current.onError(st.challenge.sendError);
        } else if (st.terminal || st.status === 'twofa_required') {
          clearPasswordChallenge(!st.terminal);
          optionsRef.current.onError(st.error || '验证响应不完整，请重新登录。');
        } else if (st.status === 'expired' || st.status === 'error' || st.status === 'cancelled') {
          stopPushPolling();
          setTwofaPushStatus(st.status);
          optionsRef.current.onError(st.error || '设备确认未完成，请点击「重新推送」或切换其他验证方式。');
        } else {
          setTwofaPushStatus(st.status);
        }
      },
    );
  }, [showChallenge, clearPasswordChallenge, stopPushPolling]);

  const applyTwofaResp = (resp: PasswordStartResp<TAccount>, preserveCode = false) => {
    stopPushPolling();
    showChallenge(resp, preserveCode);
    if (resp.sendError) optionsRef.current.onError(resp.sendError);
    else if (resp.flowId && resp.channel === 'device_push' && resp.challengeSent !== false) {
      startPushPolling(resp.flowId);
    }
  };

  const handlePasswordError = (error: unknown, fallback: string, submitted?: 'captcha' | 'twofa'): boolean => {
    let message = error instanceof Error ? error.message : fallback;
    if (isXiaomiLoginApiError(error) && error.code === 'LOGIN_FLOW_NOT_FOUND') {
      clearPasswordChallenge(false);
      optionsRef.current.onError(message);
      return true;
    }
    const refreshMsg = optionsRef.current.recoveryMessages?.refresh ?? DEFAULT_RECOVERY_MESSAGES.refresh;
    const checkAccountMsg = optionsRef.current.recoveryMessages?.checkAccount ?? DEFAULT_RECOVERY_MESSAGES.checkAccount;
    if (submitted) {
      const recovery = passwordAttemptRecovery(error, submitted);
      if (recovery === 'restart' || recovery === 'check-account') {
        clearPasswordChallenge(false);
      } else if (recovery === 'refresh') {
        setCaptchaUrl('');
        setCaptchaCode('');
      }
      if (recovery === 'refresh') {
        optionsRef.current.onUncertainOutcome?.();
        message += refreshMsg;
      } else if (recovery === 'check-account') {
        optionsRef.current.onUncertainOutcome?.();
        message += checkAccountMsg;
      }
    } else if (!(isXiaomiLoginApiError(error) && error.status > 0 && error.code !== null)) {
      optionsRef.current.onUncertainOutcome?.();
    }
    optionsRef.current.onError(message);
    return false;
  };

  const finishBindingRequest = (request: AbortController, settledWhileActive: boolean) => {
    if (credentialRequests.current.finish(request)) setBusyState(false);
    else if (!settledWhileActive) optionsRef.current.onSettledAfterCancel?.();
  };

  const handlePasswordSubmit = async () => {
    if (!accountInput.trim() || !passwordInput || (pwFlowId && (!captchaUrl || !captchaCode.trim()))) return;
    const request = credentialRequests.current.begin();
    if (!request) return;
    const originEl = optionsRef.current.getFocusOrigin?.() ?? null;
    optionsRef.current.onClearError();
    setBusyState(true);
    let settledWhileActive = false;
    try {
      const abortBinding = optionsRef.current.abortBindingRequests !== false;
      const payload: Record<string, unknown> = {
        account: accountInput.trim(),
        password: passwordInput,
        captchaCode: captchaCode.trim(),
        flowId: pwFlowId || undefined,
      };
      if (optionsRef.current.reloginAccountId !== undefined) {
        payload.reloginAccountId = optionsRef.current.reloginAccountId;
      }
      const resp = await optionsRef.current.post<PasswordStartResp<TAccount>>(
        optionsRef.current.endpoints.passwordStart,
        payload,
        abortBinding ? request.signal : undefined,
      );
      if (!credentialRequests.current.isCurrent(request)) return;
      settledWhileActive = true;
      if (resp.status === 'completed' && resp.account) {
        stopPushPolling();
        pwFlowRef.current = '';
        optionsRef.current.onSuccess(resp.account);
      } else if (resp.status === 'captcha_required' && resp.flowId) {
        pwFlowRef.current = resp.flowId;
        setPwFlowId(resp.flowId);
        setCaptchaUrl(resp.captchaDataUrl || '');
        setCaptchaCode('');
        if (resp.captchaDataUrl) {
          optionsRef.current.onFocusRequest?.('captcha', originEl);
        }
      } else if (resp.status === 'twofa_required' && resp.flowId) {
        applyTwofaResp(resp);
        optionsRef.current.onFocusRequest?.('twofa-enter', originEl);
      } else {
        optionsRef.current.onUncertainOutcome?.();
        clearPasswordChallenge();
        optionsRef.current.onError('登录验证响应不完整，请重新点击「登录」。');
      }
    } catch (e) {
      if (!credentialRequests.current.isCurrent(request)) return;
      settledWhileActive = true;
      handlePasswordError(e, '登录失败，请检查账号和密码', pwFlowId ? 'captcha' : undefined);
    } finally {
      finishBindingRequest(request, settledWhileActive);
    }
  };

  const displayTwofaOption = (option: XiaomiTwofaChannelOption) => {
    setTwofaChannel(option.channel);
    setTwofaTarget(option.maskedTarget || '');
    setTwofaDevices(Array.isArray(option.devices) ? option.devices : []);
  };

  const handleTwofaSelect = async (channel: XiaomiTwofaChannel) => {
    if (!pwFlowId || (channel === sentChannel && resendDeadline > Date.now())) return;
    const request = credentialRequests.current.begin();
    if (!request) return;
    const originEl = optionsRef.current.getFocusOrigin?.() ?? null;
    stopPushPolling();
    optionsRef.current.onClearError();
    setBusyState(true);
    try {
      const resp = await optionsRef.current.post<PasswordStartResp<TAccount>>(
        optionsRef.current.endpoints.twofaSelect,
        {
          flowId: pwFlowId,
          channel,
        },
        request.signal,
      );
      if (!credentialRequests.current.isCurrent(request)) return;
      if (resp.status === 'twofa_required' && resp.flowId === pwFlowId) {
        // A rejected send may restore the previously confirmed channel even
        // when the user asked to switch. Trust the returned channel, not the request.
        applyTwofaResp(resp, preserveTwofaCodeAfterSelect(resp, sentChannel));
        optionsRef.current.onFocusRequest?.('twofa-sent', originEl);
      } else {
        clearPasswordChallenge();
        optionsRef.current.onError('切换验证方式响应不完整，请重新提交账号密码登录。');
      }
    } catch (e) {
      if (!credentialRequests.current.isCurrent(request)) return;
      if (isXiaomiLoginApiError(e) && e.code === 'LOGIN_FLOW_NOT_FOUND') {
        clearPasswordChallenge(false);
      } else if (isXiaomiLoginApiError(e) && (e.code === 'LOGIN_FLOW_BUSY'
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
      optionsRef.current.onError(e instanceof Error ? e.message : '切换或发送验证码失败，请重试');
    } finally {
      if (credentialRequests.current.finish(request)) setBusyState(false);
    }
  };

  const handleCaptchaRefresh = async () => {
    if (!pwFlowId || twofaChannel) return;
    const request = credentialRequests.current.begin();
    if (!request) return;
    const originEl = optionsRef.current.getFocusOrigin?.() ?? null;
    optionsRef.current.onClearError();
    setBusyState(true);
    setCaptchaRefreshing(true);
    try {
      const resp = await optionsRef.current.post<{ flowId: string; captchaDataUrl: string }>(
        optionsRef.current.endpoints.captchaRefresh,
        { flowId: pwFlowId },
        request.signal,
      );
      if (!credentialRequests.current.isCurrent(request)) return;
      if (!resp.flowId || !resp.captchaDataUrl) {
        clearPasswordChallenge();
        optionsRef.current.onError('刷新验证码响应不完整，请重新点击「登录」。');
        return;
      }
      pwFlowRef.current = resp.flowId;
      setPwFlowId(resp.flowId);
      setCaptchaUrl(resp.captchaDataUrl);
      setCaptchaCode('');
      optionsRef.current.onFocusRequest?.('captcha', originEl);
    } catch (e) {
      if (!credentialRequests.current.isCurrent(request)) return;
      if (handlePasswordError(e, '验证码刷新失败，请重试')) return;
      // A transport failure could have arrived after the server changed the
      // challenge. Do not allow the old image/code to be submitted, but allow
      // another explicit refresh. A definite flow-busy response did not refresh.
      if (!(isXiaomiLoginApiError(e) && e.code === 'LOGIN_FLOW_BUSY')) {
        setCaptchaUrl('');
        setCaptchaCode('');
      }
    } finally {
      if (credentialRequests.current.finish(request)) {
        setBusyState(false);
        setCaptchaRefreshing(false);
      }
    }
  };

  const handleTwofaVerify = async () => {
    if (!pwFlowId || !twofaCode.trim()) return;
    const request = credentialRequests.current.begin();
    if (!request) return;
    optionsRef.current.onClearError();
    setBusyState(true);
    let settledWhileActive = false;
    try {
      const abortBinding = optionsRef.current.abortBindingRequests !== false;
      const resp = await optionsRef.current.post<PasswordStartResp<TAccount>>(
        optionsRef.current.endpoints.twofaVerify,
        {
          flowId: pwFlowId,
          code: twofaCode.trim(),
        },
        abortBinding ? request.signal : undefined,
      );
      if (!credentialRequests.current.isCurrent(request)) return;
      settledWhileActive = true;
      if (resp.status === 'twofa_required' && resp.flowId === pwFlowId) {
        applyTwofaResp(resp);
      } else if (resp.status === 'completed' && resp.account) {
        stopPushPolling();
        pwFlowRef.current = '';
        optionsRef.current.onSuccess(resp.account);
      } else {
        optionsRef.current.onUncertainOutcome?.();
        clearPasswordChallenge();
        optionsRef.current.onError('验证响应不完整，请查看账号列表后重新登录。');
      }
    } catch (e) {
      if (!credentialRequests.current.isCurrent(request)) return;
      settledWhileActive = true;
      handlePasswordError(e, '二次验证失败，请重试', 'twofa');
    } finally {
      finishBindingRequest(request, settledWhileActive);
    }
  };

  const handleImportSubmit = async () => {
    const request = credentialRequests.current.begin();
    if (!request) return;
    optionsRef.current.onClearError();
    setBusyState(true);
    let settledWhileActive = false;
    try {
      const abortBinding = optionsRef.current.abortBindingRequests !== false;
      const payload: Record<string, unknown> = {
        curlText: curlText.trim() || undefined,
        userId: manualUid.trim() || undefined,
        passToken: manualPassToken.trim() || undefined,
        deviceId: manualDeviceId.trim() || undefined,
      };
      if (optionsRef.current.reloginAccountId !== undefined) {
        payload.reloginAccountId = optionsRef.current.reloginAccountId;
      }
      const resp = await optionsRef.current.post<{ account: TAccount }>(
        optionsRef.current.endpoints.importCredentials,
        payload,
        abortBinding ? request.signal : undefined,
      );
      if (!credentialRequests.current.isCurrent(request)) return;
      settledWhileActive = true;
      stopPushPolling();
      pwFlowRef.current = '';
      optionsRef.current.onSuccess(resp.account);
    } catch (e) {
      if (!credentialRequests.current.isCurrent(request)) return;
      settledWhileActive = true;
      if (!(isXiaomiLoginApiError(e) && e.status > 0 && e.code !== null)) {
        optionsRef.current.onUncertainOutcome?.();
      }
      optionsRef.current.onError(e instanceof Error ? e.message : '导入凭据验证失败');
    } finally {
      finishBindingRequest(request, settledWhileActive);
    }
  };

  const passwordSubmitDisabled = busy || !accountInput.trim() || !passwordInput
    || Boolean(pwFlowId && (!captchaUrl || !captchaCode.trim()));
  const twofaSubmitDisabled = busy || !twofaCode.trim();
  const importSubmitDisabled = busy || (!curlText.trim() && (!manualUid.trim() || !manualPassToken.trim()));

  const handleCredentialKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    if (!acceptLoginEnter(e)) return;
    if (twofaChannel) {
      if (twofaSent && twofaChannel !== 'device_push' && !twofaSubmitDisabled) void handleTwofaVerify();
    } else if (!passwordSubmitDisabled) {
      void handlePasswordSubmit();
    }
  };

  const handleAccountChange = (value: string) => {
    if (value !== accountInput && pwFlowId) {
      clearPasswordChallenge();
      optionsRef.current.onClearError();
    }
    setAccountInput(value);
  };

  const handlePasswordChange = (value: string) => {
    if (value !== passwordInput && pwFlowId) {
      clearPasswordChallenge();
      optionsRef.current.onClearError();
    }
    setPasswordInput(value);
  };

  const handleTwofaOptionBrowse = (chosen: XiaomiTwofaChannelOption) => {
    displayTwofaOption(chosen);
    setNow(Date.now());
    optionsRef.current.onClearError();
  };

  return {
    busy,
    accountInput,
    passwordInput,
    captchaUrl,
    captchaCode,
    setCaptchaCode,
    captchaRefreshing,
    pwFlowId,
    twofaChannel,
    twofaTarget,
    twofaDevices,
    twofaOptions,
    twofaSent,
    twofaPushStatus,
    twofaCode,
    setTwofaCode,
    waitSec,
    curlText,
    setCurlText,
    manualUid,
    setManualUid,
    manualPassToken,
    setManualPassToken,
    manualDeviceId,
    setManualDeviceId,
    passwordSubmitDisabled,
    twofaSubmitDisabled,
    importSubmitDisabled,
    stopPushPolling,
    cancelPasswordFlowRemote,
    cancelRequests,
    clearPasswordChallenge,
    resetForms,
    completeFlow,
    handleAccountChange,
    handlePasswordChange,
    handleCaptchaRefresh,
    handlePasswordSubmit,
    handleTwofaOptionBrowse,
    handleTwofaSelect,
    handleTwofaVerify,
    handleImportSubmit,
    handleCredentialKeyDown,
  };
}
