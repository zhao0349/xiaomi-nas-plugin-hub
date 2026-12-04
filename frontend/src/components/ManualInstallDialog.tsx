import React, { useRef, useState } from 'react';
import { extractActiveOperationFromPayload, isOperationActive, type OperationSnapshot } from '../lib/operationState';
import { HyperGlassIcon } from './HyperGlassIcon';
import { ModalStackHost } from './ModalStack';

interface PackagePreview {
  token: string;
  id: string;
  name: string;
  version: string;
  installedVersion: string | null;
  description: string;
  iconUrl: string;
}

interface Props {
  hubUrl: (path: string) => string;
  buildHeaders: (json: boolean, csrf: boolean) => Record<string, string>;
  operations: OperationSnapshot[];
  observe: (operation: OperationSnapshot) => void;
  refresh: () => void;
  onAuthExpired: (message: string) => void;
  onClose: () => void;
  isPreview: boolean;
  hostBusy: boolean;
}

export const ManualInstallDialog: React.FC<Props> = ({
  hubUrl, buildHeaders, operations, observe, refresh, onAuthExpired, onClose, isPreview, hostBusy,
}) => {
  const fileInput = useRef<HTMLInputElement>(null);
  const [preview, setPreview] = useState<PackagePreview | null>(null);
  const [pending, setPending] = useState<'upload' | 'install' | 'discard' | null>(null);
  const [operationId, setOperationId] = useState<string | null>(null);
  const [installed, setInstalled] = useState(false);
  const [error, setError] = useState('');
  const operation = operations.find(op => op.operationId === operationId);
  const installing = Boolean(operationId && (!operation || isOperationActive(operation)));
  const complete = installed || operation?.operationStatus === 'succeeded';
  const operationFailed = Boolean(operation && !isOperationActive(operation) && !complete);
  const busy = Boolean(pending) || installing;

  async function request(action: string, payload: File | Record<string, unknown>) {
    const file = payload instanceof File;
    const headers = buildHeaders(!file, true);
    if (file) headers['Content-Type'] = 'application/octet-stream';
    const response = await fetch(hubUrl(`api/install/${action}`), {
      method: 'POST',
      credentials: 'same-origin',
      headers,
      body: file ? payload : JSON.stringify(payload),
    });
    const result = await response.json().catch(() => null);
    if (!response.ok || !result?.ok) {
      const message = result?.error || `请求失败（HTTP ${response.status}）`;
      if (response.status === 401) onAuthExpired(message);
      const conflict = extractActiveOperationFromPayload(result);
      if (conflict) observe(conflict);
      throw new Error(message);
    }
    return result;
  }

  async function upload(file: File) {
    setError('');
    setPending('upload');
    try {
      const result = await request('preview', file);
      setPreview(result.preview);
    } catch (err) {
      setError(err instanceof Error ? err.message : '上传或验签失败');
    } finally {
      setPending(null);
    }
  }

  async function install() {
    if (!preview) return;
    setError('');
    setPending('install');
    try {
      const result = await request('manual', { token: preview.token, waitTimeoutSec: 0 });
      const op = extractActiveOperationFromPayload(result);
      if (op) {
        setOperationId(op.operationId);
        observe(op);
      } else {
        setInstalled(true);
        refresh();
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '安装失败');
    } finally {
      setPending(null);
    }
  }

  async function close() {
    if (busy) return;
    if (preview && !operationId && !complete) {
      setPending('discard');
      try {
        await request('discard', { token: preview.token });
      } catch (err) {
        setError(err instanceof Error ? err.message : '清理临时安装包失败');
        return;
      } finally {
        setPending(null);
      }
    }
    onClose();
  }

  const step = preview ? 'installer' : 'upload';
  return (
    <ModalStackHost
      stack={[{ id: step, title: preview ? '插件安装器' : '手动安装', triggerElementId: 'hubMoreMenuBtn', payload: step }]}
      lastRestoredTriggerId={null}
      onPopTop={() => void close()}
      busy={busy}
      renderBody={() => (
        <div className="hg-manual-install-body">
          {preview ? (
            <div className="hg-install-package">
              <div className="hg-plugin-icon-wrap">
                <img src={preview.iconUrl} alt="" className="hg-plugin-icon-img" />
              </div>
              <div>
                <h3>{preview.name}</h3>
                <p className="tabular-nums" aria-label="插件版本">
                  {preview.installedVersion ? `${preview.installedVersion} → ` : ''}{preview.version}
                </p>
              </div>
              {preview.description && <p className="hg-install-description">{preview.description}</p>}
            </div>
          ) : (
            <>
              <p>选择本市场发布的第一方插件包（.mihub）。上传后将验证签名并显示插件信息。</p>
              <input ref={fileInput} type="file" accept=".mihub" hidden
                onChange={event => {
                  const file = event.currentTarget.files?.[0];
                  event.currentTarget.value = '';
                  if (file) void upload(file);
                }} />
            </>
          )}
          {pending === 'upload' && <p role="status">正在上传并验证签名…</p>}
          {complete && <p role="status">已安装「{preview?.name}」。</p>}
          {(error || operationFailed) && <p className="hg-install-error" role="alert">{error || operation?.error || '插件安装未完成'}</p>}
        </div>
      )}
      renderFooter={() => (
        <>
          {!complete && !operationFailed && (
            <button type="button" className="hg-btn hg-btn-glass" disabled={busy}
              onClick={() => void close()}>取消</button>
          )}
          <button type="button" className="hg-btn hg-btn-primary"
            disabled={busy || (!complete && !operationFailed && (isPreview || Boolean(preview && hostBusy)))}
            onClick={() => complete || operationFailed ? void close() : preview ? void install() : fileInput.current?.click()}>
            {busy && <HyperGlassIcon name="spinner" className="hg-spin" size={15} />}
            {complete ? '完成' : operationFailed ? '关闭' : installing || pending === 'install' ? '正在安装'
              : pending === 'upload' ? '正在验签' : preview ? '安装' : '选择插件包'}
          </button>
        </>
      )}
    />
  );
};
