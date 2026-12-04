import { useEffect, useMemo, useState } from 'react';
import { encodeQrMatrix } from '../../lib/qrSvg';
import { post, useAction, useRead } from './client';

interface Login { accountId: string; loginUrl: string; qrUrl: string }

function LoginCode({ login }: { login: Login }) {
  const image = /^data:image\/(?:png|jpeg|gif);base64,/.test(login.qrUrl);
  const link = /^https:\/\//i.test(login.loginUrl) ? login.loginUrl : '';
  const matrix = useMemo(() => !image && link ? encodeQrMatrix(link) : null, [image, link]);
  return <div className="sl-login">
    {image ? <img className="sl-qr" src={login.qrUrl} alt="小米账号授权二维码" /> :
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

export function SongloftAccounts({ revision, openMusic }: { revision: number; openMusic: () => void }) {
  const [changes, setChanges] = useState(0);
  const { data, error: readError } = useRead<{ accounts: { id: string; name: string; loggedIn: boolean }[] }>('accounts', revision + changes);
  const [login, setLogin] = useState<Login | null>(null);
  const [progress, setProgress] = useState('');
  const [pollError, setPollError] = useState('');
  const { error, busy, run } = useAction();
  const accounts = data?.accounts.filter(account => account.loggedIn) || [];

  useEffect(() => {
    if (!login) return;
    const controller = new AbortController();
    let timer: number;
    const poll = async () => {
      try {
        const result = await post<{ state: string; message: string }>('auth/poll', { accountId: login.accountId }, controller.signal);
        if (controller.signal.aborted) return;
        if (result.state === 'success') {
          setLogin(null); setProgress('小米账号已绑定。'); setChanges(n => n + 1);
        } else if (result.state === 'waiting' || result.state === 'scanned') {
          setProgress(result.message || (result.state === 'scanned' ? '已扫码，请在手机上确认。' : '等待扫码…'));
          timer = window.setTimeout(poll, 1800);
        } else {
          setPollError(result.message || '二维码已失效，请重新绑定。'); setLogin(null); setProgress('');
        }
      } catch (e) {
        if (!controller.signal.aborted) { setPollError(e instanceof Error ? e.message : '登录失败，请重试。'); setLogin(null); setProgress(''); }
      }
    };
    timer = window.setTimeout(poll, 1000);
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [login]);

  return <section className="sl-card">
    <h2>小米账号</h2>
    <p>{accounts.length ? `已绑定 · ${accounts.map(account => account.name).join('、')}`
      : data ? '使用音箱所属的小米账号扫码，完成后即可在点歌页选择音箱。' : '正在读取绑定状态…'}</p>
    {login ? <LoginCode login={login} /> : null}
    {progress && <p role="status">{progress}</p>}
    {(error || readError || pollError) && <p role="alert" className="hg-modal-danger-box">{error || pollError || readError}</p>}
    <div className="sl-row">
      {accounts.length > 0 && <button className="hg-btn hg-btn-primary" type="button" onClick={openMusic}>去点歌</button>}
      <button className="hg-btn" type="button" disabled={busy} onClick={() => {
        if (login) { setLogin(null); setProgress(''); return; }
        void run(async () => {
          setProgress(''); setPollError('');
          const code = await post<Login>('auth/qrcode');
          setLogin(code); setProgress('等待扫码…');
        });
      }}>{login ? '取消绑定流程' : busy ? '正在获取二维码…' : accounts.length ? '绑定其他账号' : '绑定小米账号'}</button>
    </div>
  </section>;
}
