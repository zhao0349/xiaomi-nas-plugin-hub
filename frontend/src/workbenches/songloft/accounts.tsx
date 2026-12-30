import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type { KeyboardEvent } from 'react';
import { HyperGlassTextarea } from '../../components/HyperGlassTextarea';
import { SegmentedControl } from '../../components/SegmentedControl';
import {
  acceptLoginEnter,
  XiaomiAccountLoginModal,
  XiaomiLoginCaptchaField,
  XiaomiLoginQrPanel,
} from '../../components/XiaomiAccountLoginModal';
import { detectFrontendHostChannel, type FrontendHostChannel } from '../../lib/navigation';
import { encodeQrMatrix } from '../../lib/qrSvg';
import { post, read, SongloftApiError, useRead } from './client';
import { BindingAttempt } from './bindingAttempt';

interface Login { accountId: string; loginUrl: string; qrUrl: string }

type LoginTab = 'qr' | 'password' | 'import' | 'redirect';
type TwofaChannel = 'device_push' | 'device_code' | 'phone' | 'email';

const XIAOMI_AUTH_URL_RE = /^https:\/\/(?:[a-z0-9-]+\.)*account\.xiaomi\.com(?::443)?(?:[/?#][^\s\\]*)?$/i;

function isQrBackedTab(tab: LoginTab): boolean {
  return tab === 'qr' || tab === 'redirect';
}

export function getSongloftLoginTabs(channel: FrontendHostChannel): Array<{ id: LoginTab; label: string }> {
  const base: Array<{ id: LoginTab; label: string }> = [
    { id: 'qr', label: '扫码登录' },
    { id: 'password', label: '账号密码' },
    { id: 'import', label: '导入登录凭据' },
  ];
  if (channel === 'lan_browser') {
    base.push({ id: 'redirect', label: '跳转登录' });
  }
  return base;
}

export function getRedirectStatusMessage(qrBusy: boolean, progress: string): string {
  return qrBusy ? '正在获取授权链接…' : progress;
}

export function openXiaomiAuthPopup(
  url: string,
  win?: {
    screenX?: number;
    screenY?: number;
    outerWidth?: number;
    outerHeight?: number;
    open?: (url: string, target: string, features: string) => unknown;
  },
): boolean {
  if (!XIAOMI_AUTH_URL_RE.test(url)) return false;
  const targetWin = win ?? (typeof window !== 'undefined' ? window : undefined);
  if (!targetWin || typeof targetWin.open !== 'function') return false;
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
  const features = `popup=yes,width=${width},height=${height},left=${left},top=${top},resizable=yes,scrollbars=yes,noopener,noreferrer`;
  targetWin.open(url, '_blank', features);
  return true;
}

interface TwofaChannelOption {
  channel: TwofaChannel;
  label: string;
  maskedTarget?: string;
  devices?: string[];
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

function twofaChannelShortLabel(channel: TwofaChannel): string {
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

function preserveTwofaCodeAfterSelect(
  resp: Pick<PasswordStartResp, 'challengeSent' | 'channel' | 'sendError'>,
  sentChannel: TwofaChannel | null,
): boolean {
  return sentChannel !== null && resp.challengeSent === true && Boolean(resp.sendError) && resp.channel === sentChannel;
}

function twofaResendDeadline(seconds: number | undefined, now: number): number {
  return seconds !== undefined && Number.isInteger(seconds) && seconds > 0 && seconds <= 86400
    ? now + seconds * 1000 : 0;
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
  login, onInvalid, statusMessage = '等待授权中…', channel = detectFrontendHostChannel(),
}: { login: Login; onInvalid: () => void; statusMessage?: string; channel?: FrontendHostChannel }) {
  const [imageFailed, setImageFailed] = useState(false);
  const [copyState, setCopyState] = useState<'idle' | 'copied' | 'fallback'>('idle');
  const fallbackRef = useRef<HTMLInputElement>(null);
  const image = login.qrUrl && !imageFailed;
  const link = login.loginUrl;
  const matrix = useMemo(() => !image && link ? encodeQrMatrix(link) : null, [image, link]);
  useEffect(() => {
    if (copyState === 'fallback') {
      fallbackRef.current?.focus();
      fallbackRef.current?.select();
    }
  }, [copyState]);

  const copy = async () => {
    if (copyState === 'fallback') {
      fallbackRef.current?.focus();
      fallbackRef.current?.select();
      return;
    }
    try {
      if (typeof navigator === 'undefined' || !navigator.clipboard?.writeText) {
        setCopyState('fallback');
        return;
      }
      await navigator.clipboard.writeText(link);
      setCopyState('copied');
    } catch {
      setCopyState('fallback');
    }
  };

  return <XiaomiLoginQrPanel
    image={image ? login.qrUrl : ''}
    imageAlt="小米账号授权二维码"
    onImageError={() => link ? setImageFailed(true) : onInvalid()}
    fallback={matrix ? (
      <svg className="xiaomi-login-qr-img" viewBox={`-4 -4 ${matrix.length + 8} ${matrix.length + 8}`}
        aria-label="小米账号授权二维码" role="img" shapeRendering="crispEdges">
        <path fill="#111" d={matrix.flatMap((row, y) => row.map((on, x) => on ? `M${x} ${y}h1v1h-1z` : '')).join('')} />
      </svg>
    ) : null}
    placeholder="暂未获取到二维码"
    statusMessage={statusMessage}
  >
    {(image || matrix) && <p className="xiaomi-login-hint">用手机扫描二维码，在小米登录页面确认授权。</p>}
    {link && <>
      {channel !== 'lan_browser' && <p className="xiaomi-login-hint">也可以复制授权链接，在系统浏览器中打开。</p>}
      <div className="sl-login-links">
        <button type="button" className="hg-btn" onClick={() => void copy()} data-testid="sl-copy-auth-link">复制授权链接</button>
      </div>
      {copyState === 'copied' && <p className="xiaomi-login-hint" role="status">授权链接已复制。</p>}
      {copyState === 'fallback' && (
        <label className="xiaomi-login-field sl-login-link-field">
          <span className="xiaomi-login-label">授权链接（请选择并复制）</span>
          <input ref={fallbackRef} className="hg-input" readOnly value={link}
            onFocus={e => e.target.select()} data-testid="sl-auth-link-input" />
        </label>
      )}
    </>}
  </XiaomiLoginQrPanel>;
}

export function SongloftAccounts({
  revision, onRefresh, hostChannel,
}: { revision: number; onRefresh: () => void; hostChannel?: FrontendHostChannel }) {
  const { data, error: readError } = useRead<{ accounts: { id: string; name: string; loggedIn: boolean }[] }>('accounts', revision);
  const channel = useMemo(() => hostChannel ?? detectFrontendHostChannel(), [hostChannel]);
  const [modalOpen, setModalOpen] = useState(false);
  const [tab, setTab] = useState<LoginTab>('qr');
  const [login, setLogin] = useState<Login | null>(null);
  const attemptRef = useRef<BindingAttempt | null>(null);
  const qrRequestSeqRef = useRef(0);
  const noticeEpochRef = useRef(0);
  const needsRefreshOnCloseRef = useRef(false);
  const mountedRef = useRef(true);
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
    stopPushPolling();
    pwFlowRef.current = '';
    setModalOpen(false);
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
  }, [stopPushPolling, clearPasswordChallenge, onRefresh]);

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
    stopPushPolling();
    cancelPasswordFlowRemote();
  }, [modalOpen, stopPushPolling, cancelPasswordFlowRemote]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      const attempt = attemptRef.current;
      attemptRef.current = null;
      if (attempt) void attempt.cancel().then(onRefresh);
      credentialRequests.current.cancel();
      stopPushPolling();
      cancelPasswordFlowRemote();
    };
  }, []);

  const stopWaiting = async (attempt: BindingAttempt, problem?: string) => {
    if (attemptRef.current !== attempt || attempt.signal.aborted) return;
    const epoch = noticeEpochRef.current;
    setCancelling(true); setLogin(null); setProgress('正在结束扫码并核对绑定状态…');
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
        const result = await post<{ state: string; message: string }>('auth/poll', { accountId: login.accountId }, attempt.signal);
        if (attempt.signal.aborted || attemptRef.current !== attempt) return;
        if (result.state === 'waiting' || result.state === 'scanned') {
          setProgress(result.message || '等待授权中…');
          timer = window.setTimeout(poll, 1800);
          return;
        }
        attempt.finish();
        attemptRef.current = null;
        setLogin(null);
        if (result.state === 'success') {
          completeBinding();
        } else {
          onRefresh();
          setProgress('');
          setPollError(result.message || '扫码未完成，请重新绑定。');
          setErrorSequence(seq => seq + 1);
        }
      } catch (e) {
        if (attempt.signal.aborted || attemptRef.current !== attempt) return;
        await stopWaiting(attempt, e instanceof Error ? e.message : '无法获取绑定结果。');
      }
    };
    timer = window.setTimeout(poll, 1000);
    return () => window.clearTimeout(timer);
  }, [login]);

  function startQrAttempt() {
    if (attemptRef.current || qrBusy || cancelling) return;
    const seq = ++qrRequestSeqRef.current;
    setQrBusy(true);
    setQrError('');
    setProgress('正在获取二维码…');
    setPollError('');
    setErrorSequence(s => s + 1);
    const attempt = new BindingAttempt(accountId => post('auth/cancel', { accountId }));
    attemptRef.current = attempt;
    void (async () => {
      try {
        const code = await post<Login>('auth/qrcode');
        if (!code.accountId) throw new Error('扫码会话创建失败，请重试。');
        if (!attempt.attach(code.accountId) || attemptRef.current !== attempt || qrRequestSeqRef.current !== seq) return;
        const qrUrl = /^data:image\/(?:png|jpeg|gif);base64,./.test(code.qrUrl) ? code.qrUrl : '';
        const loginUrl = XIAOMI_AUTH_URL_RE.test(code.loginUrl) ? code.loginUrl : '';
        if (!qrUrl && !loginUrl) {
          await stopWaiting(attempt, '无法获取有效的二维码，请重试。');
          return;
        }
        setLogin({ accountId: code.accountId, qrUrl, loginUrl });
        setProgress('等待授权中…');
      } catch (e) {
        if (attemptRef.current !== attempt || attempt.signal.aborted || qrRequestSeqRef.current !== seq) return;
        attempt.finish();
        attemptRef.current = null;
        setProgress('');
        setQrError(e instanceof Error ? e.message : '请求失败，请重试。');
        setErrorSequence(s => s + 1);
      } finally {
        if (qrRequestSeqRef.current === seq) setQrBusy(false);
      }
    })();
  }

  function startLogin() {
    if (attemptRef.current || qrBusy || cancelling) return;
    noticeEpochRef.current += 1;
    needsRefreshOnCloseRef.current = false;
    resetCredentialForms();
    setQrError('');
    setPollError('');
    setTab('qr');
    setModalOpen(true);
    startQrAttempt();
  }

  const handleTabChange = (next: string) => {
    const nextTab = next as LoginTab;
    if (nextTab === tab) return;
    const leavingQr = isQrBackedTab(tab) && !isQrBackedTab(nextTab);
    const enteringQr = isQrBackedTab(nextTab);
    credentialRequests.current.cancel();
    setCredBusy(false);
    setCredError('');
    setPollError('');
    setQrError('');
    if (tab === 'password') clearPasswordChallenge(true);
    if (leavingQr) {
      noticeEpochRef.current += 1;
      qrRequestSeqRef.current += 1;
      setQrBusy(false);
      setCancelling(false);
      setLogin(null);
      setProgress('');
      const attempt = attemptRef.current;
      attemptRef.current = null;
      if (attempt) void attempt.cancel().then(() => onRefresh());
    }
    setTab(nextTab);
    if (enteringQr && modalOpen && !attemptRef.current && !qrBusy && !cancelling) {
      startQrAttempt();
    }
  };

  const closeModal = () => {
    const shouldRefresh = needsRefreshOnCloseRef.current || (twofaChannel === 'device_push' && twofaSent);
    needsRefreshOnCloseRef.current = false;
    qrRequestSeqRef.current += 1;
    setQrBusy(false);
    setQrError('');
    setModalOpen(false);
    setPollError('');
    resetCredentialForms();
    const attempt = attemptRef.current;
    if (attempt) void stopWaiting(attempt);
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
      if (credentialRequests.current.finish(request)) setCredBusy(false);
      else if (!settledWhileActive && mountedRef.current) onRefresh();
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
    setCredError('');
    setCredBusy(true);
    try {
      const resp = await post<PasswordStartResp>('auth/password/twofa-select', {
        flowId: pwFlowId,
        channel,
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
      if (credentialRequests.current.finish(request)) setCredBusy(false);
      else if (!settledWhileActive && mountedRef.current) onRefresh();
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
      if (credentialRequests.current.finish(request)) setCredBusy(false);
      else if (!settledWhileActive && mountedRef.current) onRefresh();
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

  const modalError = isQrBackedTab(tab) ? (qrError || pollError) : credError;
  const triggerLabel = cancelling
    ? '正在核对…'
    : (qrBusy && modalOpen && isQrBackedTab(tab))
      ? '正在获取二维码…'
      : accounts.length ? '绑定其他账号' : '绑定小米账号';

  const tabs = useMemo(() => getSongloftLoginTabs(channel), [channel]);

  const actions = tab === 'qr' ? (
    !login ? (
      <button type="button" className="hg-btn hg-btn-primary" disabled={qrBusy || cancelling}
        data-testid="sl-qr-retry-btn" onClick={startQrAttempt}>重新获取二维码</button>
    ) : null
  ) : tab === 'redirect' ? (
    !login ? (
      <button type="button" className="hg-btn hg-btn-primary" disabled={qrBusy || cancelling}
        data-testid="sl-qr-retry-btn" onClick={startQrAttempt}>重新获取授权链接</button>
    ) : null
  ) : tab === 'password' ? (
    twofaChannel && !twofaSent ? (
      <button type="button" className="hg-btn hg-btn-primary"
        onClick={() => void handleTwofaSelect(twofaChannel)}
        disabled={credBusy} data-testid="sl-2fa-send-btn">
        {twofaChannel === 'device_push'
          ? (credBusy ? '推送中…' : '推送登录确认')
          : (credBusy ? '发送中…' : '发送验证码')}
      </button>
    ) : twofaChannel === 'device_push' ? (
      <button type="button" className="hg-btn hg-btn-primary"
        onClick={() => void handleTwofaSelect('device_push')}
        disabled={credBusy || waitSec > 0} data-testid="sl-2fa-resend-btn">
        {waitSec > 0 ? `${waitSec} 秒后可重推` : credBusy ? '推送中…' : '重新推送'}
      </button>
    ) : twofaChannel ? (
      <button type="button" className="hg-btn hg-btn-primary"
        onClick={() => void handleTwofaVerify()}
        disabled={twofaSubmitDisabled} data-testid="sl-2fa-submit-btn">
        {credBusy ? '验证中…' : '提交验证码'}
      </button>
    ) : (
      <button type="button" className="hg-btn hg-btn-primary"
        onClick={() => void handlePasswordSubmit()}
        disabled={passwordSubmitDisabled} data-testid="sl-pw-submit-btn">
        {captchaRefreshing ? '刷新中…' : credBusy ? '登录中…' : '登录'}
      </button>
    )
  ) : (
    <button type="button" className="hg-btn hg-btn-primary"
      onClick={() => void handleImportSubmit()}
      disabled={credBusy || (!curlText.trim() && (!manualUid.trim() || !manualPassToken.trim()))}
      data-testid="sl-import-submit-btn">
      {credBusy ? '校验并绑定…' : '验证并绑定'}
    </button>
  );

  return <div className="sl-form">
    <h3>小米账号</h3>
    <p>{readError ? '暂时无法确认最新绑定状态，请稍后重新打开此页。'
      : accounts.length ? `已绑定 · ${accounts.map(account => account.name).join('、')}`
      : data ? '绑定音箱所属的小米账号，完成后即可在小米云播放页选择音箱。' : '正在读取绑定状态…'}</p>
    {!modalOpen && progress && <p role="status">{progress}</p>}
    {readError && <p role="alert" className="hg-modal-danger-box">{readError}</p>}
    <div className="sl-row">
      <button className="hg-btn" type="button" aria-disabled={qrBusy || cancelling || modalOpen}
        id="sl-bind-account-btn" data-testid="sl-bind-account-btn" onClick={() => { if (!modalOpen) startLogin(); }}>
        {triggerLabel}
      </button>
    </div>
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
      tabs={tabs}
      tab={tab}
      onTabChange={handleTabChange}
      actions={actions}
    >
      {tab === 'qr' ? (
        login ? <SongloftLoginCode key={login.accountId} login={login} statusMessage={progress} channel={channel} onInvalid={() => {
          const attempt = attemptRef.current;
          if (attempt) void stopWaiting(attempt, '二维码图片无法显示，请重新获取。');
        }} /> : <XiaomiLoginQrPanel image="" placeholder="暂未获取到二维码" statusMessage={progress} />
      ) : null}

      {tab === 'redirect' && channel === 'lan_browser' ? (
        <div className="sl-login-stack sl-redirect-panel" data-testid="sl-redirect-panel">
          <p className="hg-modal-info-box">
            点击下方按钮后，将弹出独立的小米账号官方授权窗口；请在窗口中登录并确认授权，完成后本页面会自动完成绑定。
          </p>
          <p className="xiaomi-login-hint">
            如果当前浏览器尚未登录小米官网，可在弹出窗口内先登录小米账号，再继续完成授权。
          </p>
          {(() => {
            const redirectStatus = getRedirectStatusMessage(qrBusy, progress);
            return redirectStatus ? <p className="xiaomi-login-hint" role="status">{redirectStatus}</p> : null;
          })()}
          <div className="sl-login-links">
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              disabled={!login?.loginUrl || qrBusy || cancelling}
              data-testid="sl-open-auth-link"
              onClick={() => { if (login?.loginUrl) openXiaomiAuthPopup(login.loginUrl); }}
            >
              打开小米授权窗口
            </button>
            {login?.loginUrl ? (
              <a
                className="hg-btn"
                href={login.loginUrl}
                target="_blank"
                rel="noopener noreferrer"
                data-testid="sl-open-auth-tab"
              >
                在新标签页打开
              </a>
            ) : null}
          </div>
        </div>
      ) : null}

      {tab === 'password' ? (
        twofaChannel ? (
          <div className="sl-login-stack">
            {twofaOptions.length > 1 ? (
              <SegmentedControl
                options={twofaOptions.map(opt => ({
                  id: opt.channel,
                  label: twofaChannelShortLabel(opt.channel),
                }))}
                value={twofaChannel}
                onChange={next => {
                  if (credBusy || next === twofaChannel) return;
                  const chosen = twofaOptions.find(opt => opt.channel === next);
                  if (!chosen) return;
                  displayTwofaOption(chosen);
                  setNow(Date.now());
                  setCredError('');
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
                <p className="xiaomi-login-hint" role="status">
                  {twofaPushStatus === 'waiting' && '正在等待设备确认…确认后将继续绑定。'}
                  {twofaPushStatus === 'expired' && '等待确认已超时或失效，请点击下方「重新推送」或切换其他验证方式。'}
                  {twofaPushStatus === 'error' && '未能完成设备推送或确认，请点击下方「重新推送」或切换其他验证方式。'}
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
                <label className="xiaomi-login-field">
                  <span className="xiaomi-login-label">二次验证码</span>
                  <div className="sl-login-twofa-row">
                    <input
                      type="text"
                      className="hg-input sl-login-code-input sl-login-grow"
                      value={twofaCode}
                      onChange={e => setTwofaCode(e.target.value)}
                      onKeyDown={handleCredentialKeyDown}
                      disabled={credBusy}
                      placeholder="请输入验证码"
                      autoComplete="one-time-code"
                      data-testid="sl-2fa-input"
                    />
                    <button
                      type="button"
                      className="hg-btn"
                      onClick={() => void handleTwofaSelect(twofaChannel)}
                      disabled={credBusy || waitSec > 0}
                      data-testid="sl-2fa-resend-btn"
                    >
                      {waitSec > 0 ? `${waitSec} 秒后可重发` : '重新发送'}
                    </button>
                  </div>
                </label>
              </>
            )}
          </div>
        ) : (
          <div className="sl-login-stack">
            <label className="xiaomi-login-field">
              <span className="xiaomi-login-label">小米账号</span>
              <input
                type="text"
                className="hg-input"
                value={accountInput}
                onChange={e => {
                  if (e.target.value !== accountInput && pwFlowId) {
                    clearPasswordChallenge();
                    setCredError('');
                  }
                  setAccountInput(e.target.value);
                }}
                onKeyDown={handleCredentialKeyDown}
                disabled={credBusy}
                placeholder="手机号 / 邮箱 / 小米 ID"
                autoComplete="username"
                data-testid="sl-pw-account-input"
              />
            </label>
            <label className="xiaomi-login-field">
              <span className="xiaomi-login-label">密码</span>
              <input
                type="password"
                className="hg-input"
                value={passwordInput}
                onChange={e => {
                  if (e.target.value !== passwordInput && pwFlowId) {
                    clearPasswordChallenge();
                    setCredError('');
                  }
                  setPasswordInput(e.target.value);
                }}
                onKeyDown={handleCredentialKeyDown}
                disabled={credBusy}
                placeholder="输入小米账号密码"
                autoComplete="current-password"
                data-testid="sl-pw-password-input"
              />
            </label>
            {pwFlowId ? (
              <XiaomiLoginCaptchaField
                image={captchaUrl}
                code={captchaCode}
                busy={credBusy}
                refreshing={captchaRefreshing}
                onRefresh={() => void handleCaptchaRefresh()}
                onCodeChange={setCaptchaCode}
                onKeyDown={handleCredentialKeyDown}
                refreshTestId="sl-captcha-refresh-btn"
                inputTestId="sl-captcha-input"
              />
            ) : null}
            <p className="xiaomi-login-hint">
              密码仅用于向小米官方接口计算哈希并换取音箱服务授权，NAS 不会保存明文密码。
            </p>
          </div>
        )
      ) : null}

      {tab === 'import' ? (
        <div className="sl-login-stack">
          <label className="xiaomi-login-field">
            <span className="xiaomi-login-label">粘贴 DevTools cURL（可选，推荐）</span>
            <HyperGlassTextarea
              rows={4}
              variant="code"
              value={curlText}
              onChange={e => setCurlText(e.target.value)}
              placeholder="在浏览器登录 account.xiaomi.com 或 i.mi.com 后，复制任意含 passToken Cookie 的请求的 cURL (bash/cmd/PowerShell) 粘贴到这里"
              data-testid="sl-import-curl-input"
            />
          </label>
          <p className="xiaomi-login-hint">或手动填写 userId 与 passToken（换取音箱服务授权必须提供 passToken）：</p>
          <div className="sl-login-row">
            <label className="xiaomi-login-field sl-login-grow">
              <span className="xiaomi-login-label">userId</span>
              <input
                type="text"
                className="hg-input"
                value={manualUid}
                onChange={e => setManualUid(e.target.value)}
                placeholder="数字 ID"
                data-testid="sl-import-uid-input"
              />
            </label>
            <label className="xiaomi-login-field sl-login-grow">
              <span className="xiaomi-login-label">deviceId（可选）</span>
              <input
                type="text"
                className="hg-input"
                value={manualDeviceId}
                onChange={e => setManualDeviceId(e.target.value)}
                placeholder="留空自动生成"
                data-testid="sl-import-device-input"
              />
            </label>
          </div>
          <label className="xiaomi-login-field">
            <span className="xiaomi-login-label">passToken</span>
            <input
              type="password"
              className="hg-input"
              value={manualPassToken}
              onChange={e => setManualPassToken(e.target.value)}
              placeholder="粘贴 passToken"
              data-testid="sl-import-passtoken-input"
            />
          </label>
        </div>
      ) : null}
    </XiaomiAccountLoginModal>
  </div>;
}
