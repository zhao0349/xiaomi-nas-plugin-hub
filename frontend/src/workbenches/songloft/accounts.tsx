import { useEffect, useMemo, useRef, useState } from 'react';
import { XiaomiAccountLoginModal, XiaomiLoginQrPanel } from '../../components/XiaomiAccountLoginModal';
import { detectFrontendHostChannel, type FrontendHostChannel } from '../../lib/navigation';
import { encodeQrMatrix } from '../../lib/qrSvg';
import { post, useAction, useRead } from './client';
import { BindingAttempt } from './bindingAttempt';

interface Login { accountId: string; loginUrl: string; qrUrl: string }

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
        {channel === 'lan_browser' && (
          <a className="hg-btn" href={link} target="_blank" rel="noopener noreferrer" data-testid="sl-open-auth-link">打开小米授权页</a>
        )}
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

export function SongloftAccounts({ revision, onRefresh }: { revision: number; onRefresh: () => void }) {
  const { data, error: readError } = useRead<{ accounts: { id: string; name: string; loggedIn: boolean }[] }>('accounts', revision);
  const [modalOpen, setModalOpen] = useState(false);
  const [login, setLogin] = useState<Login | null>(null);
  const attemptRef = useRef<BindingAttempt | null>(null);
  const [cancelling, setCancelling] = useState(false);
  const [progress, setProgress] = useState('');
  const [pollError, setPollError] = useState('');
  const [errorSequence, setErrorSequence] = useState(0);
  const { error, busy, run } = useAction();
  const accounts = data?.accounts.filter(account => account.loggedIn) || [];

  useEffect(() => () => {
    const attempt = attemptRef.current;
    attemptRef.current = null;
    if (attempt) void attempt.cancel().then(onRefresh);
  }, []);

  const stopWaiting = async (attempt: BindingAttempt, problem?: string) => {
    if (attemptRef.current !== attempt || attempt.signal.aborted) return;
    setCancelling(true); setLogin(null); setProgress('正在结束扫码并核对绑定状态…');
    const acknowledged = await attempt.cancel();
    if (attemptRef.current !== attempt) return;
    attemptRef.current = null;
    setCancelling(false);
    onRefresh();
    if (problem) {
      setPollError(problem);
      setErrorSequence(seq => seq + 1);
    }
    setProgress(acknowledged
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
        onRefresh();
        if (result.state === 'success') {
          setModalOpen(false);
          setProgress('小米账号已绑定。');
        } else {
          setProgress('');
          setPollError(result.message || '扫码未完成，请重新绑定。');
          setErrorSequence(seq => seq + 1);
        }
      } catch (e) {
        if (attempt.signal.aborted || attemptRef.current !== attempt) return;
        // The server may already have committed even if the final poll response was lost.
        await stopWaiting(attempt, e instanceof Error ? e.message : '无法获取绑定结果。');
      }
    };
    timer = window.setTimeout(poll, 1000);
    return () => window.clearTimeout(timer);
  }, [login]);

  function startLogin() {
    if (attemptRef.current || busy || cancelling) return;
    setModalOpen(true);
    setProgress('正在获取二维码…');
    setPollError('');
    setErrorSequence(seq => seq + 1);
    void run(async () => {
      const attempt = new BindingAttempt(accountId => post('auth/cancel', { accountId }));
      attemptRef.current = attempt;
      try {
        const code = await post<Login>('auth/qrcode');
        if (!code.accountId) throw new Error('扫码会话创建失败，请重试。');
        if (!attempt.attach(code.accountId) || attemptRef.current !== attempt) return;
        const qrUrl = /^data:image\/(?:png|jpeg|gif);base64,./.test(code.qrUrl) ? code.qrUrl : '';
        const loginUrl = /^https:\/\/(?:[a-z0-9-]+\.)*account\.xiaomi\.com(?::443)?(?:[/?#][^\s\\]*)?$/i.test(code.loginUrl)
          ? code.loginUrl : '';
        if (!qrUrl && !loginUrl) {
          await stopWaiting(attempt, '无法获取有效的二维码，请重试。');
          return;
        }
        setLogin({ accountId: code.accountId, qrUrl, loginUrl });
        setProgress('等待授权中…');
      } catch (e) {
        if (attemptRef.current !== attempt || attempt.signal.aborted) return;
        attempt.finish();
        attemptRef.current = null;
        setProgress('');
        throw e;
      }
    });
  }

  const closeModal = () => {
    setModalOpen(false);
    const attempt = attemptRef.current;
    if (attempt) void stopWaiting(attempt);
  };

  return <div className="sl-form">
    <h3>小米账号</h3>
    <p>{readError ? '暂时无法确认最新绑定状态，请稍后重新打开此页。'
      : accounts.length ? `已绑定 · ${accounts.map(account => account.name).join('、')}`
      : data ? '使用音箱所属的小米账号扫码，完成后即可在小米云播放页选择音箱。' : '正在读取绑定状态…'}</p>
    {!modalOpen && progress && <p role="status">{progress}</p>}
    {(readError || (!modalOpen && (error || pollError))) && (
      <p role="alert" className="hg-modal-danger-box">{readError || error || pollError}</p>
    )}
    <div className="sl-row">
      <button className="hg-btn" type="button" aria-disabled={busy || cancelling || modalOpen}
        id="sl-bind-account-btn" data-testid="sl-bind-account-btn" onClick={() => { if (!modalOpen) startLogin(); }}>
        {cancelling ? '正在核对…' : busy ? '正在获取二维码…' : accounts.length ? '绑定其他账号' : '绑定小米账号'}
      </button>
    </div>
    <XiaomiAccountLoginModal
      isOpen={modalOpen}
      modalId="sl-login-modal"
      triggerElementId="sl-bind-account-btn"
      title="绑定小米账号"
      dialogTestId="sl-login-dialog"
      errorTestId="sl-login-error"
      error={error || pollError}
      errorSequence={errorSequence}
      onClose={closeModal}
      tabs={[{ id: 'qr', label: '扫码登录' }]}
      tab="qr"
      onTabChange={() => {}}
      actions={!login ? (
        <button type="button" className="hg-btn hg-btn-primary" disabled={busy || cancelling}
          data-testid="sl-qr-retry-btn" onClick={startLogin}>重新获取二维码</button>
      ) : null}
    >
      {login ? <SongloftLoginCode key={login.accountId} login={login} statusMessage={progress} onInvalid={() => {
        const attempt = attemptRef.current;
        if (attempt) void stopWaiting(attempt, '二维码图片无法显示，请重新获取。');
      }} /> : <XiaomiLoginQrPanel image="" placeholder="暂未获取到二维码" statusMessage={progress} />}
    </XiaomiAccountLoginModal>
  </div>;
}
