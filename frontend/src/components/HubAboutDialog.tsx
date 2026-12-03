import { useCallback, useEffect, useRef, useState } from 'react';
import marketIcon from '../../../assets/icons/hub-store.svg?inline';
import { HyperGlassIcon } from './HyperGlassIcon';
import { HyperGlassModal } from './HyperGlassModal';

interface HubUpdate {
  currentVersion: string;
  latestVersion?: string;
  status: 'idle' | 'no_release' | 'up_to_date' | 'available' | 'installing' | 'succeeded' | 'failed';
  message?: string;
}

interface Props {
  apiUrl: string;
  buildHeaders: (json?: boolean, csrf?: boolean) => Record<string, string>;
  onAuthExpired: (message: string) => void;
  isPreview: boolean;
  onClose: () => void;
}

const author = 'zhao0349';
const authorUrl = `https://github.com/${author}`;
const project = 'xiaomi-nas-plugin-hub';
type Action = 'status' | 'check' | 'install';

function updateMessage(update: HubUpdate | null): string {
  switch (update?.status) {
    case 'available': return `发现新版本 ${update.latestVersion}`;
    case 'up_to_date': return '未发现更新';
    case 'no_release': return '未发现更新。暂无可获取的公开稳定版。';
    case 'installing': return update.message || '正在安装更新，服务重启后会自动连接。';
    case 'succeeded': return `已更新至 ${update.currentVersion}`;
    case 'failed': return update.message || '更新失败，请重新检查。';
    default: return '';
  }
}

export function HubAboutDialog({ apiUrl, buildHeaders, onAuthExpired, isPreview, onClose }: Props) {
  const [update, setUpdate] = useState<HubUpdate | null>(null);
  const [busy, setBusy] = useState<Action | null>('status');
  const [error, setError] = useState('');
  const [watching, setWatching] = useState(false);
  const lifetime = useRef<AbortController | null>(null);

  const request = useCallback(async (action: Action, signal: AbortSignal, version?: string) => {
    const write = action !== 'status';
    const response = await fetch(write ? `${apiUrl}/${action}` : apiUrl, {
      method: write ? 'POST' : 'GET',
      headers: buildHeaders(write, write),
      credentials: 'same-origin',
      cache: 'no-store',
      body: write ? JSON.stringify(version ? { version } : {}) : undefined,
      signal,
    });
    if (response.status === 401) {
      if (!signal.aborted) onAuthExpired('登录会话已失效，请重新登录。');
      return;
    }
    const result = await response.json().catch(() => null);
    if (signal.aborted) return;
    if (!response.ok || !result?.ok) {
      // A proxy may briefly replace the install response while Hub restarts.
      if (action === 'install' && result === null && [502, 503, 504].includes(response.status)) {
        setWatching(true);
        return;
      }
      throw new Error(result?.error || `Hub 请求失败（HTTP ${response.status}）`);
    }
    // A saved release lookup should never offer an install before a fresh check in this dialog.
    const cachedCheck = action === 'status' && ['available', 'up_to_date', 'no_release'].includes(result.status);
    setUpdate(cachedCheck ? { currentVersion: result.currentVersion, status: 'idle' } : result);
    setError('');
    setWatching(result.status === 'installing');
    return result as HubUpdate;
  }, [apiUrl, buildHeaders, onAuthExpired]);

  useEffect(() => {
    const controller = new AbortController();
    lifetime.current = controller;
    request('status', controller.signal).catch((err: Error) => {
      if (!controller.signal.aborted) setError(err.message);
    }).finally(() => {
      if (!controller.signal.aborted) setBusy(null);
    });
    return () => controller.abort();
  }, [request]);

  useEffect(() => {
    if (!watching) return;
    const controller = new AbortController();
    let timer: number;
    const poll = async () => {
      try {
        const result = await request('status', controller.signal);
        if (result?.status !== 'installing') return;
      } catch {
        if (!controller.signal.aborted) setError('暂时无法连接 Hub，正在重新连接…');
      }
      if (!controller.signal.aborted) timer = window.setTimeout(poll, 2000);
    };
    timer = window.setTimeout(poll, 1500);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [request, watching]);

  const canInstall = !error && update?.status === 'available' && Boolean(update.latestVersion);
  const action = canInstall ? 'install' : 'check';
  const runAction = async () => {
    const signal = lifetime.current?.signal;
    if (!signal || busy || watching) return;
    setBusy(action);
    setError('');
    try {
      await request(action, signal, canInstall ? update?.latestVersion : undefined);
    } catch (err) {
      if (signal.aborted) return;
      if (action === 'install' && err instanceof TypeError) {
        setWatching(true);
      } else {
        setError(err instanceof Error ? err.message : '更新请求失败，请重试。');
      }
    } finally {
      if (!signal.aborted) setBusy(null);
    }
  };

  const active = Boolean(busy) || watching;
  const message = error || (watching && update?.status !== 'installing' ? '正在重新连接 Hub…' : updateMessage(update));
  return (
    <HyperGlassModal
      isOpen
      modalId="hub-about"
      nested
      triggerElementId="hubMoreMenuBtn"
      closeButtonAutoFocus
      ariaLabel="关于 Xiaomi NAS Plugin Hub"
      closeAriaLabel="关闭关于"
      onClose={onClose}
      title={
        <span className="hub-about-identity">
          <img src={marketIcon} width={54} height={54} alt="" />
          <span>Xiaomi NAS Plugin Hub
            <small>{update ? `当前 Hub 版本 ${update.currentVersion}` : busy ? '正在读取 Hub 版本…' : 'Hub 版本暂不可用'}</small>
          </span>
        </span>
      }
    >
      <dl className="hub-about-details">
        <dt>作者</dt>
        <dd>
          <a href={authorUrl} target="_blank" rel="noopener noreferrer">
            <span>{author}</span><HyperGlassIcon name="open-external" size={13} />
          </a>
        </dd>
        <dt>开源地址</dt>
        <dd>
          <a href={`${authorUrl}/${project}`} target="_blank" rel="noopener noreferrer">
            <span>github.com/<wbr />{author}/<wbr />{project}</span><HyperGlassIcon name="open-external" size={13} />
          </a>
        </dd>
        <dt>开源协议</dt>
        <dd><code>GPL-v3-only</code></dd>
      </dl>
      <div className="hub-about-update">
        <div>
          <span className="hub-about-label">Hub 更新</span>
          <div role="status" className={(!watching && error) || update?.status === 'failed' ? 'hub-about-error' : undefined}>
            {busy !== 'check' && message}
          </div>
          {canInstall && isPreview && <small>请在 NAS 上安装更新</small>}
        </div>
        <button type="button" className={`hg-btn ${canInstall ? 'hg-btn-primary' : 'hg-btn-glass'}`}
          disabled={active || (canInstall && isPreview)} onClick={() => void runAction()}>
          <HyperGlassIcon name={active ? 'spinner' : canInstall ? 'download-install' : 'refresh'} size={15} className={active ? 'hg-spin' : undefined} />
          {watching || busy === 'install' ? '安装中…' : busy === 'check' ? '检查中…' : canInstall ? '一键安装' : '检查更新'}
        </button>
      </div>
    </HyperGlassModal>
  );
}
