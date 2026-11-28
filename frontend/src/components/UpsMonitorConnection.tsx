import { useEffect, useState } from 'react';
import type { UpsSnapshot } from '../lib/deviceManagerState';

type UpsReading = { sampledAtMs: number; ups: UpsSnapshot };
type Pairing = { paired: boolean; clientId?: string };
type MonitorTicket = { origin: string; key: string; expiresAt: number };

interface Props {
  desktop: boolean;
  apiRoot: string;
  sessionToken: string;
  csrfToken: string;
  hidden: boolean;
  onReading: (sample: UpsReading) => void;
}

const CLIENT_ID = /^[a-f0-9]{32}$/;

export function monitorSampleUrl(origin: string): string {
  const url = new URL(origin);
  if (url.protocol !== 'https:' || url.origin !== origin) throw new Error('需要已授权的 NAS HTTPS 地址');
  return url.origin + '/api/ups-monitor/sample';
}

function nativeHeaders(sessionToken: string): Record<string, string> {
  return sessionToken ? { Accept: 'application/json', 'X-DeviceManager-Session': sessionToken } : { Accept: 'application/json' };
}

function WindowsUpsConnection({ apiRoot, sessionToken, hidden, onReading }: Props) {
  // The desktop renderer shares file:// storage. Store only a public identifier and a user preference.
  const [identity, setIdentity] = useState<{ id: string; storageKey: string } | null>(null);
  const [paused, setPaused] = useState(false);
  const [message, setMessage] = useState('正在检查配对');
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    try {
      const api = new URL(apiRoot, window.location.href);
      if (api.protocol !== 'https:') throw new Error();
      const owner = api.pathname.match(/^\/plugin\/u?(\d+)\//)?.[1];
      if (!owner) throw new Error();
      const storageKey = `devicemanager.ups-monitor.${api.origin}.${owner}`;
      let id = localStorage.getItem(storageKey);
      if (!id || !CLIENT_ID.test(id)) {
        id = Array.from(crypto.getRandomValues(new Uint8Array(16)), (v) => v.toString(16).padStart(2, '0')).join('');
        localStorage.setItem(storageKey, id);
      }
      setPaused(localStorage.getItem(storageKey + '.paused') === '1');
      setIdentity({ id, storageKey });
    } catch {
      setIdentity(null);
      setMessage('无法保存这台客户端的配对标识，请从官方桌面重新打开设备管家。');
    }
  }, [apiRoot]);

  useEffect(() => {
    if (!identity || paused) return;
    // Keep the ticket only in this mounted plugin. A hidden window pauses requests without losing its ticket.
    let ticket: MonitorTicket | null = null;
    let renewAt = 0;
    let request: AbortController | null = null;
    let nextPoll: number | undefined;
    let stopped = false;
    let generation = 0;
    const read = async (url: string, init: RequestInit) => {
      const controller = new AbortController();
      request = controller;
      const timeout = window.setTimeout(() => controller.abort(), 4500);
      try {
        const response = await fetch(url, { ...init, cache: 'no-store', redirect: 'error', signal: controller.signal });
        return { response, data: await response.json() };
      } finally {
        window.clearTimeout(timeout);
        if (request === controller) request = null;
      }
    };
    const poll = async () => {
      if (stopped || document.hidden || request) return;
      const round = generation;
      const current = () => !stopped && round === generation;
      let delay = 1000;
      try {
        const now = Date.now();
        if (now >= renewAt) {
          renewAt = now + 15000;
          try {
            const { response, data } = await read(apiRoot + '/monitor-ticket?clientId=' + identity.id, {
              credentials: 'same-origin', headers: nativeHeaders(sessionToken),
            });
            if (!current()) return;
            if (data?.errorCode === 'UPS_MONITOR_NOT_PAIRED') {
              ticket = null;
              setMessage('尚未授权此客户端。在局域网设备管家中输入下方配对码即可授权。');
              delay = 15000;
              return;
            }
            if (!response.ok || data?.ok !== true || typeof data.key !== 'string' || !Number.isFinite(data.expiresAt)) throw new Error();
            monitorSampleUrl(data.origin);
            ticket = { origin: data.origin, key: data.key, expiresAt: data.expiresAt };
            renewAt = now + Math.max(15000, Math.min(600000, (data.expiresAt * 1000 - now) - 300000));
          } catch {
            if (!ticket || ticket.expiresAt * 1000 <= Date.now()) throw new Error();
          }
        }
        if (!current()) return;
        if (!ticket || ticket.expiresAt * 1000 <= Date.now()) {
          setMessage('等待设备管家确认配对');
          return;
        }
        const { response, data } = await read(monitorSampleUrl(ticket.origin), {
          mode: 'cors', credentials: 'omit', referrerPolicy: 'no-referrer',
          headers: { 'X-UPS-Monitor-Key': ticket.key },
        });
        if (!current()) return;
        if (!response.ok || data?.ok !== true || !Number.isFinite(data.sampledAtMs) || !data.ups) {
          if (response.status === 401 || response.status === 403) { ticket = null; renewAt = 0; }
          throw new Error();
        }
        onReading({ sampledAtMs: data.sampledAtMs, ups: data.ups });
        setMessage('已连接 · 正在读取 NAS 的 UPS 状态');
      } catch {
        if (current()) setMessage('连接暂不可用，正在重试。请确认 NAS 局域网地址可达、证书已受信任。');
        delay = 2000;
      } finally {
        if (current() && !document.hidden) nextPoll = window.setTimeout(poll, delay);
      }
    };
    const onVisibility = () => {
      generation++;
      window.clearTimeout(nextPoll);
      request?.abort();
      request = null;
      if (!document.hidden) void poll();
    };
    document.addEventListener('visibilitychange', onVisibility);
    void poll();
    return () => {
      stopped = true;
      ticket = null;
      document.removeEventListener('visibilitychange', onVisibility);
      window.clearTimeout(nextPoll);
      request?.abort();
    };
  }, [apiRoot, sessionToken, identity, paused, retry, onReading]);

  const toggle = () => {
    if (!identity) return;
    localStorage.setItem(identity.storageKey + '.paused', paused ? '0' : '1');
    setPaused(!paused);
  };
  return (
    <details className="hg-dm-panel">
      <summary>Windows 断电监测连接</summary>
      <p role="status">{paused ? '已断开此客户端的局域网监测' : hidden ? '窗口已隐藏，采样已暂停' : message}</p>
      {identity && <>
        <p><label>本机配对码　<input readOnly value={identity.id} size={32} onFocus={(e) => e.currentTarget.select()} /></label></p>
        {!paused && <button type="button" className="hg-btn hg-btn-glass" onClick={() => setRetry((n) => n + 1)}>重新连接</button>}
        <button type="button" className="hg-btn hg-btn-glass" onClick={toggle}>{paused ? '启用此连接' : '断开此连接'}</button>
      </>}
    </details>
  );
}

function LanUpsAuthorization({ apiRoot, sessionToken, csrfToken }: Props) {
  const [pairing, setPairing] = useState<Pairing | null>(null);
  const [clientId, setClientId] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    fetch(apiRoot + '/pairing', { cache: 'no-store', credentials: 'same-origin', headers: nativeHeaders(sessionToken), signal: controller.signal })
      .then(async (response) => {
        const data = await response.json();
        if (!response.ok || data?.ok !== true) throw new Error();
        if (!controller.signal.aborted) setPairing(data);
      })
      .catch(() => { if (!controller.signal.aborted) setError('无法取得配对状态'); });
    return () => controller.abort();
  }, [apiRoot, sessionToken]);
  const update = async (action: 'authorize' | 'revoke') => {
    setBusy(true);
    setError('');
    try {
      const response = await fetch(apiRoot + '/pairing', {
        method: 'POST', credentials: 'same-origin', cache: 'no-store', redirect: 'error',
        headers: { ...nativeHeaders(sessionToken), 'X-CSRF-Token': csrfToken, 'Content-Type': 'application/json' },
        body: JSON.stringify(action === 'authorize' ? { action, clientId } : { action }),
      });
      const data = await response.json();
      if (!response.ok || data?.ok !== true) throw new Error();
      setPairing(data);
      setClientId('');
    } catch {
      setError('未能更新授权，请刷新后重试。');
    } finally { setBusy(false); }
  };
  return (
    <details className="hg-dm-panel">
      <summary>Windows 断电监测授权</summary>
      {error && <p role="alert">{error}</p>}
      {pairing && <>
        <p>{pairing.paired ? <>已授权的客户端　<code>{pairing.clientId}</code>。更换客户端会撤销旧授权。</> : '授权后，Windows 官方客户端可以在断电时继续读取 UPS 供电状态和倒计时。'}</p>
        <label>Windows 设备管家页面上的本机配对码　<input autoComplete="off" spellCheck={false} maxLength={32} value={clientId} onChange={(e) => setClientId(e.target.value.trim().toLowerCase())} /></label>
        <button type="button" className="hg-btn hg-btn-glass" disabled={busy || !CLIENT_ID.test(clientId)}
          onClick={() => void update('authorize')}>授权此客户端</button>
        {pairing.paired && <button type="button" className="hg-btn hg-btn-glass" disabled={busy}
          onClick={() => void update('revoke')}>撤销授权</button>}
        {pairing.paired && <p>首次授权后，请重新打开 Windows 设备管家以载入连接设置。</p>}
      </>}
    </details>
  );
}

export function UpsMonitorConnection(props: Props) {
  return props.desktop ? <WindowsUpsConnection {...props} /> : <LanUpsAuthorization {...props} />;
}
