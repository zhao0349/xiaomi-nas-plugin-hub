import { useEffect, useMemo, useRef, useState } from 'react';
import { encodeQrMatrix } from '../../lib/qrSvg';
import { post, useAction, useRead } from './client';

interface Login { accountId: string; loginUrl: string; qrUrl: string }

function cancelLogin(accountId: string) {
  // The engine also expires abandoned sessions if the workbench goes offline.
  void post('auth/cancel', { accountId }).catch(() => {});
}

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

export function SongloftAccounts({ revision, onBound }: { revision: number; onBound: () => void }) {
  const [changes, setChanges] = useState(0);
  const { data, error: readError } = useRead<{ accounts: { id: string; name: string; loggedIn: boolean }[] }>('accounts', revision + changes);
  const [login, setLogin] = useState<Login | null>(null);
  const mounted = useRef(true);
  const [progress, setProgress] = useState('');
  const [pollError, setPollError] = useState('');
  const { error, busy, run } = useAction();
  const accounts = data?.accounts.filter(account => account.loggedIn) || [];

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  useEffect(() => {
    if (!login) return;
    const controller = new AbortController();
    let timer: number;
    let finished = false;
    const poll = async () => {
      try {
        const result = await post<{ state: string; message: string }>('auth/poll', { accountId: login.accountId }, controller.signal);
        if (controller.signal.aborted) return;
        if (result.state === 'success') {
          finished = true;
          setLogin(null); setProgress('小米账号已绑定。'); setChanges(n => n + 1); onBound();
        } else if (result.state === 'waiting' || result.state === 'scanned') {
          setProgress(result.message || (result.state === 'scanned' ? '已扫码，请在手机上确认。' : '等待扫码…'));
          timer = window.setTimeout(poll, 1800);
        } else {
          finished = true;
          setPollError(result.message || '扫码未完成，请重新绑定。'); setLogin(null); setProgress('');
        }
      } catch (e) {
        if (!controller.signal.aborted) { setPollError(e instanceof Error ? e.message : '登录失败，请重试。'); setLogin(null); setProgress(''); }
      }
    };
    timer = window.setTimeout(poll, 1000);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
      if (!finished) cancelLogin(login.accountId);
    };
  }, [login]);

  return <div className="sl-form">
    <h3>小米账号</h3>
    <p>{accounts.length ? `已绑定 · ${accounts.map(account => account.name).join('、')}`
      : data ? '使用音箱所属的小米账号扫码，完成后即可在小米云播放页选择音箱。' : readError ? '暂时无法读取绑定状态。' : '正在读取绑定状态…'}</p>
    {login && <LoginCode login={login} onInvalid={() => {
      setLogin(null); setProgress(''); setPollError('二维码图片无法显示，请重新获取。');
    }} />}
    {progress && <p role="status">{progress}</p>}
    {(error || readError || pollError) && <p role="alert" className="hg-modal-danger-box">{error || pollError || readError}</p>}
    <div className="sl-row">
      <button className="hg-btn" type="button" disabled={busy} onClick={() => {
        if (login) { setLogin(null); setProgress(''); return; }
        void run(async () => {
          setProgress(''); setPollError('');
          const code = await post<Login>('auth/qrcode');
          if (!code.accountId) throw new Error('扫码会话创建失败，请重试。');
          if (!mounted.current) { cancelLogin(code.accountId); return; }
          const qrUrl = /^data:image\/(?:png|jpeg|gif);base64,./.test(code.qrUrl) ? code.qrUrl : '';
          const loginUrl = /^https:\/\/(?:[a-z0-9-]+\.)*account\.xiaomi\.com(?::443)?(?:[/?#][^\s\\]*)?$/i.test(code.loginUrl)
            ? code.loginUrl : '';
          if (!qrUrl && !loginUrl) {
            cancelLogin(code.accountId);
            throw new Error('无法获取有效的二维码，请重试。');
          }
          setLogin({ accountId: code.accountId, qrUrl, loginUrl }); setProgress('等待扫码…');
        });
      }}>{login ? '取消绑定流程' : busy ? '正在获取二维码…' : pollError || error ? '重新获取二维码'
          : accounts.length ? '绑定其他账号' : '绑定小米账号'}</button>
    </div>
  </div>;
}
