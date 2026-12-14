import { useEffect, useRef, useState } from 'react';
import type { UpsSnapshot } from '../lib/deviceManagerState';
import { HyperGlassIcon, type HyperGlassIconName } from './HyperGlassIcon';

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

type Tone = 'neutral' | 'success' | 'warning' | 'error';
const WINDOWS_STATUS = {
  checking: { label: '检查连接中', tone: 'neutral', hint: '正在向设备管家确认这台电脑的授权。' },
  unpaired: { label: '待授权', tone: 'warning', hint: '复制本机配对码，在浏览器的局域网设备管家中展开「Windows 断电监测授权」并粘贴。' },
  connected: { label: '已连接', tone: 'success', hint: '正在通过局域网读取 UPS 供电状态和关机倒计时。请保持此窗口打开。' },
  retrying: { label: '正在重试', tone: 'warning', hint: '暂时无法读取监测数据。请确认电脑可以访问 NAS 的局域网 HTTPS 地址，且证书已受信任。' },
  unavailable: { label: '配对码不可用', tone: 'error', hint: '无法取得本机配对码，请从 Windows 官方客户端重新打开设备管家。' },
  paused: { label: '已暂停', tone: 'neutral', hint: '本机已暂停只读监测，启用连接后会重新检查授权。' },
  hidden: { label: '窗口已隐藏', tone: 'neutral', hint: '窗口隐藏期间已暂停采样，返回后自动恢复。' },
} as const;

function MonitorSummary({ title, icon, badge, tone }: {
  title: string; icon: HyperGlassIconName; badge: string; tone: Tone;
}) {
  const pill = { neutral: 'neutral', success: 'ok', warning: 'warn', error: 'danger' }[tone];
  return (
    <summary className="hg-ups-monitor-summary">
      <span className="hg-dm-section-icon hg-ups-monitor-icon" aria-hidden="true"><HyperGlassIcon name={icon} size={18} /></span>
      <span className="hg-dm-panel-title hg-ups-monitor-title">{title}</span>
      <span className={`hg-dm-status-pill hg-pill-${pill} hg-ups-monitor-badge`} data-tone={tone}>{badge}</span>
      <HyperGlassIcon name="chevron-down" size={16} className="hg-ups-monitor-chevron" />
    </summary>
  );
}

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
  const [connection, setConnection] = useState<keyof typeof WINDOWS_STATUS>('checking');
  const codeInput = useRef<HTMLInputElement>(null);
  const [copyHint, setCopyHint] = useState('');
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    setConnection('checking');
    setCopyHint('');
    try {
      const api = new URL(apiRoot, window.location.href);
      if (api.protocol !== 'https:') throw new Error();
      const owner = api.pathname.match(/^\/plugin\/u?(\d+)\//)?.[1];
      if (!owner) throw new Error();
      const storageKey = `devicemanager.ups-monitor.${api.origin}.${owner}`;
      let id = localStorage.getItem(storageKey);
      if (!id || !CLIENT_ID.test(id)) {
        id = Array.from(crypto.getRandomValues(new Uint8Array(16)), (v) => v.toString(16).padStart(2, '0')).join('');
        try {
          localStorage.setItem(storageKey, id);
        } catch {
          // Storage quota/privacy errors shouldn't block monitoring.
        }
      }
      setPaused(localStorage.getItem(storageKey + '.paused') === '1');
      setIdentity({ id, storageKey });
    } catch {
      setIdentity(null);
      setConnection('unavailable');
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
              setConnection('unpaired');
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
        setConnection('connected');
      } catch {
        if (current()) setConnection('retrying');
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
    try {
      localStorage.setItem(identity.storageKey + '.paused', paused ? '0' : '1');
    } catch {
      // Ignore storage persistence errors cleanly.
    }
    if (paused) setConnection('checking');
    setPaused(!paused);
  };
  const copyCode = async () => {
    if (!identity) return;
    try {
      await navigator.clipboard.writeText(identity.id);
      setCopyHint('已复制本机配对码。');
    } catch {
      codeInput.current?.focus();
      codeInput.current?.select();
      let copied = false;
      try { copied = document.execCommand('copy'); } catch { /* The selected code can be copied manually. */ }
      setCopyHint(copied ? '已复制本机配对码。' : '配对码已选中，请按 Ctrl+C 复制。');
    }
  };
  const status = WINDOWS_STATUS[identity && paused ? 'paused' : identity && hidden ? 'hidden' : connection];
  return (
    <details className="hg-dm-panel hg-ups-monitor">
      <MonitorSummary title="Windows 断电监测连接" icon="pc-sync" badge={status.label} tone={status.tone} />
      <div className="hg-ups-monitor-body">
        <p className="hg-ups-monitor-hint" role="status">{status.hint}</p>
        {identity && <>
          <div>
            <label className="hg-ups-monitor-label" htmlFor="ups-monitor-local-code">本机配对码</label>
            <div className="hg-ups-monitor-field-row">
              <input id="ups-monitor-local-code" className="hg-input hg-ups-monitor-input" readOnly ref={codeInput}
                value={identity.id} onFocus={(e) => e.currentTarget.select()} />
              <button type="button" className="hg-btn hg-btn-glass" onClick={() => void copyCode()}>
                <HyperGlassIcon name="copy" size={15} />复制配对码
              </button>
            </div>
          </div>
          {copyHint && <p className="hg-ups-monitor-feedback" role="status">{copyHint}</p>}
          <div className="hg-ups-monitor-actions">
            {!paused && <button type="button" className="hg-btn hg-btn-glass" onClick={() => {
              setConnection('checking');
              setRetry((n) => n + 1);
            }}><HyperGlassIcon name="refresh" size={15} />重新连接</button>}
            <button type="button" className="hg-btn hg-btn-glass" onClick={toggle}>
              <HyperGlassIcon name={paused ? 'play' : 'pause'} size={15} />{paused ? '启用连接' : '暂停连接'}
            </button>
          </div>
        </>}
      </div>
    </details>
  );
}

function LanUpsAuthorization({ apiRoot, sessionToken, csrfToken }: Props) {
  const [pairing, setPairing] = useState<Pairing | null>(null);
  const [clientId, setClientId] = useState('');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState<'authorize' | 'revoke' | null>(null);
  const [reload, setReload] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setError('');
    setNotice('');
    setPairing(null);
    fetch(apiRoot + '/pairing', { cache: 'no-store', credentials: 'same-origin', headers: nativeHeaders(sessionToken), signal: controller.signal })
      .then(async (response) => {
        const data = await response.json();
        if (!response.ok || data?.ok !== true) throw new Error();
        if (!controller.signal.aborted) setPairing(data);
      })
      .catch(() => { if (!controller.signal.aborted) setError('未能读取授权状态，请确认已登录局域网设备管家，再重新读取。'); });
    return () => controller.abort();
  }, [apiRoot, sessionToken, reload]);
  const update = async (action: 'authorize' | 'revoke') => {
    setBusy(action);
    setError('');
    setNotice('');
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
      setNotice(action === 'authorize'
        ? '授权已保存。请在 Windows 官方客户端重新打开设备管家，查看连接状态。'
        : '已撤销授权，该客户端的只读监测连接已失效。');
    } catch {
      setPairing(null);
      setError('未能确认授权结果，请重新读取当前状态后再试。');
    } finally { setBusy(null); }
  };
  const invalidCode = clientId !== '' && !CLIENT_ID.test(clientId);
  const sameClient = pairing?.paired && clientId === pairing.clientId;
  const canAuthorize = !busy && CLIENT_ID.test(clientId) && !sameClient;
  const badge = error ? '待核实' : !pairing ? '读取中' : pairing.paired ? '已授权' : '未授权';
  return (
    <details className="hg-dm-panel hg-ups-monitor">
      <MonitorSummary title="Windows 断电监测授权" icon="shield-check" badge={badge}
        tone={error ? 'warning' : pairing?.paired ? 'success' : 'neutral'} />
      <div className="hg-ups-monitor-body">
        {error && <div className="hg-ups-monitor-actions">
          <p className="hg-ups-monitor-feedback" data-tone="error" role="alert">{error}</p>
          <button type="button" className="hg-btn hg-btn-glass" onClick={() => setReload((n) => n + 1)}>
            <HyperGlassIcon name="refresh" size={15} />重新读取
          </button>
        </div>}
        {!pairing && !error && <p className="hg-ups-monitor-hint" role="status">正在读取当前授权…</p>}
        {pairing && <>
          <p className="hg-ups-monitor-hint">在 Windows 官方客户端打开设备管家，从「Windows 断电监测连接」复制本机配对码。授权后，这台电脑即可通过局域网读取 UPS 状态和关机倒计时。</p>
          {pairing.paired && <div className="hg-ups-monitor-current">
            <span className="hg-ups-monitor-label">当前授权客户端</span>
            <code>{pairing.clientId}</code>
          </div>}
          <form onSubmit={(event) => {
            event.preventDefault();
            if (canAuthorize) void update('authorize');
          }}>
            <label className="hg-ups-monitor-label" htmlFor="ups-monitor-client-id">Windows 客户端配对码</label>
            <div className="hg-ups-monitor-field-row">
              <input id="ups-monitor-client-id" className="hg-input hg-ups-monitor-input"
                autoComplete="off" spellCheck={false} autoCapitalize="none" disabled={busy !== null}
                placeholder="粘贴 32 位配对码" value={clientId} aria-invalid={invalidCode}
                aria-describedby={invalidCode || pairing.paired ? 'ups-monitor-code-hint' : undefined}
                onChange={(e) => setClientId(e.target.value.trim().toLowerCase())} />
              <button type="submit" className="hg-btn hg-btn-primary" disabled={!canAuthorize}>
                <HyperGlassIcon name="shield-check" size={15} />
                {busy === 'authorize' ? '正在授权…' : pairing.paired ? '更换授权客户端' : '授权此客户端'}
              </button>
            </div>
            {(invalidCode || pairing.paired) && <p id="ups-monitor-code-hint"
              className="hg-ups-monitor-hint" data-tone={invalidCode ? 'error' : undefined}>
              {invalidCode ? '请完整粘贴 32 位配对码，仅包含 0–9 和 a–f。'
                : sameClient ? '此客户端已获授权。如需重新绑定，请先撤销授权。'
                : '授权新的配对码后，原客户端的只读监测连接将失效。'}
            </p>}
          </form>
          {pairing.paired && <div className="hg-ups-monitor-actions">
            <button type="button" className="hg-btn hg-btn-danger-subtle" disabled={busy !== null}
              onClick={() => void update('revoke')}>{busy === 'revoke' ? '正在撤销…' : '撤销授权'}</button>
          </div>}
          {notice && <p className="hg-ups-monitor-feedback" data-tone="success" role="status">{notice}</p>}
        </>}
      </div>
    </details>
  );
}

export function UpsMonitorConnection(props: Props) {
  return props.desktop ? <WindowsUpsConnection {...props} /> : <LanUpsAuthorization {...props} />;
}
