import { useCallback, useEffect, useId, useRef, useState } from 'react';
import { InlineConfirmPopover } from './InlineConfirmPopover';

interface Source {
  id: string;
  name: string;
  url: string;
  fingerprint: string;
  enabled: boolean;
  error?: string;
}
type RestrictedAction = 'disable' | 'remove';
export interface SourceConfirmation {
  id: string;
  action: RestrictedAction;
  trigger: HTMLButtonElement;
}

export function getMarketSourceActionAria(options: {
  sourceId: string;
  sourceEnabled: boolean;
  developerEnabled: boolean;
  confirmation: Pick<SourceConfirmation, 'id' | 'action'> | null;
  removeId: string;
}): {
  toggleHasPopup: 'dialog' | undefined;
  toggleExpanded: boolean | undefined;
  removeHasPopup: 'dialog' | undefined;
  removeExpanded: boolean;
} {
  const disableUsesDialog = options.sourceEnabled && !options.developerEnabled;
  const removeUsesDialog = !options.developerEnabled;
  return {
    toggleHasPopup: disableUsesDialog ? 'dialog' : undefined,
    toggleExpanded: disableUsesDialog
      ? options.confirmation?.id === options.sourceId && options.confirmation.action === 'disable'
      : undefined,
    removeHasPopup: removeUsesDialog ? 'dialog' : undefined,
    removeExpanded: removeUsesDialog
      ? options.confirmation?.id === options.sourceId && options.confirmation.action === 'remove'
      : options.removeId === options.sourceId,
  };
}
interface Props {
  hubUrl: (path: string) => string;
  buildHeaders: (json: boolean, csrf: boolean) => Record<string, string>;
  onAuthExpired: (message: string) => void;
  refresh: () => void;
  action: string;
  setAction: (action: string) => void;
  disabled: boolean;
  developerEnabled: boolean;
  refreshMode: () => Promise<'DISABLED' | 'PENDING' | 'ENABLED' | null>;
}

export function MarketSourcesPanel({
  hubUrl, buildHeaders, onAuthExpired, refresh, action, setAction, disabled, developerEnabled, refreshMode,
}: Props) {
  const [sources, setSources] = useState<Source[]>([]);
  const [url, setUrl] = useState('');
  const [candidate, setCandidate] = useState<Source | null>(null);
  const [removeId, setRemoveId] = useState('');
  const [confirmation, setConfirmation] = useState<SourceConfirmation | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const confirmTriggerRef = useRef<HTMLButtonElement | null>(null);
  const removeTrigger = useRef<HTMLButtonElement | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const popoverId = useId();
  const busy = loading || disabled;

  const request = useCallback(async (action: string, payload?: object, signal?: AbortSignal) => {
    const response = await fetch(hubUrl('api/sources' + (action ? '/' + action : '')), {
      credentials: 'same-origin', cache: 'no-store', signal,
      method: payload ? 'POST' : 'GET', headers: buildHeaders(!!payload, !!payload),
      body: JSON.stringify(payload),
    }).catch(err => {
      if (signal?.aborted) throw err;
      throw new Error('无法连接社区市场。请检查手机与 NAS 的连接后重试。');
    });
    const result = await response.json().catch(() => null) as {ok: boolean; error?: string; errorCode?: string; source?: Source; sources?: Source[]} | null;
    if (!response.ok || !result?.ok) {
      const messages: Record<number, string> = {
        401: '会话已过期，请重新登录。',
        503: '社区市场服务暂时不可用，请稍后重新打开「自定义安装」。',
        504: '社区市场响应超时，请重新打开「自定义安装」核对软件源状态后再重试。',
      };
      const message = result?.error || messages[response.status] || `软件源请求失败（HTTP ${response.status}），请重新打开「自定义安装」后重试。`;
      if (response.status === 401) onAuthExpired(message);
      if (result?.errorCode === 'DEVELOPER_MODE_REQUIRED') void refreshMode();
      throw new Error(message);
    }
    return result;
  }, [hubUrl, buildHeaders, onAuthExpired, refreshMode]);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    request('', undefined, controller.signal).then(result => {
      if (!controller.signal.aborted) setSources(result.sources || []);
    }).catch(err => {
      if (!controller.signal.aborted) setError(String(err.message || err));
    }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [request]);

  async function run(action: string, payload: object) {
    setAction(action);
    setError('');
    try {
      const result = await request(action, payload);
      if (result.source) setCandidate(result.source);
      if (result.sources) {
        setSources(result.sources);
        setRemoveId('');
        setConfirmation(null);
        if (removeId) requestAnimationFrame(() => {
          const trigger = removeTrigger.current;
          (trigger?.isConnected && !trigger.disabled ? trigger : heading.current)?.focus();
        });
        if (action === 'add') { setCandidate(null); setUrl(''); }
        refresh();
      }
    } catch (err) { setError(err instanceof Error ? err.message : '软件源操作失败。'); }
    finally { setAction(''); }
  }

  async function changeSource(action: RestrictedAction, id: string, trigger: HTMLButtonElement) {
    if (developerEnabled) {
      setAction('check-mode');
      const state = await refreshMode();
      setAction('');
      if (!state) {
        setError('无法核对开发者模式状态，请重试。');
        return;
      }
      if (state === 'ENABLED') {
        await run(action, {id});
        return;
      }
    }
    setRemoveId('');
    setError('');
    confirmTriggerRef.current = trigger;
    setConfirmation({id, action, trigger});
  }

  return <section aria-labelledby="hg-custom-sources-title" className="hg-custom-install-section hg-sources">
      <h3 id="hg-custom-sources-title" ref={heading} tabIndex={-1} className="hg-pref-section-title">自定义源</h3>
      {!developerEnabled && <p className="hg-sources-hint">添加或重新启用软件源需要开启开发者模式。已启用的源可继续使用，也可停用或移除。</p>}
      {sources.map(source => {
        const actionAria = getMarketSourceActionAria({
          sourceId: source.id,
          sourceEnabled: source.enabled,
          developerEnabled,
          confirmation,
          removeId,
        });
        const badgeLabel = source.id === 'official' ? '内置源' : source.enabled ? '已启用' : '已停用';
        const badgeTone = source.id === 'official' || source.enabled ? 'hg-pill-ok' : 'hg-pill-neutral';
        return <section key={source.id} className="hg-source-item">
        <div className="hg-source-item-head">
          <strong>{source.name}</strong>
          <span className={`hg-dm-status-pill ${badgeTone}`}>{badgeLabel}</span>
        </div>
        <small className="hg-source-url">{source.url}</small>
        <div className="hg-source-fp">
          <span className="hg-source-fp-label">SHA-256 指纹</span>
          <code className="hg-fingerprint-code">{source.fingerprint || '不可用'}</code>
        </div>
        {source.error && source.enabled && <p role="status">{source.error}</p>}
        {removeId === source.id && <>
          <p>移除后，已安装插件会保留，并停止从此源接收更新。</p>
          <div className="hg-source-actions">
            <button type="button" className="hg-btn hg-btn-glass" autoFocus disabled={busy} onClick={() => {
              setRemoveId('');
              requestAnimationFrame(() => removeTrigger.current?.focus());
            }}>取消</button>
            <button type="button" className="hg-btn hg-btn-danger" disabled={busy}
              onClick={() => { if (removeTrigger.current) void changeSource('remove', source.id, removeTrigger.current); }}>确认移除</button>
          </div>
        </>}
        <div className="hg-source-actions" hidden={removeId === source.id}>
          {source.enabled && <button type="button" className="hg-btn hg-btn-glass" disabled={busy || removeId === source.id}
            onClick={() => void run('refresh', {id: source.id})}>刷新清单</button>}
          {source.id !== 'official' && <>
            <button
              type="button"
              className="hg-btn hg-btn-glass"
              disabled={busy || removeId === source.id || (!source.enabled && !developerEnabled)}
              aria-haspopup={actionAria.toggleHasPopup}
              aria-expanded={actionAria.toggleExpanded}
              onClick={e => source.enabled ? void changeSource('disable', source.id, e.currentTarget) : void run('enable', {id: source.id})}
            >{source.enabled ? '停用' : '启用'}</button>
            <button
              type="button"
              className="hg-btn hg-btn-glass"
              disabled={busy || removeId === source.id}
              aria-haspopup={actionAria.removeHasPopup}
              aria-expanded={actionAria.removeExpanded}
              onClick={e => {
                removeTrigger.current = e.currentTarget;
                if (developerEnabled) setRemoveId(source.id);
                else void changeSource('remove', source.id, e.currentTarget);
              }}
            >移除</button>
          </>}
          <InlineConfirmPopover
            isOpen={confirmation?.id === source.id}
            layerId={`market-source-confirm-${popoverId}-${source.id}`}
            ariaLabel={`${confirmation?.action === 'disable' ? '停用' : '删除'}「${source.name}」`}
            className="hg-source-confirm"
            triggerRef={confirmTriggerRef}
            fallbackFocusRef={heading}
            disabled={busy}
            onDismiss={() => setConfirmation(null)}
          >
            {({ dismiss }) => (
              <>
                <p>{confirmation?.action === 'disable'
                  ? '检测到当前已关闭开发者模式，停用三方源后，若想重新启用，需先启用开发者模式，确认吗？'
                  : '检测到当前已关闭开发者模式，删除三方源后，若想重新添加，需先启用开发者模式，确认吗？'}</p>
                <div className="hg-install-confirm-actions">
                  <button
                    type="button"
                    className="hg-btn hg-btn-glass"
                    data-autofocus="true"
                    disabled={busy}
                    onClick={dismiss}
                  >取消</button>
                  <button
                    type="button"
                    className="hg-btn hg-btn-danger"
                    disabled={busy}
                    onClick={() => {
                      if (confirmation) void run(confirmation.action, {id: source.id});
                    }}
                  >{confirmation?.action === 'disable' ? '确认停用' : '确认删除'}</button>
                </div>
              </>
            )}
          </InlineConfirmPopover>
        </div>
      </section>;
      })}
      <form className="hg-source-add-card" onSubmit={event => {
        event.preventDefault();
        if (!busy && developerEnabled) void run('preview', {url: url.trim()});
      }}>
        <label htmlFor="hg-source-url" className="hg-source-add-label">添加软件源</label>
        <input type="url" id="hg-source-url" value={url} placeholder="https://…/catalog.json" required
          disabled={busy || !developerEnabled} onChange={e => { setUrl(e.target.value); setCandidate(null); }}/>
        {!candidate && <button className="hg-btn hg-btn-glass" disabled={busy || !url.trim() || !developerEnabled}>查看来源与签名</button>}
      </form>
      {candidate && <section className="hg-source-item">
        <div className="hg-source-item-head">
          <strong>{candidate.name}</strong>
          <span className="hg-dm-status-pill hg-pill-warn">待信任</span>
        </div>
        <small className="hg-source-url">{candidate.url}</small>
        <div className="hg-source-fp">
          <span className="hg-source-fp-label">SHA-256 指纹</span>
          <code className="hg-fingerprint-code">{candidate.fingerprint}</code>
        </div>
        <p>此发布者的插件可以在 NAS 上运行服务并访问数据。请核对来源和公钥指纹后再信任。</p>
        <button type="button" className="hg-btn hg-btn-primary" disabled={busy || !developerEnabled}
          onClick={() => void run('add', {url: candidate.url, fingerprint: candidate.fingerprint})}>信任并添加</button>
      </section>}
      {error && <p className="hg-install-error" role="alert">{error}</p>}
      {(loading || action) && <small role="status">
        {action === 'check-mode' ? '正在核对开发者模式…'
          : loading || action === 'preview' || action === 'refresh' ? '正在读取软件源…' : '正在保存软件源设置…'}
      </small>}
    </section>;
}
