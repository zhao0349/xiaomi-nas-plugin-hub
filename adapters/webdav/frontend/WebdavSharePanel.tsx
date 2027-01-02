import { useCallback, useEffect, useRef, useState } from 'react';
import { AdaptivePicker } from '../../../frontend/src/components/AdaptivePicker';
import { ConfirmActionModal, useConfirmAction } from '../../../frontend/src/components/ConfirmActionModal';
import { HyperGlassIcon } from '../../../frontend/src/components/HyperGlassIcon';
import { HyperGlassModal } from '../../../frontend/src/components/HyperGlassModal';
import { HyperGlassNumberInput } from '../../../frontend/src/components/HyperGlassNumberInput';
import { HyperGlassTextarea } from '../../../frontend/src/components/HyperGlassTextarea';
import { useToast } from '../../../frontend/src/components/NotificationCenterProvider';
import { copyTextToClipboard } from '../../../frontend/src/lib/clipboard';
import { getParentDirectoryPath } from '../../../frontend/src/lib/folderBrowserState';
import type { AdaptivePickerOption } from '../../../frontend/src/lib/pickerState';
import { resolveWorkbenchRuntimeContext, workbenchApiGet, workbenchApiPost } from '../../../frontend/src/lib/workbenchClient';

type CertificateMode = 'selfSigned' | 'custom';
type Share = {
  enabled: boolean;
  running: boolean;
  error: string;
  directory: string;
  username: string;
  readOnly: boolean;
  port: number;
  address: string;
  sandboxRoot: string;
  certificateMode: CertificateMode;
  certificatePem: string;
  trustCertificatePem: string;
  hasPassword: boolean;
};

const emptyShare: Share = {
  enabled: false, running: false, error: '', directory: '', username: '', readOnly: true, port: 5006,
  address: '', sandboxRoot: '', certificateMode: 'selfSigned', certificatePem: '', trustCertificatePem: '', hasPassword: false,
};
const field = 'hg-input';
const accessOptions: readonly AdaptivePickerOption<'ro' | 'rw'>[] = [
  { value: 'ro', label: '只读，可浏览与播放' },
  { value: 'rw', label: '读写，可上传、改名与删除' },
];
const certificateOptions: readonly AdaptivePickerOption<CertificateMode>[] = [
  { value: 'selfSigned', label: '自动签发局域网证书' },
  { value: 'custom', label: '导入域名证书' },
];

export function WebdavSharePanel() {
  const confirmAction = useConfirmAction();
  const [share, setShare] = useState(emptyShare);
  const [directory, setDirectory] = useState('');
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [port, setPort] = useState('5006');
  const [readOnly, setReadOnly] = useState(true);
  const [mode, setMode] = useState<CertificateMode>('selfSigned');
  const [cert, setCert] = useState('');
  const [key, setKey] = useState('');
  const [busy, setBusy] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [panelError, setPanelError] = useState('');
  const toast = useToast();
  const [browse, setBrowse] = useState<string | null>(null);
  const [children, setChildren] = useState<string[]>([]);
  const [loadingDirs, setLoadingDirs] = useState(false);
  const [browseError, setBrowseError] = useState('');
  const mountedRef = useRef(true);
  const refreshControllerRef = useRef<AbortController | null>(null);
  const refreshRequestRef = useRef(0);
  const browseControllerRef = useRef<AbortController | null>(null);
  const browseRequest = useRef(0);
  const addressInput = useRef<HTMLInputElement>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      refreshControllerRef.current?.abort();
      browseControllerRef.current?.abort();
    };
  }, []);

  const apply = useCallback((next: Share) => {
    setShare(next);
    setDirectory(next.directory);
    setUsername(next.username);
    setReadOnly(next.readOnly);
    setPort(String(next.port));
    setMode(next.certificateMode);
    setPassword('');
    setKey('');
    setCert('');
    setLoaded(true);
  }, []);

  const refresh = useCallback(async () => {
    const ctx = resolveWorkbenchRuntimeContext('webdav');
    if (!ctx) {
      setPanelError('无法连接插件，请从 Hub 或小米智能存储中打开工作台。');
      return;
    }
    refreshControllerRef.current?.abort();
    const controller = new AbortController();
    refreshControllerRef.current = controller;
    const reqId = ++refreshRequestRef.current;
    setBusy(true);
    setPanelError('');
    try {
      const res = await workbenchApiGet<{ share: Share }>(ctx, '/api/share', { signal: controller.signal });
      if (controller.signal.aborted || reqId !== refreshRequestRef.current || !mountedRef.current) return;
      if (res.ok && res.data?.share) {
        apply(res.data.share);
        setPanelError('');
      } else {
        setPanelError(res.error || '读取共享状态失败，请重试。');
      }
    } finally {
      if (refreshControllerRef.current === controller) {
        refreshControllerRef.current = null;
      }
      if (reqId === refreshRequestRef.current && mountedRef.current) {
        setBusy(false);
      }
    }
  }, [apply]);

  useEffect(() => {
    void refresh();
    return () => {
      refreshRequestRef.current += 1;
      refreshControllerRef.current?.abort();
    };
  }, [refresh]);

  const cancelBrowse = () => {
    browseRequest.current += 1;
    browseControllerRef.current?.abort();
    browseControllerRef.current = null;
    if (mountedRef.current) {
      setLoadingDirs(false);
    }
  };

  const browseDir = async (path: string) => {
    browseControllerRef.current?.abort();
    const controller = new AbortController();
    browseControllerRef.current = controller;
    const id = ++browseRequest.current;
    setBrowse(path);
    setChildren([]);
    setBrowseError('');
    const ctx = resolveWorkbenchRuntimeContext('webdav');
    if (!ctx) {
      setBrowseError('无法连接插件，请从 Hub 或小米智能存储中打开工作台。');
      return;
    }
    setLoadingDirs(true);
    try {
      const res = await workbenchApiGet<{ directories: string[] }>(
        ctx,
        '/api/directories?target=nas&parent=' + encodeURIComponent(path),
        { signal: controller.signal },
      );
      if (controller.signal.aborted || id !== browseRequest.current || !mountedRef.current) return;
      if (res.ok && Array.isArray(res.data?.directories)) {
        if (!res.data.directories.includes(path)) setBrowseError('无法读取这个目录，请检查存储池和目录是否可用。');
        setChildren(res.data.directories.filter(p => p !== path));
      } else if (res.errorCode !== 'ABORTED') {
        setBrowseError(res.error || '无法读取目录列表。');
      }
    } finally {
      if (browseControllerRef.current === controller) {
        browseControllerRef.current = null;
      }
      if (id === browseRequest.current && mountedRef.current) {
        setLoadingDirs(false);
      }
    }
  };

  const configure = async (enabled: boolean): Promise<string | null> => {
    if (busy) return null;
    const ctx = resolveWorkbenchRuntimeContext('webdav');
    if (!ctx) return '缺少 WebDAV 后端会话上下文，无法更新共享设置。';
    refreshRequestRef.current += 1;
    refreshControllerRef.current?.abort();
    const reqId = ++refreshRequestRef.current;
    setBusy(true);
    setPanelError('');
    try {
      const body = enabled ? {
        enabled, directory, username, password, readOnly, port: Number(port),
        certificateMode: mode, ...(mode === 'custom' && (cert || key) ? { certificatePem: cert, privateKeyPem: key } : {}),
      } : { enabled };
      const res = await workbenchApiPost<{ share: Share }>(ctx, '/api/share/configure', body, { timeoutMs: 30000 });
      if (!mountedRef.current || reqId !== refreshRequestRef.current) return null;
      if (res.ok && res.data?.share) {
        apply(res.data.share);
        if (res.data.share.error) {
          return res.data.share.error;
        }
        toast(enabled ? '共享设置已生效。' : '共享已停止。');
        return null;
      } else {
        const errMsg = res.error || '保存共享设置失败。';
        setPanelError(errMsg);
        return errMsg;
      }
    } finally {
      if (reqId === refreshRequestRef.current && mountedRef.current) {
        setBusy(false);
      }
    }
  };

  const copyAddress = async () => {
    const copied = await copyTextToClipboard(share.address, { focusAnchor: addressInput.current });
    if (copied) {
      toast('已复制 HTTPS 地址。');
    } else {
      addressInput.current?.focus();
      addressInput.current?.select();
      toast('已选中地址，可以通过系统菜单复制。');
    }
  };

  const stateText = share.running ? '运行中' : share.enabled ? '启动失败' : '已关闭';
  const pillClass = loaded
    ? (share.running ? 'hg-pill-ok' : share.enabled ? 'hg-pill-danger' : 'hg-pill-neutral')
    : 'hg-pill-system';
  const trustPem = share.trustCertificatePem;
  const formDisabled = !loaded || busy;
  const parentDir = browse !== null ? getParentDirectoryPath(browse, share.sandboxRoot) : null;

  return (
    <section className="hg-dm-panel">
      <div className="hg-dm-panel-head">
        <div className="hg-dm-panel-title-wrap">
          <span className="hg-dm-section-icon"><HyperGlassIcon name="folder" size={20} /></span>
          <h2 className="hg-dm-panel-title">局域网共享</h2>
        </div>
        <span className={'hg-dm-status-pill ' + pillClass}>
          {loaded ? stateText : '等待读取'}
        </span>
      </div>
      <div className="hg-workbench-stack" style={{ gap: 14 }}>
        {panelError && <div className="hg-modal-danger-box" role="alert">{panelError}</div>}
        {share.error && <div className="hg-modal-danger-box" role="alert">{share.error}</div>}
        {share.running && <div className="hg-modal-info-box">
          <label className="hg-field-label" htmlFor="dav-share-address">
            {['客户端连接地址', share.username.trim(), share.readOnly ? '只读' : '读写'].filter(Boolean).join(' · ')}
          </label>
          <div className="hg-folder-new-row">
            <input id="dav-share-address" ref={addressInput} className={field} readOnly value={share.address} />
            <button className="hg-btn" type="button" onClick={() => void copyAddress()}>复制地址</button>
          </div>
          {share.certificateMode === 'custom' && <p>使用域名证书连接时，请把地址中的 NAS IP 换成证书上对应的域名。</p>}
        </div>}
        <form className="hg-workbench-stack" style={{ gap: 14 }}
          onSubmit={event => { event.preventDefault(); void configure(true); }}>
          <div>
            <label htmlFor="dav-share-dir" className="hg-field-label">共享目录</label>
            <div className="hg-folder-new-row">
              <input id="dav-share-dir" className={field} readOnly disabled={formDisabled} value={directory} placeholder="选择 NAS 数据区内的子目录" />
              <button type="button" className="hg-btn" disabled={formDisabled}
                onClick={() => void browseDir(directory || share.sandboxRoot)}>浏览</button>
            </div>
          </div>
          <div className="hg-wb-grid-2">
            <label><span className="hg-field-label">WebDAV 用户名</span>
              <input className={field} required maxLength={128} autoComplete="off" disabled={formDisabled} value={username}
                onChange={e => setUsername(e.target.value)} /></label>
            <label><span className="hg-field-label">{share.hasPassword ? '更换密码' : 'WebDAV 密码'}</span>
              <input className={field} type="password" autoComplete="new-password" required={!share.hasPassword}
                disabled={formDisabled} maxLength={1024} value={password} placeholder={share.hasPassword ? '留空沿用现有密码' : '设置共享专用密码'}
                onChange={e => setPassword(e.target.value)} /></label>
          </div>
          <div className="hg-wb-grid-2">
            <div>
              <label className="hg-field-label" htmlFor="dav-share-access">访问权限</label>
              <AdaptivePicker id="dav-share-access" sheetTitle="选择访问权限" variant="dual-line"
                disabled={formDisabled} options={accessOptions} value={readOnly ? 'ro' : 'rw'} onChange={v => setReadOnly(v === 'ro')} />
            </div>
            <div>
              <label className="hg-field-label" htmlFor="dav-share-port">HTTPS 端口</label>
              <HyperGlassNumberInput id="dav-share-port" required min={1024} max={65535} stepper={false} disabled={formDisabled} value={port}
                onChange={setPort} />
            </div>
          </div>
          <div>
            <label className="hg-field-label" htmlFor="dav-share-cert-mode">HTTPS 证书</label>
            <AdaptivePicker<CertificateMode> id="dav-share-cert-mode" sheetTitle="选择 HTTPS 证书" variant="dual-line"
              disabled={formDisabled} options={certificateOptions} value={mode} onChange={setMode} />
          </div>
          {mode === 'custom' && <div className="hg-wb-grid-2">
            <label><span className="hg-field-label">PEM 证书链</span>
              <HyperGlassTextarea variant="code" rows={4} autoComplete="off" spellCheck={false}
                disabled={formDisabled} placeholder="已有证书时可留空" value={cert} onChange={e => setCert(e.target.value)} /></label>
            <label><span className="hg-field-label">PEM 私钥</span>
              <HyperGlassTextarea variant="code" rows={4} autoComplete="off" spellCheck={false}
                disabled={formDisabled} placeholder="更换证书时一并填入未加密的私钥" value={key} onChange={e => setKey(e.target.value)} /></label>
          </div>}
          <div className="hg-wb-actions" style={{ flexWrap: 'wrap' }}>
            <button type="submit" className="hg-btn hg-btn-primary" disabled={formDisabled || !directory}>
              {busy ? '处理中…' : share.running ? '应用共享设置' : '启用 HTTPS 共享'}
            </button>
            {share.enabled && (
              <button
                id="webdav-share-stop-btn"
                type="button"
                className="hg-btn hg-btn-danger-subtle"
                disabled={busy}
                onClick={() => {
                  confirmAction.requestConfirm({
                    modalId: 'webdav-confirm-stop-share-modal',
                    title: '停止局域网 HTTPS 共享',
                    subtitle: share.address || directory || 'WebDAV 局域网共享',
                    warning:
                      '停止后将立即关闭本地 HTTPS WebDAV 共享服务，正在挂载或播放此共享目录的局域网设备与客户端将断开连接；共享目录内的文件与已保存配置会完整保留。',
                    confirmLabel: '确认停止共享',
                    busyLabel: '正在停止共享…',
                    triggerElementId: 'webdav-share-stop-btn',
                    onConfirm: () => configure(false),
                  });
                }}
                data-testid="webdav-share-stop-btn"
              >
                停止共享
              </button>
            )}
            <button type="button" className="hg-btn" disabled={busy} onClick={() => void refresh()}>刷新状态</button>
          </div>
        </form>
        {trustPem && <details>
          <summary>在客户端信任局域网证书</summary>
          <p>将这台 NAS 的根证书导入播放器或设备的受信任证书列表，再使用上方的 HTTPS 地址连接。iOS 安装描述文件后，还需在“设置 → 通用 → 关于本机 → 证书信任设置”中开启完全信任。</p>
          <a className="hg-btn" download="xiaomi-webdav-ca.cer"
            href={'data:application/x-x509-ca-cert;base64,' + trustPem.replace(/-----[^-]+-----|\s/g, '')}>下载根证书</a>
          <details><summary>查看并复制 PEM</summary>
            <HyperGlassTextarea variant="code" aria-label="局域网根证书 PEM" readOnly rows={5} value={trustPem}
              onFocus={e => e.target.select()} />
          </details>
        </details>}
      </div>
      {browse !== null && <HyperGlassModal isOpen modalId="dav-share-dir-browser" title="选择共享目录"
        onClose={() => { cancelBrowse(); setBrowse(null); }} footer={<>
          <button type="button" className="hg-btn" onClick={() => { cancelBrowse(); setBrowse(null); }}>取消</button>
          <button type="button" className="hg-btn hg-btn-primary" disabled={!browse || browse === share.sandboxRoot || loadingDirs || !!browseError}
            onClick={() => { cancelBrowse(); setDirectory(browse); setBrowse(null); }}>选择当前目录</button>
        </>}>
        <div className="hg-workbench-stack" style={{ gap: 8 }}>
          <div className="hg-modal-info-box" style={{ overflowWrap: 'anywhere' }}>{browse}</div>
          {parentDir !== null && <button className="hg-btn" type="button"
            onClick={() => void browseDir(parentDir)}>上一级</button>}
          {loadingDirs ? <p role="status">正在读取目录…</p> : browseError ? <div role="alert" className="hg-modal-danger-box">{browseError}</div> :
            children.length === 0 ? <p>当前目录下没有子目录。</p> : children.map(path =>
              <button key={path} className="hg-folder-tree-item" type="button" onClick={() => void browseDir(path)}>
                <span className="hg-folder-tree-main"><HyperGlassIcon name="folder" size={18} />
                  <span className="hg-folder-tree-path">{path.slice(path.lastIndexOf('/') + 1)}</span></span>
                <HyperGlassIcon name="chevron-right" size={14} />
              </button>)}
        </div>
      </HyperGlassModal>}
      <ConfirmActionModal {...confirmAction.modalProps} />
    </section>
  );
}
