import React, { useEffect, useRef, useState } from 'react';
import { AdaptivePicker } from '../components/AdaptivePicker';
import { HyperGlassNumberInput } from '../components/HyperGlassNumberInput';
import { HyperGlassPasswordInput } from '../components/HyperGlassPasswordInput';
import { useToast } from '../components/NotificationCenterProvider';
import { copyTextToClipboard } from '../lib/clipboard';
import { resolveWorkbenchRuntimeContext, workbenchApiGet, workbenchApiPost } from '../lib/workbenchClient';
import type { AdaptivePickerOption } from '../lib/pluginWorkbenches';

interface Remote {
  mode: 'off' | 'ddns' | 'frp';
  publicHost: string;
  publicPort: number;
  provider: 'duckdns' | 'cloudflare';
  family: 'ipv4' | 'ipv6';
  zoneId: string;
  serverHost: string;
  serverPort: number;
  hasToken: boolean;
  status: string;
  message: string;
  url: string;
  updatedAt: number;
}

const defaults: Remote = {
  mode: 'off', publicHost: '', publicPort: 443, provider: 'duckdns', family: 'ipv4',
  zoneId: '', serverHost: '', serverPort: 7000, hasToken: false, status: 'off', message: '', url: '', updatedAt: 0,
};

const modeOptions: readonly AdaptivePickerOption<Remote['mode']>[] = [
  { value: 'off', label: '关闭' },
  { value: 'ddns', label: 'DDNS 域名直连' },
  { value: 'frp', label: 'frp 内网穿透' },
];
const providerOptions: readonly AdaptivePickerOption<Remote['provider']>[] = [
  { value: 'duckdns', label: 'Duck DNS' },
  { value: 'cloudflare', label: 'Cloudflare DNS' },
];
const familyOptions: readonly AdaptivePickerOption<Remote['family']>[] = [
  { value: 'ipv4', label: 'IPv4（A）' },
  { value: 'ipv6', label: 'IPv6（AAAA）' },
];

const labels: Record<string, string> = {
  off: '已关闭', waiting: '等待共享', updating: '正在更新 DNS', published: 'DNS 已更新',
  connecting: '连接中', connected: '隧道已连接', error: '需要处理',
};

export function WebdavRemotePanel() {
  const [saved, setSaved] = useState<Remote | null>(null);
  const [form, setForm] = useState<Remote>(defaults);
  const [token, setToken] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [retry, setRetry] = useState(0);
  const toast = useToast();
  const sequence = useRef(0);
  const addressRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    const ctx = resolveWorkbenchRuntimeContext('webdav');
    if (!ctx) {
      setError('请从插件市场打开 WebDAV 工作台后重试。');
      return;
    }
    const controller = new AbortController();
    let first = true;
    let inFlight = false;
    const refresh = async () => {
      if (inFlight || document.hidden) return;
      inFlight = true;
      const request = sequence.current;
      try {
        const result = await workbenchApiGet<{ remote: Remote }>(ctx, '/api/remote', { signal: controller.signal });
        if (controller.signal.aborted || request !== sequence.current) return;
        if (!result.ok || !result.data?.remote) {
          setError(result.error || '无法读取远程访问状态。');
          return;
        }
        setSaved(result.data.remote);
        if (first) {
          setForm(result.data.remote);
          setError('');
          first = false;
        }
      } finally {
        inFlight = false;
      }
    };
    void refresh();
    const interval = window.setInterval(() => void refresh(), 6000);
    return () => { controller.abort(); window.clearInterval(interval); };
  }, [retry]);

  const change = <K extends keyof Remote,>(key: K, value: Remote[K]) => {
    setForm(current => ({ ...current, [key]: value }));
    setError('');
  };

  const save = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!saved || busy) return;
    setError('');
    const ctx = resolveWorkbenchRuntimeContext('webdav');
    if (!ctx) return;
    sequence.current++;
    setBusy(true);
    try {
      const { mode, publicHost, publicPort, provider, family, zoneId, serverHost, serverPort } = form;
      const result = await workbenchApiPost<{ remote: Remote }>(ctx, '/api/remote',
        { mode, publicHost, publicPort, provider, family, zoneId, serverHost, serverPort, token });
      if (!result.ok || !result.data?.remote) {
        setError(result.error || '保存远程访问设置失败。');
        return;
      }
      sequence.current++;
      setSaved(result.data.remote);
      setForm(result.data.remote);
      setToken('');
      toast('远程访问设置已保存。');
    } finally {
      setBusy(false);
    }
  };

  const field = (title: string, control: React.ReactNode) =>
    <label style={{ display: 'grid', gap: 4, minWidth: 0 }}><span className="hg-field-label">{title}</span>{control}</label>;
  const pickerField = (title: string, id: string, picker: React.ReactNode) =>
    <div style={{ display: 'grid', gap: 4, minWidth: 0 }}><label className="hg-field-label" htmlFor={id}>{title}</label>{picker}</div>;

  const pillTone =
    saved?.status === 'published' || saved?.status === 'connected'
      ? 'hg-pill-ok'
      : saved?.status === 'error'
        ? 'hg-pill-danger'
        : saved?.status === 'waiting'
          ? 'hg-pill-warn'
          : saved?.status === 'updating' || saved?.status === 'connecting'
            ? 'hg-pill-system'
            : 'hg-pill-neutral';

  return <section className="hg-dm-panel" aria-label="远程访问">
    <div className="hg-dm-panel-head">
      <h2 className="hg-dm-panel-title">远程访问</h2>
      {saved && <span className={`hg-dm-status-pill ${pillTone}`}>{labels[saved.status] || saved.status}</span>}
    </div>
    <form onSubmit={save} style={{ display: 'grid', gap: 14 }}>
      <fieldset disabled={!saved || busy} style={{ border: 0, padding: 0, margin: 0, display: 'grid', gap: 12, minWidth: 0 }}>
        {pickerField('连接方式', 'dav-remote-mode', <AdaptivePicker<Remote['mode']> id="dav-remote-mode"
          sheetTitle="选择连接方式" variant="dual-line" options={modeOptions} value={form.mode}
          onChange={mode => { change('mode', mode); setToken(''); }} />)}
        {form.mode === 'off' && <p className="hg-field-hint">关闭后会停止隧道和域名更新。若设置过路由器端口转发或 IPv6 入站规则，请在路由器上撤销规则以关闭公网直连。</p>}
        {form.mode !== 'off' && <>
          <p className="hg-field-hint">{form.mode === 'ddns'
            ? '需有可入站的公网 IPv4，或 NAS 和客户端均支持公网 IPv6。IPv4 需在路由器上将对外端口转发至 HTTPS 共享端口；IPv6 需放行该端口并填写 NAS 实际监听的端口。运营商 CGNAT 用户可选择 frp。'
            : '请先在公网服务器上运行 frps，允许 TCP 隧道使用指定的对外端口，并放行服务器防火墙。访问域名应解析到这台服务器。'}</p>
          <p className="hg-field-hint">先在「局域网共享」导入匹配访问域名的 HTTPS 证书链和私钥，并启用共享。远程客户端使用同一组 WebDAV 账号和权限。</p>
          <div style={{ display: 'grid', gap: 10, gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 180px), 1fr))' }}>
            {field('访问域名', <input className="hg-input" required autoCapitalize="none" spellCheck={false}
              placeholder={form.mode === 'ddns' && form.provider === 'duckdns' ? 'my-nas.duckdns.org' : 'dav.example.com'}
              value={form.publicHost} onChange={e => change('publicHost', e.target.value)} />)}
            {pickerField('对外 HTTPS 端口', 'dav-remote-public-port', <HyperGlassNumberInput id="dav-remote-public-port"
              min={1} max={65535} required stepper={false}
              value={form.publicPort || ''} onChange={v => change('publicPort', Number(v))} />)}
            {form.mode === 'ddns' ? <>
              {pickerField('DDNS 服务商', 'dav-remote-provider', <AdaptivePicker<Remote['provider']> id="dav-remote-provider"
                sheetTitle="选择 DDNS 服务商" variant="dual-line" options={providerOptions} value={form.provider}
                onChange={provider => { change('provider', provider); setToken(''); }} />)}
              {pickerField('更新记录', 'dav-remote-family', <AdaptivePicker<Remote['family']> id="dav-remote-family"
                sheetTitle="选择更新记录" variant="dual-line" options={familyOptions} value={form.family}
                onChange={family => change('family', family)} />)}
              {form.provider === 'cloudflare' && field('Cloudflare Zone ID', <input className="hg-input" required
                value={form.zoneId} onChange={e => change('zoneId', e.target.value)} />)}
            </> : <>
              {field('frps 服务器地址', <input className="hg-input" required placeholder="frps.example.com"
                value={form.serverHost} onChange={e => change('serverHost', e.target.value)} />)}
              {pickerField('frps 控制端口', 'dav-remote-server-port', <HyperGlassNumberInput id="dav-remote-server-port"
                required min={1} max={65535} stepper={false}
                value={form.serverPort || ''} onChange={v => change('serverPort', Number(v))} />)}
            </>}
          </div>
          {pickerField(form.mode === 'frp' ? 'frps 认证令牌' : 'DDNS 令牌', 'dav-remote-token', <HyperGlassPasswordInput id="dav-remote-token" className="hg-input"
            autoComplete="new-password" value={token} onChange={e => setToken(e.target.value)}
            revealLabel="显示令牌" hideLabel="隐藏令牌"
            placeholder={saved?.hasToken ? '同一服务留空沿用；切换服务时请重新填写' : '输入令牌'} />)}
          {form.mode === 'ddns' && form.provider === 'cloudflare' && <p className="hg-field-hint">令牌需要该区域的 DNS 编辑权限。请使用专用的 DNS only 域名。</p>}
        </>}
        <div><button type="submit" className="hg-btn hg-btn-primary">{busy ? '正在保存…' : '保存远程访问设置'}</button></div>
      </fieldset>
      {error && <div role="alert" className="hg-modal-danger-box">{error}{!saved && <button type="button" className="hg-btn" onClick={() => setRetry(x => x + 1)}>重试</button>}</div>}
      {saved?.message && <div role="status" className="hg-modal-info-box">{saved.message}</div>}
      {saved?.url && <>
        {field('客户端连接地址', <input className="hg-input" ref={addressRef} readOnly value={saved.url} onFocus={e => e.target.select()} />)}
        <div><button type="button" className="hg-btn" onClick={async () => {
          const copied = await copyTextToClipboard(saved.url, { focusAnchor: addressRef.current });
          if (copied) {
            toast('已复制连接地址。');
          } else {
            addressRef.current?.focus();
            addressRef.current?.select();
            toast('已选中，请手动复制地址。');
          }
        }}>复制地址</button></div>
        <p className="hg-field-hint">用手机关闭 Wi-Fi，在 WebDAV 客户端打开该地址，登录后读取一个文件，即可确认外网访问。</p>
      </>}
    </form>
  </section>;
}
