import React, { useCallback, useState } from 'react';
import { extractActiveOperationFromPayload, isOperationActive, type OperationSnapshot } from '../lib/operationState';
import type { ExtensionMetadata } from '../lib/pluginCardState';
import { PluginRequirements } from './PluginRequirements';
import { HyperGlassIcon } from './HyperGlassIcon';
import { ModalStackHost } from './ModalStack';
import { DeveloperModeControl, DeveloperModeWarning, useInstallDeveloperMode } from './InstallDeveloperMode';
import { MarketSourcesPanel, type SourceConfirmation } from './MarketSourcesPanel';

interface PackagePreview {
  extension?: ExtensionMetadata;
  token: string;
  id: string;
  name: string;
  version: string;
  installedVersion: string | null;
  description: string;
  iconUrl: string;
  signatureStatus: 'official' | 'thirdParty' | 'unsigned';
  installedSignatureStatus: 'official' | 'thirdParty' | 'unsigned' | null;
  signerFingerprint: string | null;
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

export const CustomInstallDialog: React.FC<Props> = ({
  hubUrl, buildHeaders, operations, observe, refresh, onAuthExpired, onClose, isPreview, hostBusy,
}) => {
  const [preview, setPreview] = useState<PackagePreview | null>(null);
  const [pending, setPending] = useState<'upload' | 'install' | 'discard' | null>(null);
  const [operationId, setOperationId] = useState<string | null>(null);
  const [installed, setInstalled] = useState(false);
  const [error, setError] = useState('');
  const [sourceAction, setSourceAction] = useState('');
  const [sourceConfirmation, setSourceConfirmation] = useState<SourceConfirmation | null>(null);
  const unsignedOverwrite = preview?.signatureStatus === 'unsigned' && preview.installedSignatureStatus === 'unsigned';
  const operation = operations.find(op => op.operationId === operationId);
  const installing = Boolean(operationId && (!operation || isOperationActive(operation)));
  const complete = installed || operation?.operationStatus === 'succeeded';
  const operationFailed = Boolean(operation && !isOperationActive(operation) && !complete);
  const busy = Boolean(pending) || installing || Boolean(sourceAction);

  const request = useCallback(async (path: string, payload?: object, signal?: AbortSignal) => {
    const file = payload instanceof File;
    const headers = buildHeaders(Boolean(payload) && !file, Boolean(payload));
    if (file) headers['Content-Type'] = 'application/octet-stream';
    const response = await fetch(hubUrl(`api/${path}`), {
      method: payload ? 'POST' : 'GET',
      credentials: 'same-origin',
      cache: 'no-store',
      headers,
      body: file ? payload : JSON.stringify(payload),
      signal,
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
  }, [hubUrl, buildHeaders, observe, onAuthExpired]);
  const mode = useInstallDeveloperMode(request, isPreview);

  const developerEnabled = mode.status?.state === 'ENABLED';
  const pickerTypes = /Android/i.test(navigator.userAgent) ? 'application/*' : developerEnabled ? '.mihub,.zip' : '.mihub';

  async function upload(file: File) {
    setError('');
    setPending('upload');
    try {
      const result = await request('install/preview', file);
      setPreview(result.preview);
    } catch (err) {
      setError(err instanceof Error ? err.message : '上传或校验安装包失败');
      void mode.refresh();
    } finally {
      setPending(null);
    }
  }

  async function install() {
    if (!preview) return;
    setError('');
    setPending('install');
    try {
      const result = await request('install/manual', {
        token: preview.token,
        waitTimeoutSec: 0,
        ...(unsignedOverwrite ? { confirmUnsignedOverwrite: true } : {}),
      });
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
    if (sourceConfirmation) {
      setSourceConfirmation(null);
      sourceConfirmation.trigger.focus();
      return;
    }
    if (preview && !operationId && !complete) {
      setPending('discard');
      try {
        await request('install/discard', { token: preview.token });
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
  const stack = [{ id: step, title: preview ? '插件安装器' : '自定义安装', triggerElementId: 'hubMoreMenuBtn', payload: step }];
  if (mode.action) stack.push({
    id: 'developer-mode', title: mode.action === 'request' ? '开启开发者模式' : '关闭开发者模式',
    triggerElementId: 'install-developer-mode-switch', payload: 'developer-mode',
  });
  const submitLabel = mode.action === 'request' ? '确认申请' : '确认关闭';
  return (
    <ModalStackHost
      stack={stack}
      lastRestoredTriggerId={mode.status?.state === 'PENDING' ? 'install-developer-mode-refresh' : 'install-developer-mode-switch'}
      onPopTop={() => mode.action ? void mode.close() : void close()}
      busy={mode.action ? mode.busy : busy}
      renderBody={({ entry }) => entry.id === 'developer-mode' ? <DeveloperModeWarning mode={mode} /> : (
        <div className="hg-manual-install-body">
          {preview ? (
            <div className="hg-install-package">
              <div className="hg-plugin-icon-wrap">
                <img src={preview.iconUrl} alt="" className="hg-plugin-icon-img" />
              </div>
              <div>
                <h3>{preview.name}</h3>
                <p className="tabular-nums" aria-label="插件版本">
                  {preview.installedVersion && <>{preview.installedVersion}
                    {preview.installedSignatureStatus === 'unsigned' && <strong style={{ color: 'var(--status-danger-text)' }}>（未签名）</strong>}
                    {' → '}
                  </>}
                  {preview.version}
                  {preview.signatureStatus === 'unsigned' && <strong style={{ color: 'var(--status-danger-text)' }}>（未签名）</strong>}
                </p>
              </div>
              {preview.description && <p className="hg-install-description">{preview.description}</p>}
              <div className="hg-install-description">
                <p>插件 ID · {preview.id}</p>
                <PluginRequirements id={preview.id} official={preview.signatureStatus === 'official'} extension={preview.extension} />
                <p>安装后会登记程序、服务和访问入口。默认卸载保留配置和业务数据。</p>
                {unsignedOverwrite && !complete
                  ? <div className="hg-modal-danger-box" role="alert"><strong>新旧版本均未签名，无法保证来自同一发布者，仍然安装吗？</strong></div>
                  : preview.signatureStatus === 'unsigned'
                  ? <div className="hg-modal-danger-box" role="alert">未签名 · 无法验证发布者身份。</div>
                  : <p>{preview.signatureStatus === 'thirdParty' ? '第三方签名' : '本仓库签名'}</p>}
                {preview.signerFingerprint && <p style={{ overflowWrap: 'anywhere' }}>
                  公钥指纹（SHA-256）<br /><code>{preview.signerFingerprint}</code>
                </p>}
              </div>
            </div>
          ) : <>
            <section aria-label="开发者模式" className="hg-custom-install-section">
              <DeveloperModeControl mode={mode} disabled={busy} isPreview={isPreview} />
            </section>
            <section aria-labelledby="hg-manual-install-title" className="hg-custom-install-section">
              <h3 id="hg-manual-install-title">手动安装</h3>
              <p>选择 .mihub 插件包{developerEnabled ? '或相同包格式的 .zip 文件' : ''}，核对发布者签名和版本后确认安装。</p>
              <label className="hg-btn hg-btn-primary hg-package-picker" aria-disabled={busy || isPreview}>
                {pending === 'upload' && <HyperGlassIcon name="spinner" className="hg-spin" size={15} />}
                {pending === 'upload' ? '正在校验' : '选择插件包'}
                <input type="file" aria-label="选择插件包" disabled={busy || isPreview}
                  accept={pickerTypes}
                  onChange={event => {
                    const file = event.currentTarget.files?.[0];
                    event.currentTarget.value = '';
                    if (file) void upload(file);
                  }} />
              </label>
              {pending === 'upload' && <p role="status">正在上传并校验安装包…</p>}
              {error && <p className="hg-install-error" role="alert">{error}</p>}
            </section>
            <MarketSourcesPanel hubUrl={hubUrl} buildHeaders={buildHeaders}
              onAuthExpired={onAuthExpired} refresh={refresh} isPreview={isPreview}
              developerEnabled={developerEnabled} refreshMode={mode.refresh}
              confirmation={sourceConfirmation} setConfirmation={setSourceConfirmation}
              disabled={busy || mode.busy} action={sourceAction} setAction={setSourceAction} />
          </>}
          {complete && <p role="status">已安装「{preview?.name}」。</p>}
          {preview && (error || operationFailed) && <p className="hg-install-error" role="alert">{error || operation?.error || '插件安装未完成'}</p>}
        </div>
      )}
      renderFooter={({ entry }) => entry.id === 'developer-mode' ? (
        <>
          <button type="button" className="hg-btn hg-btn-glass" disabled={mode.busy} onClick={() => void mode.close()}>取消</button>
          <button type="button" className="hg-btn hg-btn-danger" disabled={!mode.canSubmit} onClick={() => void mode.submit()}>
            {mode.remaining > 0 ? `${submitLabel}（${mode.remaining}s）` : submitLabel}
          </button>
        </>
      ) : (
        <>
          {!complete && !operationFailed && (
            <button type="button" className="hg-btn hg-btn-glass" disabled={busy}
              onClick={() => void close()}>{preview ? '取消' : '关闭'}</button>
          )}
          {preview && (
            <button type="button" className={`hg-btn ${unsignedOverwrite && !complete ? 'hg-btn-danger' : 'hg-btn-primary'}`}
              disabled={busy || (!complete && !operationFailed && (isPreview || hostBusy))}
              onClick={() => complete || operationFailed ? void close() : void install()}>
              {busy && <HyperGlassIcon name="spinner" className="hg-spin" size={15} />}
              {complete ? '完成' : operationFailed ? '关闭' : installing || pending === 'install' ? '正在安装'
                : unsignedOverwrite ? '仍然安装' : '安装'}
            </button>
          )}
        </>
      )}
    />
  );
};
