import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type { KeyboardEvent } from 'react';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import { useToast } from '../../components/NotificationCenterProvider';
import {
  acceptLoginEnter,
  closeReservedXiaomiAuthPopup,
  getXiaomiQrPresentation,
  isQrBackedXiaomiLoginTab,
  navigateReservedXiaomiAuthPopup,
  openXiaomiAuthPopup as sharedOpenXiaomiAuthPopup,
  openXiaomiAuthTab,
  preserveTwofaCodeAfterSelect,
  reserveXiaomiAuthPopup,
  twofaResendDeadline,
  XIAOMI_AUTH_URL_RE,
  XIAOMI_LOGIN_TABS,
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
import { encodeQrMatrix } from '../../lib/qrSvg';
import { post, read, SongloftApiError, useRead } from './client';
import { BindingAttempt } from './bindingAttempt';

interface Login { accountId: string; loginUrl: string; qrUrl: string }

type LoginTab = XiaomiLoginTab;
type TwofaChannel = XiaomiTwofaChannel;
type TwofaChannelOption = XiaomiTwofaChannelOption;

export function getSongloftLoginTabs(_channel?: FrontendHostChannel): Array<{ id: LoginTab; label: string }> {
  return [...XIAOMI_LOGIN_TABS];
}

export function getRedirectStatusMessage(qrBusy: boolean, progress: string): string {
  return qrBusy ? '正在获取授权链接…' : progress;
}

export const openXiaomiAuthPopup = sharedOpenXiaomiAuthPopup;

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
  account?: { id: string; name: string; loggedIn: boolean };
}

interface TwofaStatusResp {
  flowId: string;
  channel: TwofaChannel | null;
  status: 'idle' | 'waiting' | 'completed' | 'expired' | 'error' | 'cancelled' | 'twofa_required';
  challenge?: PasswordStartResp;
  terminal?: boolean;
  error: string | null;
  account: { id: string; name: string; loggedIn: boolean } | null;
}

class CredentialRequestGate {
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

function passwordAttemptRecovery(
  error: unknown,
  stage: 'captcha' | 'twofa',
): 'keep' | 'restart' | 'refresh' | 'check-account' {
  if (error instanceof SongloftApiError && error.status > 0 && error.code !== null) {
    return ['LOGIN_FLOW_BUSY', 'LOGIN_INVALID_CODE', 'LOGIN_2FA_WRONG'].includes(error.code)
      ? 'keep' : 'restart';
  }
  return stage === 'captcha' ? 'refresh' : 'check-account';
}

async function pollTwofaPushStatus(flowId: string, signal: AbortSignal): Promise<TwofaStatusResp | null> {
  try {
    return await read<TwofaStatusResp>(`auth/password/twofa-status?flowId=${encodeURIComponent(flowId)}`, signal);
  } catch (error) {
    if (error instanceof SongloftApiError && error.code === 'LOGIN_FLOW_NOT_FOUND') {
      return {
        flowId,
        channel: 'device_push',
        status: 'expired',
        terminal: true,
        error: '验证会话已过期，请重新提交账号密码登录。',
        account: null,
      };
    }
    return null;
  }
}

function startSerialPolling<T>(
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

export function SongloftLoginCode({
  login,
  onInvalid,
  qrStatus = 'waiting',
}: {
  login: Login;
  onInvalid: () => void;
  qrStatus?: string;
}) {
  const [imageFailed, setImageFailed] = useState(false);
  const image = login.qrUrl && !imageFailed;
  const link = login.loginUrl;
  const matrix = useMemo(() => !image && link ? encodeQrMatrix(link) : null, [image, link]);
  const view = getXiaomiQrPresentation(qrStatus, '已确认，正在获取音箱服务授权…');

  return (
    <XiaomiLoginQrPanel
      image={image ? login.qrUrl : ''}
      imageAlt="小米账号登录二维码"
      onImageError={() => link ? setImageFailed(true) : onInvalid()}
      fallback={matrix ? (
        <svg className="xiaomi-login-qr-img" viewBox={`-4 -4 ${matrix.length + 8} ${matrix.length + 8}`}
          aria-label="小米账号登录二维码" role="img" shapeRendering="crispEdges">
          <path fill="#111" d={matrix.flatMap((row, y) => row.map((on, x) => on ? `M${x} ${y}h1v1h-1z` : '')).join('')} />
        </svg>
      ) : null}
      placeholder={view.placeholder}
      statusBadge={view.badge}
      statusMessage={view.hint}
    />
  );
}

export function SongloftAccounts({
  revision, onRefresh, hostChannel,
}: { revision: number; onRefresh: () => void; hostChannel?: FrontendHostChannel }) {
  const { data, error: readError } = useRead<{ accounts: { id: string; name: string; loggedIn: boolean }[] }>('accounts', revision);
  const channel = useMemo(() => hostChannel ?? detectFrontendHostChannel(), [hostChannel]);
  const toast = useToast();
  const [modalOpen, setModalOpen] = useState(false);
  const [logoutTarget, setLogoutTarget] = useState<{ id: string; name: string } | null>(null);
  const [logoutBusy, setLogoutBusy] = useState(false);
  const [logoutError, setLogoutError] = useState('');
  const [tab, setTab] = useState<LoginTab>('qr');
  const [login, setLogin] = useState<Login | null>(null);
  const [qrStatus, setQrStatus] = useState<string>('');
  const attemptRef = useRef<BindingAttempt | null>(null);
  const reservedPopupRef = useRef<PopupWindowHandle | null>(null);
  const qrRequestSeqRef = useRef(0);
  const noticeEpochRef = useRef(0);
  const needsRefreshOnCloseRef = useRef(false);
  const [qrBusy, setQrBusy] = useState(false);
  const [qrError, setQrError] = useState('');
  const [cancelling, setCancelling] = useState(false);
  const [progress, setProgress] = useState('');
  const [pollError, setPollError] = useState('');
  const [errorSequence, setErrorSequence] = useState(0);

  // Password / captcha / 2FA state
  const [credBusy, setCredBusy] = useState(false);
  const [credError, setCredError] = useState('');
  const [accountInput, setAccountInput] = useState('');
  const [passwordInput, setPasswordInput] = useState('');
  const [captchaUrl, setCaptchaUrl] = useState('');
  const [captchaCode, setCaptchaCode] = useState('');
  const [captchaRefreshing, setCaptchaRefreshing] = useState(false);
  const credentialRequests = useRef(new CredentialRequestGate());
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
  const [twofaPushStatus, setTwofaPushStatus] = useState('');
  const [twofaCode, setTwofaCode] = useState('');
  const cancelPushPollRef = useRef<(() => void) | null>(null);

  // Import state
  const [curlText, setCurlText] = useState('');
  const [manualUid, setManualUid] = useState('');
  const [manualPassToken, setManualPassToken] = useState('');
  const [manualDeviceId, setManualDeviceId] = useState('');

  const accounts = data?.accounts.filter(account => account.loggedIn) || [];

  const showCredError = useCallback((msg: string) => {
    setCredError(msg);
    setErrorSequence(seq => seq + 1);
  }, []);

  const closePopup = useCallback(() => {
    closeReservedXiaomiAuthPopup(reservedPopupRef.current);
    reservedPopupRef.current = null;
  }, []);

  const stopPushPolling = useCallback(() => {
    cancelPushPollRef.current?.();
    cancelPushPollRef.current = null;
  }, []);

  const cancelPasswordFlowRemote = useCallback(() => {
    const fid = pwFlowRef.current;
    pwFlowRef.current = '';
    if (fid) {
      void post('auth/password/cancel', { flowId: fid }).catch(() => {});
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

  const resetCredentialForms = useCallback(() => {
    credentialRequests.current.cancel();
    setCredBusy(false);
    setCredError('');
    setAccountInput('');
    setPasswordInput('');
    clearPasswordChallenge(true);
    setCurlText('');
    setManualUid('');
    setManualPassToken('');
    setManualDeviceId('');
  }, [clearPasswordChallenge]);

  const completeBinding = useCallback(() => {
    noticeEpochRef.current += 1;
    needsRefreshOnCloseRef.current = false;
    closePopup();
    stopPushPolling();
    pwFlowRef.current = '';
    setModalOpen(false);
    setLogin(null);
    setQrStatus('');
    setQrBusy(false);
    setQrError('');
    setCancelling(false);
    setCredBusy(false);
    setCredError('');
    setPollError('');
    setProgress('小米账号已绑定。');
    clearPasswordChallenge(false);
    setAccountInput('');
    setPasswordInput('');
    setCurlText('');
    setManualUid('');
    setManualPassToken('');
    setManualDeviceId('');
    onRefresh();
  }, [closePopup, stopPushPolling, clearPasswordChallenge, onRefresh]);

  useEffect(() => {
    if (!resendDeadline || !modalOpen) return;
    const tick = () => {
      const current = Date.now();
      setNow(current);
      if (current >= resendDeadline) window.clearInterval(timer);
    };
    const timer = window.setInterval(tick, 1000);
    tick();
    return () => window.clearInterval(timer);
  }, [resendDeadline, modalOpen]);

  useLayoutEffect(() => () => {
    credentialRequests.current.cancel();
    closePopup();
    stopPushPolling();
    cancelPasswordFlowRemote();
  }, [modalOpen, closePopup, stopPushPolling, cancelPasswordFlowRemote]);

  useEffect(() => () => {
    qrRequestSeqRef.current += 1;
    closePopup();
    const attempt = attemptRef.current;
    attemptRef.current = null;
    if (attempt) void attempt.cancel().then(onRefresh);
    credentialRequests.current.cancel();
    stopPushPolling();
    cancelPasswordFlowRemote();
  }, []);

  const stopWaiting = async (attempt: BindingAttempt, problem?: string, nextQrStatus = 'error') => {
    if (attemptRef.current !== attempt || attempt.signal.aborted) return;
    const epoch = noticeEpochRef.current;
    closePopup();
    setCancelling(true);
    setLogin(null);
    setQrStatus(nextQrStatus);
    setProgress('正在结束扫码并核对绑定状态…');
    const acknowledged = await attempt.cancel();
    if (attemptRef.current === attempt) {
      attemptRef.current = null;
      setCancelling(false);
    }
    onRefresh();
    if (noticeEpochRef.current !== epoch) return;
    if (problem) {
      setPollError(problem);
      setErrorSequence(seq => seq + 1);
    }
    setProgress(acknowledged === null ? '已取消获取二维码。' : acknowledged
      ? '已停止等待扫码。如果手机已确认授权，请以重新读取的绑定列表为准。'
      : '未收到取消确认，账号是否已绑定请以重新读取的列表为准。');
  };

  useEffect(() => {
    const attempt = attemptRef.current;
    if (!login || !attempt || attempt.signal.aborted) return;
    let timer: number;
    const poll = async () => {
      try {
        const result = await post<{ state: string; message: string; errorCode?: string }>('auth/poll', { accountId: login.accountId }, attempt.signal);
        if (attempt.signal.aborted || attemptRef.current !== attempt) return;
        if (result.state === 'waiting' || result.state === 'scanned') {
          const isConfirming = (result.message || '').includes('已确认');
          setQrStatus(isConfirming ? 'confirming' : result.state);
          timer = window.setTimeout(poll, 1800);
          return;
        }
        attempt.finish();
        attemptRef.current = null;
        closePopup();
        setLogin(null);
        if (result.state === 'success') {
          completeBinding();
        } else {
          onRefresh();
          setQrStatus(result.state === 'expired' ? 'expired' : 'error');
          setProgress('');
          setPollError(result.message || '扫码未完成，请重新绑定。');
          setErrorSequence(seq => seq + 1);
        }
      } catch (e) {
        if (attempt.signal.aborted || attemptRef.current !== attempt) return;
        await stopWaiting(attempt, e instanceof Error ? e.message : '无法获取绑定结果。', 'error');
      }
    };
    timer = window.setTimeout(poll, 1000);
    return () => window.clearTimeout(timer);
  }, [login]);

  function startQrAttempt(mode: 'qr' | 'redirect' = 'qr', popup: PopupWindowHandle | null = null, force = false) {
    if (attemptRef.current || (!force && (qrBusy || cancelling))) {
      closeReservedXiaomiAuthPopup(popup);
      return;
    }
    const seq = ++qrRequestSeqRef.current;
    reservedPopupRef.current = popup;
    setQrBusy(true);
    setQrError('');
    setPollError('');
    setLogin(null);
    setQrStatus('loading');
    setProgress('');
    setErrorSequence(s => s + 1);
    const attempt = new BindingAttempt(accountId => post('auth/cancel', { accountId }));
    attemptRef.current = attempt;
    void (async () => {
      try {
        const code = await post<Login>('auth/qrcode');
        if (!code.accountId) throw new Error('扫码会话创建失败，请重试。');
        if (!attempt.attach(code.accountId) || attemptRef.current !== attempt || qrRequestSeqRef.current !== seq) {
          closeReservedXiaomiAuthPopup(popup);
          return;
        }
        const qrUrl = /^data:image\/(?:png|jpeg|gif);base64,./.test(code.qrUrl) ? code.qrUrl : '';
        const loginUrl = XIAOMI_AUTH_URL_RE.test(code.loginUrl) ? code.loginUrl : '';
        if (mode === 'redirect') {
          if (!loginUrl) {
            await stopWaiting(attempt, '未能获取有效的小米官方授权链接，请重试。', 'error');
            return;
          }
          if (popup) {
            navigateReservedXiaomiAuthPopup(popup, loginUrl);
            reservedPopupRef.current = null;
          } else if (channel === 'desktop_micro_app') {
            openXiaomiAuthTab(loginUrl);
          }
        } else if (!qrUrl && !loginUrl) {
          await stopWaiting(attempt, '无法获取有效的二维码，请重试。', 'error');
          return;
        }
        setLogin({ accountId: code.accountId, qrUrl, loginUrl });
        setQrStatus('waiting');
      } catch (e) {
        if (attemptRef.current !== attempt || attempt.signal.aborted || qrRequestSeqRef.current !== seq) {
          closeReservedXiaomiAuthPopup(popup);
          return;
        }
        closePopup();
        attempt.finish();
        attemptRef.current = null;
        setLogin(null);
        setQrStatus('error');
        setProgress('');
        setQrError(e instanceof Error ? e.message : '请求失败，请重试。');
        setErrorSequence(s => s + 1);
      } finally {
        if (qrRequestSeqRef.current === seq) setQrBusy(false);
      }
    })();
  }

  const refreshQrAttempt = () => {
    const existing = attemptRef.current;
    if (existing) {
      const seq = ++qrRequestSeqRef.current;
      closePopup();
      attemptRef.current = null;
      setLogin(null);
      setQrStatus('loading');
      setQrError('');
      setPollError('');
      setQrBusy(true);
      void existing.cancel().then(() => {
        if (qrRequestSeqRef.current !== seq) return;
        setQrBusy(false);
        startQrAttempt('qr', null, true);
      });
      return;
    }
    startQrAttempt('qr');
  };

  const handleRedirectOpen = () => {
    if (login?.loginUrl && (qrStatus === 'waiting' || qrStatus === 'scanned' || qrStatus === 'confirming')) {
      if (channel === 'desktop_micro_app') {
        openXiaomiAuthTab(login.loginUrl);
      } else {
        openXiaomiAuthPopup(login.loginUrl);
      }
      return;
    }
    const popup = channel === 'lan_browser' ? reserveXiaomiAuthPopup() : null;
    startQrAttempt('redirect', popup);
  };

  function startLogin() {
    if (attemptRef.current || qrBusy || cancelling) return;
    noticeEpochRef.current += 1;
    needsRefreshOnCloseRef.current = false;
    resetCredentialForms();
    setQrError('');
    setPollError('');
    setQrStatus('');
    setTab('qr');
    setModalOpen(true);
    startQrAttempt('qr');
  }

  const handleTabChange = (next: string) => {
    const nextTab = next as LoginTab;
    if (nextTab === tab) return;
    credentialRequests.current.cancel();
    setCredBusy(false);
    setCredError('');
    setPollError('');
    setQrError('');
    if (tab === 'password') clearPasswordChallenge(true);
    if (isQrBackedXiaomiLoginTab(tab) || isQrBackedXiaomiLoginTab(nextTab)) {
      noticeEpochRef.current += 1;
      qrRequestSeqRef.current += 1;
      closePopup();
      setQrBusy(false);
      setCancelling(false);
      setLogin(null);
      setQrStatus('');
      setProgress('');
      const attempt = attemptRef.current;
      attemptRef.current = null;
      if (attempt) void attempt.cancel().then(() => onRefresh());
    }
    setTab(nextTab);
    if (nextTab === 'qr' && modalOpen) {
      startQrAttempt('qr', null, true);
    }
  };

  const closeModal = () => {
    const shouldRefresh = needsRefreshOnCloseRef.current || (twofaChannel === 'device_push' && twofaSent);
    needsRefreshOnCloseRef.current = false;
    qrRequestSeqRef.current += 1;
    closePopup();
    setQrBusy(false);
    setQrError('');
    setModalOpen(false);
    setPollError('');
    resetCredentialForms();
    const attempt = attemptRef.current;
    if (attempt) void stopWaiting(attempt, undefined, '');
    else if (shouldRefresh) onRefresh();
  };

  const showChallenge = useCallback((resp: PasswordStartResp, preserveCode = false) => {
    if (!resp.flowId) return;
    const nextChannel: TwofaChannel = resp.channel || 'phone';
    const sent = resp.challengeSent === true || (resp.challengeSent === undefined && !resp.sendError);
    setCredError('');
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
    cancelPushPollRef.current = startSerialPolling((signal) => pollTwofaPushStatus(flowId, signal), (st) => {
      if (pwFlowRef.current !== flowId) return;
      if (st.status === 'completed' && st.account) {
        completeBinding();
      } else if (st.status === 'twofa_required' && st.challenge?.flowId === flowId && st.challenge.challengeSent === false) {
        stopPushPolling();
        showChallenge(st.challenge);
        if (st.challenge.sendError) showCredError(st.challenge.sendError);
      } else if (st.terminal || st.status === 'twofa_required') {
        clearPasswordChallenge(!st.terminal);
        showCredError(st.error || '验证响应不完整，请重新登录。');
      } else if (st.status === 'expired' || st.status === 'error' || st.status === 'cancelled') {
        stopPushPolling();
        setTwofaPushStatus(st.status);
        showCredError(st.error || '设备确认未完成，请点击「重新推送」或切换其他验证方式。');
      } else {
        setTwofaPushStatus(st.status);
      }
    });
  }, [completeBinding, showCredError, showChallenge, clearPasswordChallenge, stopPushPolling]);

  const applyTwofaResp = (resp: PasswordStartResp, preserveCode = false) => {
    stopPushPolling();
    showChallenge(resp, preserveCode);
    if (resp.sendError) showCredError(resp.sendError);
    else if (resp.flowId && resp.channel === 'device_push' && resp.challengeSent !== false) {
      startPushPolling(resp.flowId);
    }
  };

  const handlePasswordError = (err: unknown, fallback: string, submitted?: 'captcha' | 'twofa'): boolean => {
    let message = err instanceof Error ? err.message : fallback;
    if (err instanceof SongloftApiError && err.code === 'LOGIN_FLOW_NOT_FOUND') {
      clearPasswordChallenge(false);
      showCredError(message);
      return true;
    }
    if (submitted) {
      const recovery = passwordAttemptRecovery(err, submitted);
      if (recovery === 'restart' || recovery === 'check-account') {
        clearPasswordChallenge(false);
      } else if (recovery === 'refresh') {
        setCaptchaUrl('');
        setCaptchaCode('');
      }
      if (recovery === 'refresh') {
        needsRefreshOnCloseRef.current = true;
        message += '（验证码状态未知，请先刷新验证码再继续；也可关闭窗口查看账号是否已绑定。）';
      } else if (recovery === 'check-account') {
        needsRefreshOnCloseRef.current = true;
        message += '（登录结果未知，请先关闭窗口查看账号列表，确认未绑定后再登录。）';
      }
    } else if (!(err instanceof SongloftApiError && err.status > 0 && err.code !== null)) {
      needsRefreshOnCloseRef.current = true;
    }
    showCredError(message);
    return false;
  };

  const finishBindingRequest = (request: AbortController, settledWhileActive: boolean) => {
    if (credentialRequests.current.finish(request)) setCredBusy(false);
    else if (!settledWhileActive) onRefresh();
  };

  const handlePasswordSubmit = async () => {
    if (!accountInput.trim() || !passwordInput || (pwFlowId && (!captchaUrl || !captchaCode.trim()))) return;
    const request = credentialRequests.current.begin();
    if (!request) return;
    setCredError('');
    setCredBusy(true);
    let settledWhileActive = false;
    try {
      const resp = await post<PasswordStartResp>('auth/password/start', {
        account: accountInput.trim(),
        password: passwordInput,
        captchaCode: captchaCode.trim(),
        flowId: pwFlowId || undefined,
      });
      if (!credentialRequests.current.isCurrent(request)) return;
      settledWhileActive = true;
      if (resp.status === 'completed' && resp.account) {
        completeBinding();
      } else if (resp.status === 'captcha_required' && resp.flowId) {
        pwFlowRef.current = resp.flowId;
        setPwFlowId(resp.flowId);
        setCaptchaUrl(resp.captchaDataUrl || '');
        setCaptchaCode('');
      } else if (resp.status === 'twofa_required' && resp.flowId) {
        applyTwofaResp(resp);
      } else {
        needsRefreshOnCloseRef.current = true;
        clearPasswordChallenge();
        showCredError('登录验证响应不完整，请重新点击「登录」。');
      }
    } catch (e) {
      if (!credentialRequests.current.isCurrent(request)) return;
      settledWhileActive = true;
      handlePasswordError(e, '登录失败，请检查账号和密码', pwFlowId ? 'captcha' : undefined);
    } finally {
      finishBindingRequest(request, settledWhileActive);
    }
  };

  const displayTwofaOption = (option: TwofaChannelOption) => {
    setTwofaChannel(option.channel);
    setTwofaTarget(option.maskedTarget || '');
    setTwofaDevices(Array.isArray(option.devices) ? option.devices : []);
  };

  const handleTwofaSelect = async (targetChannel: TwofaChannel) => {
    if (!pwFlowId || (targetChannel === sentChannel && resendDeadline > Date.now())) return;
    const request = credentialRequests.current.begin();
    if (!request) return;
    stopPushPolling();
    setCredError('');
    setCredBusy(true);
    try {
      const resp = await post<PasswordStartResp>('auth/password/twofa-select', {
        flowId: pwFlowId,
        channel: targetChannel,
      }, request.signal);
      if (!credentialRequests.current.isCurrent(request)) return;
      if (resp.status === 'twofa_required' && resp.flowId === pwFlowId) {
        applyTwofaResp(resp, preserveTwofaCodeAfterSelect(resp, sentChannel));
      } else {
        clearPasswordChallenge();
        showCredError('切换验证方式响应不完整，请重新提交账号密码登录。');
      }
    } catch (e) {
      if (!credentialRequests.current.isCurrent(request)) return;
      if (e instanceof SongloftApiError && e.code === 'LOGIN_FLOW_NOT_FOUND') {
        clearPasswordChallenge(false);
      } else if (e instanceof SongloftApiError && (e.code === 'LOGIN_FLOW_BUSY'
        || (sentChannel === 'device_push' && e.code === 'LOGIN_INVALID_INPUT'))) {
        if (sentChannel === 'device_push') {
          if (e.code === 'LOGIN_FLOW_BUSY') {
            const push = twofaOptions.find(option => option.channel === 'device_push');
            if (push) displayTwofaOption(push);
          }
          startPushPolling(pwFlowId);
        }
      } else {
        setSentChannel(null);
        setResendDeadline(0);
        setTwofaCode('');
      }
      showCredError(e instanceof Error ? e.message : '切换或发送验证码失败，请重试');
    } finally {
      if (credentialRequests.current.finish(request)) setCredBusy(false);
    }
  };

  const handleCaptchaRefresh = async () => {
    if (!pwFlowId || twofaChannel) return;
    const request = credentialRequests.current.begin();
    if (!request) return;
    setCredError('');
    setCredBusy(true);
    setCaptchaRefreshing(true);
    try {
      const resp = await post<{ flowId: string; captchaDataUrl: string }>(
        'auth/password/captcha-refresh',
        { flowId: pwFlowId },
        request.signal,
      );
      if (!credentialRequests.current.isCurrent(request)) return;
      if (!resp.flowId || !resp.captchaDataUrl) {
        clearPasswordChallenge();
        showCredError('刷新验证码响应不完整，请重新点击「登录」。');
        return;
      }
      pwFlowRef.current = resp.flowId;
      setPwFlowId(resp.flowId);
      setCaptchaUrl(resp.captchaDataUrl);
      setCaptchaCode('');
    } catch (e) {
      if (!credentialRequests.current.isCurrent(request)) return;
      if (handlePasswordError(e, '验证码刷新失败，请重试')) return;
      if (!(e instanceof SongloftApiError && e.code === 'LOGIN_FLOW_BUSY')) {
        setCaptchaUrl('');
        setCaptchaCode('');
      }
    } finally {
      if (credentialRequests.current.finish(request)) {
        setCredBusy(false);
        setCaptchaRefreshing(false);
      }
    }
  };

  const handleTwofaVerify = async () => {
    if (!pwFlowId || !twofaCode.trim()) return;
    const request = credentialRequests.current.begin();
    if (!request) return;
    setCredError('');
    setCredBusy(true);
    let settledWhileActive = false;
    try {
      const resp = await post<PasswordStartResp>('auth/password/verify', {
        flowId: pwFlowId,
        code: twofaCode.trim(),
      });
      if (!credentialRequests.current.isCurrent(request)) return;
      settledWhileActive = true;
      if (resp.status === 'twofa_required' && resp.flowId === pwFlowId) {
        applyTwofaResp(resp);
      } else if (resp.status === 'completed' && resp.account) {
        completeBinding();
      } else {
        needsRefreshOnCloseRef.current = true;
        clearPasswordChallenge();
        showCredError('验证响应不完整，请查看账号列表后重新登录。');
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
    setCredError('');
    setCredBusy(true);
    let settledWhileActive = false;
    try {
      await post<{ account: { id: string; name: string; loggedIn: boolean } }>('auth/import', {
        curlText: curlText.trim() || undefined,
        userId: manualUid.trim() || undefined,
        passToken: manualPassToken.trim() || undefined,
        deviceId: manualDeviceId.trim() || undefined,
      });
      if (!credentialRequests.current.isCurrent(request)) return;
      settledWhileActive = true;
      completeBinding();
    } catch (e) {
      if (!credentialRequests.current.isCurrent(request)) return;
      settledWhileActive = true;
      if (!(e instanceof SongloftApiError && e.status > 0 && e.code !== null)) {
        needsRefreshOnCloseRef.current = true;
      }
      showCredError(e instanceof Error ? e.message : '导入凭据验证失败');
    } finally {
      finishBindingRequest(request, settledWhileActive);
    }
  };

  const passwordSubmitDisabled = credBusy || !accountInput.trim() || !passwordInput
    || Boolean(pwFlowId && (!captchaUrl || !captchaCode.trim()));
  const twofaSubmitDisabled = credBusy || !twofaCode.trim();

  const handleCredentialKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    if (!acceptLoginEnter(e)) return;
    if (twofaChannel) {
      if (twofaSent && twofaChannel !== 'device_push' && !twofaSubmitDisabled) void handleTwofaVerify();
    } else if (!passwordSubmitDisabled) {
      void handlePasswordSubmit();
    }
  };

  const modalError = isQrBackedXiaomiLoginTab(tab) ? (qrError || pollError) : credError;
  const triggerLabel = cancelling
    ? '正在核对…'
    : (qrBusy && modalOpen && isQrBackedXiaomiLoginTab(tab))
      ? '正在获取二维码…'
      : accounts.length ? '绑定其他账号' : '绑定小米账号';

  const qrView = getXiaomiQrPresentation(qrStatus, '已确认，正在获取音箱服务授权…');
  const activeRedirectUrl = (qrStatus === 'waiting' || qrStatus === 'scanned' || qrStatus === 'confirming')
    ? (login?.loginUrl || '') : '';

  const actions = (
    <XiaomiLoginFooterPrimaryActions
      tab={tab}
      testIdPrefix="sl"
      qrBusy={qrBusy || cancelling}
      redirectBusy={(qrBusy || cancelling) && tab === 'redirect'}
      credBusy={credBusy}
      captchaRefreshing={captchaRefreshing}
      twofaChannel={twofaChannel}
      twofaSent={twofaSent}
      waitSec={waitSec}
      passwordSubmitDisabled={passwordSubmitDisabled}
      twofaSubmitDisabled={twofaSubmitDisabled}
      importSubmitDisabled={credBusy || (!curlText.trim() && (!manualUid.trim() || !manualPassToken.trim()))}
      importLabel="验证并绑定"
      importBusyLabel="校验并绑定…"
      onQrRefresh={refreshQrAttempt}
      onRedirectOpen={handleRedirectOpen}
      onTwofaSelect={(ch) => void handleTwofaSelect(ch)}
      onTwofaVerify={() => void handleTwofaVerify()}
      onPasswordSubmit={() => void handlePasswordSubmit()}
      onImportSubmit={() => void handleImportSubmit()}
    />
  );

  const handleConfirmLogout = async () => {
    if (!logoutTarget || logoutBusy) return;
    const target = logoutTarget;
    setLogoutBusy(true);
    setLogoutError('');
    try {
      await post<{ accountId: string; loggedOut: boolean }>('auth/logout', { accountId: target.id });
      try {
        const saved = localStorage.getItem('xmhub-songloft-speaker');
        if (saved) {
          const parsed = JSON.parse(saved) as unknown;
          if (Array.isArray(parsed) && parsed[0] === target.id) {
            localStorage.removeItem('xmhub-songloft-speaker');
          }
        }
      } catch { /* Storage is optional. */ }
      setLogoutTarget(null);
      setLogoutError('');
      setProgress('已退出小米账号。');
      toast('已退出小米账号。');
      onRefresh();
    } catch (e) {
      if (e instanceof SongloftApiError && e.code === 'ACCOUNT_NOT_FOUND') {
        setLogoutTarget(null);
        setLogoutError('');
        setProgress('该小米账号已退出。');
        toast('该小米账号已退出。');
        onRefresh();
        return;
      }
      setLogoutError(e instanceof Error ? e.message : '退出登录失败，请稍后重试');
    } finally {
      setLogoutBusy(false);
    }
  };

  return <div className="sl-form">
    <h3>小米账号</h3>
    <p>{readError ? '暂时无法确认最新绑定状态，请稍后重新打开此页。'
      : accounts.length ? `已绑定 · ${accounts.map(account => account.name).join('、')}`
      : data ? '绑定音箱所属的小米账号，完成后即可在小米云播放页选择音箱。' : '正在读取绑定状态…'}</p>
    {accounts.length > 0 && (
      <ul className="sl-sources sl-accounts-list" data-testid="sl-account-list">
        {accounts.map(account => (
          <li key={account.id} data-testid={`sl-account-row-${account.id}`}>
            <span className="sl-account-name">{account.name}</span>
            <button
              type="button"
              id={`sl-logout-account-${account.id}`}
              data-testid={`sl-logout-account-${account.id}`}
              className="hg-btn hg-btn-sm hg-btn-danger-subtle"
              disabled={qrBusy || cancelling || modalOpen || logoutBusy}
              onClick={() => {
                setLogoutError('');
                setLogoutTarget({ id: account.id, name: account.name });
              }}
            >
              退出登录
            </button>
          </li>
        ))}
      </ul>
    )}
    {!modalOpen && progress && <p role="status">{progress}</p>}
    {readError && <p role="alert" className="hg-modal-danger-box">{readError}</p>}
    <div className="sl-row">
      <button className="hg-btn" type="button" aria-disabled={qrBusy || cancelling || modalOpen || logoutBusy}
        id="sl-bind-account-btn" data-testid="sl-bind-account-btn" onClick={() => { if (!modalOpen && !logoutBusy) startLogin(); }}>
        {triggerLabel}
      </button>
    </div>
    <HyperGlassModal
      isOpen={Boolean(logoutTarget)}
      modalId="sl-logout-confirm"
      triggerElementId={logoutTarget ? `sl-logout-account-${logoutTarget.id}` : undefined}
      title="退出小米账号"
      closeDisabled={logoutBusy}
      onClose={() => {
        if (logoutBusy) return;
        setLogoutError('');
        setLogoutTarget(null);
      }}
      footer={
        <>
          <button
            type="button"
            className="hg-btn"
            disabled={logoutBusy}
            onClick={() => {
              setLogoutError('');
              setLogoutTarget(null);
            }}
          >
            取消
          </button>
          <button
            type="button"
            className="hg-btn hg-btn-danger-solid"
            data-testid="sl-confirm-logout-btn"
            disabled={logoutBusy}
            onClick={() => void handleConfirmLogout()}
          >
            {logoutBusy ? '正在退出…' : '确认退出'}
          </button>
        </>
      }
    >
      <div className="hg-workbench-stack" style={{ gap: 12 }}>
        <p className="hg-modal-warn-box" style={{ margin: 0 }}>
          退出后将移除账号「{logoutTarget?.name || ''}」在 NAS 上保存的小米登录凭据及云端播放进度，该账号下的小爱音箱将不可用；本地曲库与歌单不受影响。
        </p>
        {logoutError ? (
          <p role="alert" className="hg-modal-danger-box" data-testid="sl-logout-error" style={{ margin: 0 }}>
            {logoutError}
          </p>
        ) : null}
      </div>
    </HyperGlassModal>
    <XiaomiAccountLoginModal
      isOpen={modalOpen}
      modalId="sl-login-modal"
      triggerElementId="sl-bind-account-btn"
      title="绑定小米账号"
      subtitle="凭据仅保存在 NAS 本地，不会上传第三方服务器。"
      dialogTestId="sl-login-dialog"
      errorTestId="sl-login-error"
      error={modalError}
      errorSequence={errorSequence}
      onClose={closeModal}
      cancelDisabled={false}
      tabs={XIAOMI_LOGIN_TABS}
      tab={tab}
      onTabChange={handleTabChange}
      actions={actions}
    >
      {tab === 'qr' ? (
        login ? (
          <SongloftLoginCode
            key={login.accountId}
            login={login}
            qrStatus={qrStatus}
            onInvalid={() => {
              const attempt = attemptRef.current;
              if (attempt) void stopWaiting(attempt, '二维码图片无法显示，请重新获取。', 'error');
            }}
          />
        ) : (
          <XiaomiLoginQrPanel
            image=""
            placeholder={qrView.placeholder}
            statusBadge={qrView.badge}
            statusMessage={qrView.hint}
          />
        )
      ) : null}

      {tab === 'redirect' ? (
        <XiaomiLoginRedirectPanel
          loginUrl={activeRedirectUrl}
          flowKey={login?.accountId || ''}
          statusBadge={qrStatus === 'scanned' ? '已扫码，待确认' : qrStatus === 'confirming' ? '正在获取授权' : '等待授权中'}
          completionVerb="绑定"
          testIdPrefix="sl"
          hostChannel={channel}
        />
      ) : null}

      {tab === 'password' ? (
        <XiaomiLoginPasswordPanel
          testIdPrefix="sl"
          busy={credBusy}
          passwordHint="密码仅用于向小米官方接口计算哈希并换取音箱服务授权，NAS 不会保存明文密码。"
          accountInput={accountInput}
          passwordInput={passwordInput}
          pwFlowId={pwFlowId}
          captchaUrl={captchaUrl}
          captchaCode={captchaCode}
          captchaRefreshing={captchaRefreshing}
          onAccountChange={(value) => {
            if (value !== accountInput && pwFlowId) {
              clearPasswordChallenge();
              setCredError('');
            }
            setAccountInput(value);
          }}
          onPasswordChange={(value) => {
            if (value !== passwordInput && pwFlowId) {
              clearPasswordChallenge();
              setCredError('');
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
          completionVerb="绑定"
          onTwofaOptionBrowse={(chosen) => {
            displayTwofaOption(chosen);
            setNow(Date.now());
            setCredError('');
          }}
          onTwofaCodeChange={setTwofaCode}
          onTwofaResend={(ch) => void handleTwofaSelect(ch)}
        />
      ) : null}

      {tab === 'import' ? (
        <XiaomiLoginImportPanel
          testIdPrefix="sl"
          curlPlaceholder="在浏览器登录 account.xiaomi.com 或 i.mi.com 后，复制任意含 passToken Cookie 的请求的 cURL (bash/cmd/PowerShell) 粘贴到这里"
          manualHint="或手动填写 userId 与 passToken（换取音箱服务授权必须提供 passToken）："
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
  </div>;
}
