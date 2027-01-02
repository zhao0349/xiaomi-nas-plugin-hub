import React, { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import {
  applyCandidateToDraft,
  applyPresetToDraft,
  applyProbeToDraft,
  createEmptyWebAppDraft,
  draftFromWebAppCard,
  buildWebAppMutationPayload,
  isProxyOpenMode,
  normalizeFaviconToPng256Base64,
  normalizeImageBlobToPng256Base64,
  validateWebAppDraftDetails,
  type DockerWebCandidate,
  type WebAppCardItem,
  type WebAppFormDraft,
  type WebAppOpenMode,
  type WebAppPreset,
  type WebAppProbeResult,
  type WebAppScheme,
  type WebAppValidationField,
} from '../lib/webApps';
import {
  scheduleFocusFirstInvalidField,
  useFormValidation,
} from '../lib/useFormValidation';
import { HyperGlassIcon } from './HyperGlassIcon';
import { HyperGlassModal } from './HyperGlassModal';
import { HyperGlassNumberInput } from './HyperGlassNumberInput';
import { HyperGlassSwitch } from './HyperGlassSwitch';
import { PreferenceGroup, PreferenceRow } from './PreferenceGroup';
import { SegmentedControl, type SegmentedOption } from './SegmentedControl';

export interface WebAppCardDialogProps {
  isOpen: boolean;
  editingCard: WebAppCardItem | null;
  reservedPorts: readonly number[];
  triggerElementId?: string;
  hubUrl: (relPath: string) => string;
  buildHeaders: (json: boolean, csrf: boolean) => Record<string, string>;
  onAuthExpired: (message: string) => void;
  onSaved: (apps: WebAppCardItem[], saved: WebAppCardItem, isEdit: boolean) => void;
  onClose: () => void;
}

const SCHEME_OPTIONS: readonly SegmentedOption[] = [
  { id: 'http', label: 'HTTP' },
  { id: 'https', label: 'HTTPS' },
];

const OPEN_MODE_OPTIONS: readonly SegmentedOption[] = [
  { id: 'proxy_direct', label: '标准反代' },
  { id: 'proxy_rewrite_base', label: '重写 <base>' },
  { id: 'redirect', label: '局域网引导' },
];

const OPEN_MODE_DESCRIPTIONS: Record<WebAppOpenMode, string> = {
  proxy_direct:
    '通过 Xiaomi 443 网关反代访问回环服务，适合支持相对路径或可配 Base URL 的 Web 应用（可在小米客户端内外直接打开）。',
  proxy_rewrite_base:
    '在标准反代基础上为受限大小的 HTML 重写 <base href> 并清理冲突标记，适合包含 <base href="/"> 的单页应用。',
  redirect:
    '在小米原生端展示引导壳并引导局域网浏览器直连真实端口；若宿主机前端强制依赖根路径 "/" 或不被信任，请选择此模式。',
};

export const WebAppCardDialog: React.FC<WebAppCardDialogProps> = ({
  isOpen,
  editingCard,
  reservedPorts,
  triggerElementId,
  hubUrl,
  buildHeaders,
  onAuthExpired,
  onSaved,
  onClose,
}) => {
  const isEdit = editingCard !== null;
  const uidPrefix = useId();
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const formBodyRef = useRef<HTMLDivElement | null>(null);
  const discoveryAbortRef = useRef<AbortController | null>(null);
  const probeAbortRef = useRef<AbortController | null>(null);
  const validation = useFormValidation<WebAppValidationField>();
  const { reset: resetValidation } = validation;

  const [step, setStep] = useState<'discover' | 'configure'>(isEdit ? 'configure' : 'discover');
  const [draft, setDraft] = useState<WebAppFormDraft>(() =>
    editingCard ? draftFromWebAppCard(editingCard) : createEmptyWebAppDraft(),
  );
  const [discoveryLoading, setDiscoveryLoading] = useState(false);
  const [discoveryAvailable, setDiscoveryAvailable] = useState(true);
  const [discoveryReason, setDiscoveryReason] = useState<string | null>(null);
  const [candidates, setCandidates] = useState<DockerWebCandidate[]>([]);
  const [presets, setPresets] = useState<WebAppPreset[]>([]);
  const [probing, setProbing] = useState(false);
  const [probeResult, setProbeResult] = useState<WebAppProbeResult | null>(null);
  const [probeError, setProbeError] = useState<string | null>(null);
  const [iconBusy, setIconBusy] = useState(false);
  const [iconError, setIconError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);

  const loadDiscovery = useCallback(async () => {
    discoveryAbortRef.current?.abort();
    const controller = new AbortController();
    discoveryAbortRef.current = controller;
    setDiscoveryLoading(true);
    setDiscoveryReason(null);
    try {
      const resp = await fetch(hubUrl('api/web-apps/docker-candidates'), {
        method: 'GET',
        credentials: 'same-origin',
        cache: 'no-store',
        headers: buildHeaders(false, false),
        signal: controller.signal,
      });
      const body = (await resp.json().catch(() => null)) as {
        ok?: boolean;
        available?: boolean;
        reason?: string | null;
        candidates?: DockerWebCandidate[];
        presets?: WebAppPreset[];
        error?: string;
      } | null;
      if (controller.signal.aborted) {
        return;
      }
      if (resp.status === 401) {
        onAuthExpired(body?.error || '登录会话已失效，请重新验证管理员身份');
        return;
      }
      if (!resp.ok || !body?.ok) {
        throw new Error(body?.error || '获取 Docker 容器列表失败');
      }
      setDiscoveryAvailable(Boolean(body.available));
      setDiscoveryReason(body.reason ?? null);
      setCandidates(Array.isArray(body.candidates) ? body.candidates : []);
      setPresets(Array.isArray(body.presets) ? body.presets : []);
    } catch (err) {
      if (!controller.signal.aborted) {
        setDiscoveryAvailable(false);
        setDiscoveryReason(err instanceof Error ? err.message : '无法读取 Docker 容器列表，请手动填写本地端口。');
      }
    } finally {
      if (!controller.signal.aborted) {
        setDiscoveryLoading(false);
      }
    }
  }, [buildHeaders, hubUrl, onAuthExpired]);

  const runProbe = useCallback(
    async (targetDraft: WebAppFormDraft, autoApply: boolean) => {
      const portNum = Number(targetDraft.port.trim());
      if (!Number.isInteger(portNum) || portNum < 1024 || portNum > 65535) {
        setProbeError('请先填写 1024–65535 范围内的有效端口再执行探测。');
        return;
      }
      probeAbortRef.current?.abort();
      const controller = new AbortController();
      probeAbortRef.current = controller;
      setProbing(true);
      setProbeError(null);
      try {
        const resp = await fetch(hubUrl('api/web-apps/probe'), {
          method: 'POST',
          credentials: 'same-origin',
          headers: buildHeaders(true, true),
          body: JSON.stringify({
            scheme: targetDraft.scheme,
            port: portNum,
            entryPath: targetDraft.entryPath.trim() || '/',
            tlsInsecure: targetDraft.scheme === 'https' ? targetDraft.tlsInsecure : false,
            ...(targetDraft.presetId ? { presetId: targetDraft.presetId } : {}),
          }),
          signal: controller.signal,
        });
        const body = (await resp.json().catch(() => null)) as {
          ok?: boolean;
          probe?: WebAppProbeResult;
          error?: string;
        } | null;
        if (controller.signal.aborted) {
          return;
        }
        if (resp.status === 401) {
          onAuthExpired(body?.error || '登录会话已失效，请重新验证管理员身份');
          return;
        }
        if (!resp.ok || !body?.ok || !body.probe) {
          throw new Error(body?.error || '目标端口探测失败');
        }
        setProbeResult(body.probe);
        if (autoApply) {
          setDraft((prev) =>
            applyProbeToDraft(prev, body.probe!, {
              overwriteName: !prev.name.trim(),
              overwriteMode: !isEdit,
            }),
          );
        }
      } catch (err) {
        if (!controller.signal.aborted) {
          setProbeError(err instanceof Error ? err.message : '探测请求失败');
        }
      } finally {
        if (!controller.signal.aborted) {
          setProbing(false);
        }
      }
    },
    [buildHeaders, hubUrl, isEdit, onAuthExpired],
  );

  useEffect(() => {
    if (!isOpen) {
      discoveryAbortRef.current?.abort();
      probeAbortRef.current?.abort();
      return undefined;
    }
    setSubmitError(null);
    setIconError(null);
    setProbeError(null);
    setProbeResult(null);
    resetValidation();
    if (editingCard) {
      setStep('configure');
      setDraft(draftFromWebAppCard(editingCard));
    } else {
      setStep('discover');
      setDraft(createEmptyWebAppDraft());
      void loadDiscovery();
    }
    return () => {
      discoveryAbortRef.current?.abort();
      probeAbortRef.current?.abort();
    };
  }, [editingCard, isOpen, loadDiscovery, resetValidation]);

  const handleSelectCandidate = (cand: DockerWebCandidate) => {
    const nextDraft = applyCandidateToDraft(createEmptyWebAppDraft(), cand, presets);
    setDraft(nextDraft);
    setProbeResult(null);
    setProbeError(null);
    setSubmitError(null);
    resetValidation();
    setStep('configure');
    if (nextDraft.port) {
      void runProbe(nextDraft, !cand.presetId);
    }
  };

  const handleSelectPreset = (preset: WebAppPreset) => {
    const nextDraft = applyPresetToDraft(createEmptyWebAppDraft(), preset);
    setDraft(nextDraft);
    setProbeResult(null);
    setProbeError(null);
    setSubmitError(null);
    resetValidation();
    setStep('configure');
    void runProbe(nextDraft, false);
  };

  const handleUploadIcon = async (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    event.target.value = '';
    if (!file) {
      return;
    }
    setIconBusy(true);
    setIconError(null);
    try {
      const b64 = await normalizeImageBlobToPng256Base64(file);
      setDraft((prev) => ({ ...prev, iconPngBase64: b64, resetIcon: false }));
    } catch (err) {
      setIconError(err instanceof Error ? err.message : '图标裁剪转换失败');
    } finally {
      setIconBusy(false);
    }
  };

  const handleAdoptFavicon = async () => {
    if (!probeResult?.favicon) {
      return;
    }
    setIconBusy(true);
    setIconError(null);
    try {
      const b64 = await normalizeFaviconToPng256Base64(
        probeResult.favicon.mimeType,
        probeResult.favicon.dataBase64,
      );
      setDraft((prev) => ({ ...prev, iconPngBase64: b64, resetIcon: false }));
    } catch (err) {
      setIconError(err instanceof Error ? err.message : '站点图标转换失败');
    } finally {
      setIconBusy(false);
    }
  };

  const validationIssue = useMemo(
    () => validateWebAppDraftDetails(draft, reservedPorts),
    [draft, reservedPorts],
  );

  const visibleTouchedIssue =
    validationIssue && validation.touched[validationIssue.field]
      ? validationIssue
      : null;

  const activeFooterError =
    step === 'configure'
      ? submitError || validation.activeError || visibleTouchedIssue?.message || null
      : null;

  const handleSave = async () => {
    const issue = validateWebAppDraftDetails(draft, reservedPorts);
    if (issue) {
      setSubmitError(null);
      validation.setFieldErrors({ [issue.field]: issue.message }, null, true);
      scheduleFocusFirstInvalidField(() => formBodyRef.current);
      return;
    }
    setSaving(true);
    setSubmitError(null);
    validation.setFormError(null);
    try {
      const endpoint = isEdit ? 'api/web-apps/update' : 'api/web-apps/create';
      const payload = buildWebAppMutationPayload(draft, editingCard?.key);
      const resp = await fetch(hubUrl(endpoint), {
        method: 'POST',
        credentials: 'same-origin',
        headers: buildHeaders(true, true),
        body: JSON.stringify(payload),
      });
      const body = (await resp.json().catch(() => null)) as {
        ok?: boolean;
        app?: WebAppCardItem;
        apps?: WebAppCardItem[];
        error?: string;
      } | null;
      if (resp.status === 401) {
        onAuthExpired(body?.error || '登录会话已失效，请重新验证管理员身份');
        return;
      }
      if (!resp.ok || !body?.ok || !body.app) {
        throw new Error(body?.error || '保存自定义 Web 应用卡片失败');
      }
      onSaved(Array.isArray(body.apps) ? body.apps : [], body.app, isEdit);
    } catch (err) {
      setSubmitError(err instanceof Error ? err.message : '保存自定义 Web 应用卡片失败');
    } finally {
      setSaving(false);
    }
  };

  if (!isOpen) {
    return null;
  }

  const showExistingIcon = Boolean(editingCard && !draft.iconPngBase64 && !draft.resetIcon);
  const nameId = `${uidPrefix}-name`;
  const summaryId = `${uidPrefix}-summary`;
  const portId = `${uidPrefix}-port`;
  const pathId = `${uidPrefix}-path`;
  const footerErrorId = `${uidPrefix}-error`;

  return (
    <HyperGlassModal
      isOpen={isOpen}
      modalId={isEdit ? `webapp-edit-${editingCard.key}` : 'webapp-create-wizard'}
      size="wide"
      title={isEdit ? `编辑「${editingCard.name}」` : '添加自定义 Docker / Web 应用卡片'}
      subtitle={
        isEdit
          ? `原生键 ${editingCard.key} · 修改目标端口或模式后会自动轮换代理凭证`
          : '自动识别宿主机上的第三方容器端口，生成 256×256 原生图标并按需投射到小米客户端'
      }
      triggerElementId={triggerElementId}
      closeDisabled={saving || iconBusy}
      onClose={onClose}
      footerError={activeFooterError}
      footerErrorId={footerErrorId}
      footerErrorTestId="webapp-dialog-error"
      footer={({ onRequestClose }) =>
        step === 'discover' ? (
          <>
            <button
              type="button"
              className="hg-btn hg-btn-glass"
              onClick={onRequestClose}
            >
              取消
            </button>
            <button
              type="button"
              data-autofocus="true"
              className="hg-btn hg-btn-primary"
              onClick={() => {
                probeAbortRef.current?.abort();
                setDraft(createEmptyWebAppDraft());
                setProbeResult(null);
                setProbeError(null);
                setIconError(null);
                setSubmitError(null);
                resetValidation();
                setStep('configure');
              }}
            >
              <span>手动填写本地端口</span>
            </button>
          </>
        ) : (
          <>
            {!isEdit && (
              <button
                type="button"
                className="hg-btn hg-btn-glass"
                disabled={saving || iconBusy}
                onClick={() => {
                  probeAbortRef.current?.abort();
                  setProbeResult(null);
                  setProbeError(null);
                  setIconError(null);
                  setSubmitError(null);
                  resetValidation();
                  setStep('discover');
                }}
              >
                <HyperGlassIcon name="arrow-left" size={15} />
                <span>上一步</span>
              </button>
            )}
            <button
              type="button"
              className="hg-btn hg-btn-glass"
              disabled={saving || iconBusy}
              onClick={onRequestClose}
            >
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              data-testid="webapp-submit-btn"
              disabled={saving || iconBusy}
              onClick={() => void handleSave()}
            >
              {saving ? (
                <>
                  <HyperGlassIcon name="spinner" size={15} className="hg-spin" />
                  <span>正在保存…</span>
                </>
              ) : (
                <>
                  <HyperGlassIcon name="check-circle" size={15} />
                  <span>{isEdit ? '保存更改' : '创建并同步原生入口'}</span>
                </>
              )}
            </button>
          </>
        )
      }
    >
      <div ref={formBodyRef} className="hg-webapp-dialog-body">
        {!isEdit && (
          <div className="hg-webapp-step-bar">
            <span className="hg-webapp-step-pill">
              {step === 'discover' ? '第 1 步 / 共 2 步 · 选择容器或模板' : '第 2 步 / 共 2 步 · 探测、模式与图标'}
            </span>
            <span>仅连接本机 127.0.0.1 回环端口，不访问外部网络</span>
          </div>
        )}

        {step === 'discover' && (
          <>
            <section className="hg-webapp-dialog-section">
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10, flexWrap: 'wrap' }}>
                <h3 className="hg-webapp-dialog-section-title">宿主机第三方 Docker 容器</h3>
                <button
                  type="button"
                  className="hg-btn hg-btn-glass"
                  disabled={discoveryLoading}
                  onClick={() => void loadDiscovery()}
                >
                  <HyperGlassIcon
                    name={discoveryLoading ? 'spinner' : 'refresh'}
                    size={15}
                    className={discoveryLoading ? 'hg-spin' : ''}
                  />
                  <span>{discoveryLoading ? '正在扫描…' : '重新扫描容器'}</span>
                </button>
              </div>

              {discoveryLoading ? (
                <div className="hg-webapp-probe-box" aria-live="polite">
                  <span>正在只读查询 Docker Engine 监听端口（已自动跳过 miot_central 与 Hub 托管容器）…</span>
                </div>
              ) : !discoveryAvailable || candidates.length === 0 ? (
                <div className="hg-modal-info-box" style={{ marginTop: 0 }}>
                  {discoveryReason || '未发现可筛选的第三方容器映射端口，可直接选择常见模板或点击下方「手动填写本地端口」。'}
                </div>
              ) : (
                <div className="hg-webapp-candidates-grid">
                  {candidates.map((cand) => (
                    <button
                      key={cand.containerId}
                      type="button"
                      className="hg-webapp-candidate-btn"
                      onClick={() => handleSelectCandidate(cand)}
                    >
                      <div className="hg-webapp-candidate-head">
                        <span className="hg-webapp-candidate-name">{cand.name.replace(/^\/+/, '')}</span>
                        <span className={`hg-webapp-chip ${cand.state === 'running' ? 'is-ok' : 'is-warn'}`}>
                          {cand.state === 'running' ? '运行中' : cand.state}
                        </span>
                      </div>
                      <div className="hg-webapp-candidate-image">{cand.image}</div>
                      <div className="hg-webapp-candidate-tags">
                        <span className="hg-webapp-chip">{cand.networkMode}</span>
                        {cand.composeProject && (
                          <span className="hg-webapp-chip">Compose: {cand.composeProject}</span>
                        )}
                        {cand.suggestedPort && (
                          <span className="hg-webapp-chip">端口 {cand.suggestedPort}</span>
                        )}
                        {cand.alreadyLinkedKey && (
                          <span className="hg-webapp-chip is-warn">已有卡片 ({cand.alreadyLinkedKey})</span>
                        )}
                      </div>
                    </button>
                  ))}
                </div>
              )}
            </section>

            {presets.length > 0 && (
              <section className="hg-webapp-dialog-section">
                <h3 className="hg-webapp-dialog-section-title">常见应用快速模板</h3>
                <div className="hg-webapp-presets-row">
                  {presets.map((preset) => (
                    <button
                      key={preset.id}
                      type="button"
                      className="hg-btn hg-btn-glass"
                      onClick={() => handleSelectPreset(preset)}
                    >
                      <span>{preset.label}</span>
                      <span style={{ opacity: 0.72, fontSize: 12 }}>:{preset.defaultPort}</span>
                    </button>
                  ))}
                </div>
              </section>
            )}
          </>
        )}

        {step === 'configure' && (
          <>
            <section className="hg-webapp-dialog-section">
              <h3 className="hg-webapp-dialog-section-title">基本信息</h3>
              <div className="hg-webapp-form-grid">
                <div>
                  <label className="hg-field-label" htmlFor={nameId}>
                    应用显示名称
                  </label>
                  <input
                    id={nameId}
                    type="text"
                    className="hg-text-input"
                    maxLength={40}
                    placeholder="例如：Portainer、Jellyfin、Alist"
                    value={draft.name}
                    {...validation.getFieldAriaProps('name', {
                      errorId: footerErrorId,
                      externalError:
                        visibleTouchedIssue?.field === 'name' ? visibleTouchedIssue.message : null,
                    })}
                    onBlur={() => validation.markTouched('name')}
                    onChange={(e) => {
                      setDraft((prev) => ({ ...prev, name: e.target.value }));
                      setSubmitError(null);
                      validation.clearFieldError('name');
                    }}
                  />
                </div>

                <div>
                  <label className="hg-field-label" htmlFor={summaryId}>
                    卡片简介（可选）
                  </label>
                  <input
                    id={summaryId}
                    type="text"
                    className="hg-text-input"
                    maxLength={120}
                    placeholder="用于在插件中心与官方详情中展示用途"
                    value={draft.summary}
                    {...validation.getFieldAriaProps('summary', {
                      errorId: footerErrorId,
                      externalError:
                        visibleTouchedIssue?.field === 'summary' ? visibleTouchedIssue.message : null,
                    })}
                    onBlur={() => validation.markTouched('summary')}
                    onChange={(e) => {
                      setDraft((prev) => ({ ...prev, summary: e.target.value }));
                      setSubmitError(null);
                      validation.clearFieldError('summary');
                    }}
                  />
                </div>
              </div>
            </section>

            <section className="hg-webapp-dialog-section">
              <h3 className="hg-webapp-dialog-section-title">本地目标与连通性探测</h3>
              <div className="hg-webapp-target-primary-row">
                <div>
                  <span className="hg-field-label">本地协议</span>
                  <SegmentedControl
                    role="radiogroup"
                    ariaLabel="目标服务协议"
                    options={SCHEME_OPTIONS}
                    value={draft.scheme}
                    onChange={(nextScheme) =>
                      setDraft((prev) => ({
                        ...prev,
                        scheme: nextScheme as WebAppScheme,
                        tlsInsecure: nextScheme === 'https' ? prev.tlsInsecure : false,
                      }))
                    }
                  />
                </div>

                <div>
                  <label className="hg-field-label" htmlFor={portId}>
                    本机端口（1024–65535，锁定 127.0.0.1）
                  </label>
                  <HyperGlassNumberInput
                    id={portId}
                    aria-label="本机端口"
                    min={1024}
                    max={65535}
                    stepper={false}
                    placeholder="9443"
                    value={draft.port}
                    {...validation.getFieldAriaProps('port', {
                      errorId: footerErrorId,
                      externalError:
                        visibleTouchedIssue?.field === 'port' ? visibleTouchedIssue.message : null,
                    })}
                    onBlur={() => validation.markTouched('port')}
                    onChange={(nextPort) => {
                      setDraft((prev) => ({ ...prev, port: nextPort }));
                      setSubmitError(null);
                      validation.clearFieldError('port');
                    }}
                  />
                </div>
              </div>

              <div className="hg-webapp-target-path-row">
                <div>
                  <label className="hg-field-label" htmlFor={pathId}>
                    入口路径
                  </label>
                  <input
                    id={pathId}
                    type="text"
                    className="hg-text-input"
                    maxLength={128}
                    placeholder="/"
                    value={draft.entryPath}
                    {...validation.getFieldAriaProps('entryPath', {
                      errorId: footerErrorId,
                      externalError:
                        visibleTouchedIssue?.field === 'entryPath' ? visibleTouchedIssue.message : null,
                    })}
                    onBlur={() => validation.markTouched('entryPath')}
                    onChange={(e) => {
                      setDraft((prev) => ({ ...prev, entryPath: e.target.value }));
                      setSubmitError(null);
                      validation.clearFieldError('entryPath');
                    }}
                  />
                </div>

                <button
                  type="button"
                  className="hg-btn hg-btn-glass hg-webapp-probe-btn"
                  disabled={probing}
                  onClick={() => void runProbe(draft, false)}
                >
                  <HyperGlassIcon
                    name={probing ? 'spinner' : 'search'}
                    size={15}
                    className={probing ? 'hg-spin' : ''}
                  />
                  <span>{probing ? '探测中…' : '探测连通性'}</span>
                </button>
              </div>

              {(probing || probeResult || probeError) && (
                <div className="hg-webapp-probe-box" aria-live="polite" data-testid="webapp-probe-box">
                  {probing ? (
                    <span>正在向 127.0.0.1:{draft.port || '?'}{draft.entryPath || '/'} 发起回环探测…</span>
                  ) : probeError ? (
                    <span style={{ color: 'var(--status-danger-text)' }}>{probeError}</span>
                  ) : probeResult && !probeResult.reachable ? (
                    <span style={{ color: 'var(--status-warn-text)' }}>
                      回环探测未连通：{probeResult.error || '目标端口未响应'}（仍可保存配置，待服务启动后生效）。
                    </span>
                  ) : probeResult ? (
                    <>
                      <div className="hg-webapp-probe-head">
                        <span className="hg-webapp-chip is-ok">
                          HTTP {probeResult.statusCode ?? 200} · {probeResult.latencyMs} ms
                        </span>
                        {probeResult.title && <strong>{probeResult.title}</strong>}
                        {probeResult.baseHref && (
                          <span className="hg-webapp-chip">&lt;base href=&quot;{probeResult.baseHref}&quot;&gt;</span>
                        )}
                      </div>
                      <div>{probeResult.reason}</div>
                      <div className="hg-webapp-probe-actions">
                        <button
                          type="button"
                          className="hg-btn hg-btn-glass"
                          onClick={() =>
                            setDraft((prev) =>
                              applyProbeToDraft(prev, probeResult, {
                                overwriteName: !prev.name.trim(),
                                overwriteMode: true,
                              }),
                            )
                          }
                        >
                          <span>采用推荐模式与标题</span>
                        </button>
                        {probeResult.favicon && (
                          <button
                            type="button"
                            className="hg-btn hg-btn-glass"
                            disabled={iconBusy}
                            onClick={() => void handleAdoptFavicon()}
                          >
                            <span>采用网站 Favicon 图标</span>
                          </button>
                        )}
                      </div>
                    </>
                  ) : null}
                </div>
              )}
            </section>

            <section className="hg-webapp-dialog-section">
              <h3 className="hg-webapp-dialog-section-title">接入模式与安全边界</h3>
              <SegmentedControl
                role="radiogroup"
                ariaLabel="原生入口接入模式"
                options={OPEN_MODE_OPTIONS}
                value={draft.openMode}
                onChange={(nextMode) =>
                  setDraft((prev) => ({ ...prev, openMode: nextMode as WebAppOpenMode }))
                }
              />
              <div className="hg-webapp-mode-desc">
                {OPEN_MODE_DESCRIPTIONS[draft.openMode]}
              </div>

              {isProxyOpenMode(draft.openMode) && (
                <div
                  className="hg-modal-danger-box hg-webapp-same-origin-warning"
                  role="note"
                  data-testid="webapp-same-origin-warning"
                >
                  <span className="hg-webapp-same-origin-warning-icon" aria-hidden="true">
                    <HyperGlassIcon name="alert-triangle" size={18} />
                  </span>
                  <div className="hg-webapp-same-origin-warning-copy">
                    <strong>同源安全警告</strong>
                    <p>
                      反代模式会把目标应用挂载在 <code>https://&lt;NAS&gt;:443</code> 下，与 Hub 管理页及小米网关共用同一浏览器源。网关会隔离 Cookie <code>Path</code> 并禁止注册 Service Worker，但同源下的 <code>localStorage</code> / <code>IndexedDB</code> 无法强隔离——<strong>请仅对机主完全信任的本地应用启用反代模式</strong>，否则请改用「局域网引导」。
                    </p>
                  </div>
                </div>
              )}
            </section>

            <section className="hg-webapp-dialog-section">
              <h3 className="hg-webapp-dialog-section-title">投影与高级选项</h3>
              <PreferenceGroup recessed>
                <PreferenceRow
                  htmlFor={`${uidPrefix}-pinned`}
                  title="固定到小米原生桌面"
                  description="同时投影到小米官方应用列表与桌面快捷入口"
                  control={(
                    <HyperGlassSwitch
                      id={`${uidPrefix}-pinned`}
                      ariaLabel="固定到小米原生桌面与官方应用列表"
                      checked={draft.pinned}
                      onChange={(checked) => setDraft((prev) => ({ ...prev, pinned: checked }))}
                    />
                  )}
                />

                {draft.scheme === 'https' && (
                  <PreferenceRow
                    htmlFor={`${uidPrefix}-tls-insecure`}
                    title="忽略回环自签 HTTPS 证书校验"
                    description="仅适用于 127.0.0.1 本地自签证书服务"
                    control={(
                      <HyperGlassSwitch
                        id={`${uidPrefix}-tls-insecure`}
                        ariaLabel="忽略回环自签 HTTPS 证书校验（仅 127.0.0.1）"
                        checked={draft.tlsInsecure}
                        onChange={(checked) => setDraft((prev) => ({ ...prev, tlsInsecure: checked }))}
                      />
                    )}
                  />
                )}

                {isProxyOpenMode(draft.openMode) && (
                  <PreferenceRow
                    htmlFor={`${uidPrefix}-fwd-prefix`}
                    title="透传 X-Forwarded-Prefix 请求头"
                    description="供支持反代前缀识别的后端 Web 应用生成正确子路径"
                    control={(
                      <HyperGlassSwitch
                        id={`${uidPrefix}-fwd-prefix`}
                        ariaLabel="透传 X-Forwarded-Prefix 请求头"
                        checked={draft.sendForwardedPrefix}
                        onChange={(checked) =>
                          setDraft((prev) => ({ ...prev, sendForwardedPrefix: checked }))
                        }
                      />
                    )}
                  />
                )}

                {draft.openMode === 'redirect' && (
                  <PreferenceRow
                    htmlFor={`${uidPrefix}-lan-redirect`}
                    title="局域网自动跳转直连地址"
                    description="局域网浏览器访问薄外壳页面时自动重定向到目标端口"
                    control={(
                      <HyperGlassSwitch
                        id={`${uidPrefix}-lan-redirect`}
                        ariaLabel="局域网浏览器访问薄外壳时自动跳转直连地址"
                        checked={draft.autoRedirectOnLan}
                        onChange={(checked) =>
                          setDraft((prev) => ({ ...prev, autoRedirectOnLan: checked }))
                        }
                      />
                    )}
                  />
                )}
              </PreferenceGroup>
            </section>

            <section className="hg-webapp-dialog-section">
              <h3 className="hg-webapp-dialog-section-title">256×256 PNG 原生图标</h3>
              <div className="hg-webapp-icon-editor">
                <div className="hg-webapp-icon-preview" aria-hidden="true">
                  {draft.iconPngBase64 ? (
                    <img
                      src={`data:image/png;base64,${draft.iconPngBase64}`}
                      alt=""
                    />
                  ) : showExistingIcon && editingCard ? (
                    <img src={hubUrl(editingCard.iconUrl)} alt="" />
                  ) : (
                    <span>{(draft.name.trim()[0] || 'W').toUpperCase()}</span>
                  )}
                </div>

                <div className="hg-webapp-icon-controls">
                  <div className="hg-webapp-icon-desc">
                    浏览器本地按比例等比缩放裁剪并校验 ≤ 512 KiB；留空将使用后端生成的默认首字母图标。
                  </div>
                  <input
                    ref={fileInputRef}
                    type="file"
                    accept="image/png,image/jpeg,image/webp,image/svg+xml"
                    style={{ display: 'none' }}
                    aria-label="上传自定义应用图标"
                    onChange={(e) => void handleUploadIcon(e)}
                  />
                  <div className="hg-webapp-icon-btns">
                    <button
                      type="button"
                      className="hg-btn hg-btn-glass"
                      disabled={iconBusy || saving}
                      onClick={() => fileInputRef.current?.click()}
                    >
                      <span>{iconBusy ? '处理中…' : '选择图标文件'}</span>
                    </button>
                    {(draft.iconPngBase64 || (isEdit && !draft.resetIcon)) && (
                      <button
                        type="button"
                        className="hg-btn hg-btn-glass"
                        disabled={iconBusy || saving}
                        onClick={() =>
                          setDraft((prev) => ({
                            ...prev,
                            iconPngBase64: null,
                            resetIcon: true,
                          }))
                        }
                      >
                        <span>恢复默认首字母图标</span>
                      </button>
                    )}
                  </div>
                  {iconError && (
                    <div style={{ fontSize: 12, color: 'var(--status-danger-text)' }}>{iconError}</div>
                  )}
                </div>
              </div>
            </section>
          </>
        )}
      </div>
    </HyperGlassModal>
  );
};
