import { useEffect, useMemo, useRef, useState } from 'react';
import { encodeQrMatrix } from '../../lib/qrSvg';
import { post, useAction, useRead } from './client';
import { BindingAttempt } from './bindingAttempt';

interface Login { accountId: string; loginUrl: string; qrUrl: string }

function LoginCode({ login, onInvalid }: { login: Login; onInvalid: () => void }) {
  const [imageFailed, setImageFailed] = useState(false);
  const image = login.qrUrl && !imageFailed;
  const link = login.loginUrl;
  const matrix = useMemo(() => !image && link ? encodeQrMatrix(link) : null, [image, link]);
  return <div className="sl-login">
    {image ? <img className="sl-qr" src={login.qrUrl} alt="小米账号授权二维码"
      onError={() => link ? setImageFailed(true) : onInvalid()} /> :
      matrix ? <svg className="sl-qr" viewBox={`-4 -4 ${matrix.length + 8} ${matrix.length + 8}`}
        aria-label="小米账号授权二维码" role="img" shapeRendering="crispEdges">
        <path fill="#111" d={matrix.flatMap((row, y) => row.map((on, x) => on ? `M${x} ${y}h1v1h-1z` : '')).join('')} />
      </svg> : null}
    <div>
      {(image || matrix) && <p>用手机扫描二维码，在小米登录页面确认授权。</p>}
      {link && <a className="hg-btn" href={link} target="_blank" rel="noopener noreferrer">打开小米授权页</a>}
    </div>
  </div>;
}

export function SongloftAccounts({ revision, onRefresh }: { revision: number; onRefresh: () => void }) {
  const { data, error: readError } = useRead<{ accounts: { id: string; name: string; loggedIn: boolean }[] }>('accounts', revision);
  const [login, setLogin] = useState<Login | null>(null);
  const attemptRef = useRef<BindingAttempt | null>(null);
  const [cancelling, setCancelling] = useState(false);
  const [progress, setProgress] = useState('');
  const [pollError, setPollError] = useState('');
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
    if (problem) setPollError(problem);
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
          setProgress(result.message || (result.state === 'scanned' ? '已扫码，请在手机上确认。' : '等待扫码…'));
          timer = window.setTimeout(poll, 1800);
          return;
        }
        attempt.finish();
        attemptRef.current = null;
        setLogin(null);
        onRefresh();
        if (result.state === 'success') setProgress('小米账号已绑定。');
        else { setProgress(''); setPollError(result.message || '扫码未完成，请重新绑定。'); }
      } catch (e) {
        if (attempt.signal.aborted || attemptRef.current !== attempt) return;
        // The server may already have committed even if the final poll response was lost.
        await stopWaiting(attempt, e instanceof Error ? e.message : '无法获取绑定结果。');
      }
    };
    timer = window.setTimeout(poll, 1000);
    return () => window.clearTimeout(timer);
  }, [login]);

  return <div className="sl-form">
    <h3>小米账号</h3>
    <p>{readError ? '暂时无法确认最新绑定状态，请稍后重新打开此页。'
      : accounts.length ? `已绑定 · ${accounts.map(account => account.name).join('、')}`
      : data ? '使用音箱所属的小米账号扫码，完成后即可在小米云播放页选择音箱。' : '正在读取绑定状态…'}</p>
    {login && <LoginCode login={login} onInvalid={() => { const attempt = attemptRef.current; if (attempt) void stopWaiting(attempt, '二维码图片无法显示，请重新获取。'); }} />}
    {progress && <p role="status">{progress}</p>}
    {(error || readError || pollError) && <p role="alert" className="hg-modal-danger-box">{error || pollError || readError}</p>}
    <div className="sl-row">
      <button className="hg-btn" type="button" disabled={busy || cancelling} onClick={() => {
        if (login) { const attempt = attemptRef.current; if (attempt) void stopWaiting(attempt); return; }
        void run(async () => {
          setProgress(''); setPollError('');
          const attempt = new BindingAttempt(accountId => post('auth/cancel', { accountId }));
          attemptRef.current = attempt;
          const code = await post<Login>('auth/qrcode');
          if (!code.accountId) throw new Error('扫码会话创建失败，请重试。');
          if (!attempt.attach(code.accountId)) return;
          const qrUrl = /^data:image\/(?:png|jpeg|gif);base64,./.test(code.qrUrl) ? code.qrUrl : '';
          const loginUrl = /^https:\/\/(?:[a-z0-9-]+\.)*account\.xiaomi\.com(?::443)?(?:[/?#][^\s\\]*)?$/i.test(code.loginUrl)
            ? code.loginUrl : '';
          if (!qrUrl && !loginUrl) {
            await attempt.cancel();
            if (attemptRef.current !== attempt) return;
            attemptRef.current = null;
            throw new Error('无法获取有效的二维码，请重试。');
          }
          setLogin({ accountId: code.accountId, qrUrl, loginUrl }); setProgress('等待扫码…');
        });
      }}>{login ? '取消绑定流程' : cancelling ? '正在核对…' : busy ? '正在获取二维码…' : pollError || error ? '重新获取二维码'
          : accounts.length ? '绑定其他账号' : '绑定小米账号'}</button>
    </div>
  </div>;
}
