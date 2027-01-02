import React, { useCallback, useState } from 'react';
import { extractActiveOperationFromPayload, isOperationActive, type OperationSnapshot } from '../lib/operationState';
import type { ExtensionMetadata } from '../lib/pluginCardState';
import { PluginRequirements } from './PluginRequirements';
import { HyperGlassIcon } from './HyperGlassIcon';
import { ModalStackHost } from './ModalStack';
import { DeveloperModeControl, DeveloperModeWarning, useInstallDeveloperMode } from './InstallDeveloperMode';
import { DeveloperModeApiError } from '../lib/developerModeState';
import { MarketSourcesPanel } from './MarketSourcesPanel';
import { HyperGlassCheckbox } from './HyperGlassCheckbox';
import { SrOnly } from './SrOnly';
import { useToast } from './NotificationCenterProvider';

interface PackageCompatibility {
  status:
    | 'compatible'
    | 'compatible_downgrade'
    | 'incompatible_data_newer'
    | 'incompatible_data_too_old'
    | 'incompatible_undeclared_downgrade';
  isDowngrade: boolean;
  installedVersion: string | null;
  highestRecordedVersion: string | null;
  storedDataVersion: number | null;
  storedDataVersionExplicit: boolean;
  targetDataVersion: number | null;
  targetMinDataVersion: number | null;
  requiredCleanMode: 'none' | 'config' | 'all';
  cleanTargetPaths: string[];
  message: string;
}

interface PackagePreview {
  extension?: ExtensionMetadata;
  token: string;
  id: string;
  name: string;
  version: string;
  dataVersion?: number | null;
  minDataVersion?: number | null;
  compatibility?: PackageCompatibility;
  installedVersion: string | null;
  description: string;
  iconUrl: string;
  signatureStatus: 'official' | 'thirdParty' | 'unsigned';
  installedSignatureStatus: 'official' | 'thirdParty' | 'unsigned' | null;
  signerFingerprint: string | null;
}

interface Props {
  isOpen?: boolean;
  hubUrl: (path: string) => string;
  buildHeaders: (json: boolean, csrf: boolean) => Record<string, string>;
  operations: OperationSnapshot[];
  observe: (operation: OperationSnapshot) => void;
  refresh: () => void;
  onAuthExpired: (message: string) => void;
  onClose: () => void;
  hostBusy: boolean;
}

export const CustomInstallDialog: React.FC<Props> = ({ isOpen = true, ...rest }) => {
  const [mounted, setMounted] = useState(isOpen);

  if (isOpen && !mounted) {
    setMounted(true);
  }

  const handleIdle = useCallback(() => {
    if (!isOpen) {
      setMounted(false);
    }
  }, [isOpen]);

  if (!mounted) {
    return null;
  }

  return <CustomInstallDialogContent isOpen={isOpen} onIdle={handleIdle} {...rest} />;
};

const CustomInstallDialogContent: React.FC<Omit<Props, 'isOpen'> & { isOpen: boolean; onIdle: () => void }> = ({
  isOpen, onIdle, hubUrl, buildHeaders, operations, observe, refresh, onAuthExpired, onClose, hostBusy,
}) => {
  const toast = useToast();
  const [preview, setPreview] = useState<PackagePreview | null>(null);
  const [pending, setPending] = useState<'upload' | 'install' | 'discard' | null>(null);
  const [operationId, setOperationId] = useState<string | null>(null);
  const [installed, setInstalled] = useState(false);
  const [error, setError] = useState('');
  const [sourceAction, setSourceAction] = useState('');
  const [cleanBeforeInstall, setCleanBeforeInstall] = useState(false);
  const [forceDataIncompatible, setForceDataIncompatible] = useState(false);
  const unsignedOverwrite = preview?.signatureStatus === 'unsigned' && preview.installedSignatureStatus === 'unsigned';
  const compat = preview?.compatibility;
  const isCompatibleDowngrade = compat?.status === 'compatible_downgrade';
  const isDataIncompatible = Boolean(compat && compat.status.startsWith('incompatible_'));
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
      const code = typeof result?.errorCode === 'string' ? result.errorCode : undefined;
      throw new DeveloperModeApiError(message, { code, status: response.status });
    }
    return result;
  }, [hubUrl, buildHeaders, observe, onAuthExpired]);
  const mode = useInstallDeveloperMode(request);
  const dialogBusy = busy || mode.mutationBusy;

  const developerEnabled = mode.status?.state === 'ENABLED';
  const canSubmitDataCompat =
    !isDataIncompatible || cleanBeforeInstall || (developerEnabled && forceDataIncompatible);
  const pickerTypes = /Android/i.test(navigator.userAgent) ? 'application/*' : developerEnabled ? '.mihub,.zip' : '.mihub';

  async function upload(file: File) {
    setError('');
    setCleanBeforeInstall(false);
    setForceDataIncompatible(false);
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
    if (!preview || !canSubmitDataCompat) return;
    setError('');
    setPending('install');
    const reqCleanMode =
      isDataIncompatible && cleanBeforeInstall ? compat?.requiredCleanMode || 'config' : 'none';
    try {
      const result = await request('install/manual', {
        token: preview.token,
        waitTimeoutSec: 0,
        ...(unsignedOverwrite ? { confirmUnsignedOverwrite: true } : {}),
        ...(reqCleanMode !== 'none' ? { cleanMode: reqCleanMode, confirmClean: true } : {}),
        ...(isDataIncompatible && !cleanBeforeInstall && developerEnabled && forceDataIncompatible
          ? { confirmDataIncompatible: true }
          : {}),
      });
      const op = extractActiveOperationFromPayload(result);
      if (op) {
        setOperationId(op.operationId);
        observe(op);
        toast(`${preview.installedVersion ? '开始更新' : '开始安装'}：${preview.name}`);
      } else {
        setInstalled(true);
        toast(`已安装 ${preview.name}`);
        refresh();
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '安装失败');
    } finally {
      setPending(null);
    }
  }

  async function close() {
    if (dialogBusy) return;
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
  const stack = isOpen
    ? [
        { id: step, title: preview ? '插件安装器' : '自定义安装', triggerElementId: 'hubMoreMenuBtn', payload: step },
        ...(mode.action
          ? [{
              id: 'developer-mode',
              title: mode.action === 'request' ? '开启开发者模式' : '关闭开发者模式',
              triggerElementId: 'install-developer-mode-switch',
              payload: 'developer-mode',
            }]
          : []),
      ]
    : [];
  const submitLabel = mode.action === 'request'
    ? (mode.modalLoading
        ? '正在准备申请…'
        : mode.submitting
          ? '正在提交申请…'
          : mode.remaining > 0
            ? `确认申请 (${mode.remaining}s)`
            : '确认申请')
    : (mode.modalLoading
        ? '正在准备…'
        : mode.submitting
          ? '正在关闭…'
          : mode.remaining > 0
            ? `确认关闭 (${mode.remaining}s)`
            : '确认关闭');
  return (
    <ModalStackHost
      stack={stack}
      lastRestoredTriggerId={stack.length === 1 && mode.status?.state === 'PENDING' ? 'install-developer-mode-banner' : null}
      onPopTop={() => mode.action ? void mode.close() : void close()}
      busy={mode.action ? mode.submitting : dialogBusy}
      onIdle={onIdle}
      renderBody={({ entry }) => entry.id === 'developer-mode' ? <DeveloperModeWarning mode={mode} /> : (
        <div className="hg-manual-install-body">
          {preview ? (
            <div className="hg-install-package">
              <div className="hg-plugin-icon-wrap">
                <img src={preview.iconUrl} alt="" className="hg-plugin-icon-img" />
              </div>
              <div>
                <h3>{preview.name}</h3>
                <p className="tabular-nums">
                  <SrOnly>插件版本：</SrOnly>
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
                <div className="hg-install-meta-card">
                  <p>插件 ID · {preview.id}</p>
                  {preview.dataVersion != null ? (
                    <p className="tabular-nums">
                      数据格式版本 · v{preview.dataVersion}（兼容 v{preview.minDataVersion ?? 1}–v{preview.dataVersion}）
                      {compat?.storedDataVersion != null ? ` · 设备留存 v${compat.storedDataVersion}` : ''}
                    </p>
                  ) : compat?.storedDataVersion != null ? (
                    <p className="tabular-nums">
                      设备留存数据版本 · v{compat.storedDataVersion}（本安装包未声明数据格式版本）
                    </p>
                  ) : null}
                  <PluginRequirements official={preview.signatureStatus === 'official'} extension={preview.extension} />
                  <p>安装后会登记程序、服务和访问入口。默认卸载保留配置和业务数据。</p>
                  {preview.signatureStatus !== 'unsigned' && (
                    <p>{preview.signatureStatus === 'thirdParty' ? '第三方签名' : '本仓库签名'}</p>
                  )}
                  {preview.signerFingerprint && (
                    <div className="hg-source-fp">
                      <span className="hg-source-fp-label">公钥指纹（SHA-256）</span>
                      <code className="hg-fingerprint-code">{preview.signerFingerprint}</code>
                    </div>
                  )}
                </div>
                {isCompatibleDowngrade && !complete && (
                  <div className="hg-modal-info-box" role="status">
                    <strong>版本降级（数据格式兼容，保留配置）</strong>
                    <br />
                    {compat?.message}
                  </div>
                )}
                {isDataIncompatible && !complete && (
                  <div className="hg-modal-danger-box" role="alert">
                    <strong>数据版本不兼容，无法直接保留数据安装</strong>
                    <br />
                    {compat?.message}
                    {compat?.cleanTargetPaths && compat.cleanTargetPaths.length > 0 && (
                      <>
                        <br />
                        <span>将清理目录：{compat.cleanTargetPaths.join('、')}</span>
                      </>
                    )}
                    <div style={{ display: 'grid', gap: 8, marginTop: 10 }}>
                      <HyperGlassCheckbox
                        id="hg-manual-clean-before-install"
                        testId="hg-manual-clean-before-install"
                        checked={cleanBeforeInstall}
                        disabled={busy}
                        onChange={(checked) => {
                          setCleanBeforeInstall(checked);
                          if (checked) setForceDataIncompatible(false);
                        }}
                        label={
                          compat?.requiredCleanMode === 'all'
                            ? '清理该插件的全部残留配置与数据后安装此版本（保留 /nas/pool0 用户文件）'
                            : '清理该插件的配置与运行状态后安装此版本（保留 /nas/pool0 用户文件）'
                        }
                      />
                      {developerEnabled && (
                        <HyperGlassCheckbox
                          id="hg-manual-force-data-incompatible"
                          testId="hg-manual-force-data-incompatible"
                          checked={forceDataIncompatible}
                          disabled={busy}
                          onChange={(checked) => {
                            setForceDataIncompatible(checked);
                            if (checked) setCleanBeforeInstall(false);
                          }}
                          label="开发者模式：忽略数据版本不兼容，风险自担保留现有数据继续安装"
                        />
                      )}
                    </div>
                  </div>
                )}
                {unsignedOverwrite && !complete
                  ? <div className="hg-modal-danger-box" role="alert"><strong>新旧版本均未签名，无法保证来自同一发布者，仍然安装吗？</strong></div>
                  : preview.signatureStatus === 'unsigned'
                  ? <div className="hg-modal-danger-box" role="alert">未签名 · 无法验证发布者身份。</div>
                  : null}
              </div>
            </div>
          ) : <>
            <section aria-label="开发者模式" className="hg-custom-install-section">
              <h3 className="hg-pref-section-title">权限与安全</h3>
              <DeveloperModeControl mode={mode} disabled={busy} />
            </section>
            <section aria-labelledby="hg-manual-install-title" className="hg-custom-install-section">
              <h3 id="hg-manual-install-title" className="hg-pref-section-title">手动安装</h3>
              <div className="hg-custom-install-card">
                <p>选择 .mihub 插件包{developerEnabled ? '或相同包格式的 .zip 文件' : ''}，核对发布者签名和版本后确认安装。</p>
                <label className="hg-btn hg-btn-primary hg-package-picker" aria-disabled={busy}>
                  {pending === 'upload' && <HyperGlassIcon name="spinner" className="hg-spin" size={15} />}
                  {pending === 'upload' ? '正在校验' : '选择插件包'}
                  <input type="file" aria-label="选择插件包" disabled={busy}
                    accept={pickerTypes}
                    onChange={event => {
                      const file = event.currentTarget.files?.[0];
                      event.currentTarget.value = '';
                      if (file) void upload(file);
                    }} />
                </label>
                {pending === 'upload' && <p role="status">正在上传并校验安装包…</p>}
                {error && <p className="hg-install-error" role="alert">{error}</p>}
              </div>
            </section>
            <MarketSourcesPanel hubUrl={hubUrl} buildHeaders={buildHeaders}
              onAuthExpired={onAuthExpired} refresh={refresh}
              developerEnabled={developerEnabled} refreshMode={mode.refresh}
              disabled={dialogBusy} action={sourceAction} setAction={setSourceAction} />
          </>}
          {complete && <p role="status">已安装「{preview?.name}」。</p>}
          {preview && (error || operationFailed) && <p className="hg-install-error" role="alert">{error || operation?.error || '插件安装未完成'}</p>}
        </div>
      )}
      renderFooter={({ entry }) => entry.id === 'developer-mode' ? (
        <>
          <button type="button" className="hg-btn hg-btn-glass" disabled={mode.submitting} onClick={() => void mode.close()}>取消</button>
          <button type="button" className="hg-btn hg-btn-danger" disabled={!mode.canSubmit} onClick={() => void mode.submit()}>
            {submitLabel}
          </button>
        </>
      ) : (
        <>
          {!complete && !operationFailed && (
            <button type="button" className="hg-btn hg-btn-glass" disabled={dialogBusy}
              onClick={() => void close()}>{preview ? '取消' : '关闭'}</button>
          )}
          {preview && (
            <button type="button" className={`hg-btn ${(unsignedOverwrite || isDataIncompatible) && !complete ? 'hg-btn-danger' : 'hg-btn-primary'}`}
              disabled={busy || (!complete && !operationFailed && (hostBusy || !canSubmitDataCompat))}
              onClick={() => complete || operationFailed ? void close() : void install()}>
              {busy && <HyperGlassIcon name="spinner" className="hg-spin" size={15} />}
              {complete ? '完成' : operationFailed ? '关闭' : installing || pending === 'install' ? '正在安装'
                : cleanBeforeInstall ? '清理并安装'
                : unsignedOverwrite || forceDataIncompatible ? '仍然安装'
                : isCompatibleDowngrade ? '确认降级'
                : '安装'}
            </button>
          )}
        </>
      )}
    />
  );
};
