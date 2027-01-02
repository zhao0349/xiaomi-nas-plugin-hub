import React, { useEffect, useId, useMemo, useRef, useState } from 'react';
import { HyperGlassCheckbox } from '../../components/HyperGlassCheckbox';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import { HyperGlassNumberInput } from '../../components/HyperGlassNumberInput';
import { HyperGlassPasswordInput } from '../../components/HyperGlassPasswordInput';
import { PreferenceGroup, PreferenceSwitchRow } from '../../components/PreferenceGroup';
import {
  scheduleFocusFirstInvalidField,
  useFormValidation,
} from '../../lib/useFormValidation';
import {
  applyOnvifResolveToDraft,
  buildProbeCameraRequestBody,
  buildSaveCameraRequestBody,
  formatStreamProbeSummary,
  mergePendingBatchOutcomes,
  resolveBatchDeviceCredentials,
  resolveOnvifSelectionAction,
  resolveRtspEditPasswordPolicy,
  selectPendingBatchDevices,
  type NvrBatchDeviceOutcome,
  type NvrCameraDraft,
  type NvrCameraItem,
  type NvrCameraProbed,
  type NvrDiscoverResponse,
  type NvrDiscoveredCamera,
  type NvrOnvifCredentials,
  type NvrOnvifResolveResponse,
} from '../../lib/nvrState';
import { workbenchApiPost, type WorkbenchRuntimeContext } from '../../lib/workbenchClient';
import { validateRtspUrl } from '../../utils/formValidators';

export interface NvrCameraModalProps {
  isOpen: boolean;
  editingCamera: NvrCameraItem | null;
  runtimeCtx: WorkbenchRuntimeContext | null;
  triggerElementId?: string;
  triggerRef?: React.RefObject<HTMLElement | null>;
  onClose: () => void;
  onSaved: (camera: NvrCameraItem) => void;
}

type ModalMode = 'discover' | 'manual';

function makeInitialDraft(cam: NvrCameraItem | null): NvrCameraDraft {
  if (!cam) {
    return {
      name: '',
      mainUrl: '',
      mainUrlDirty: true,
      mainUsername: '',
      mainPassword: '',
      subUrl: '',
      subUrlDirty: false,
      subCleared: false,
      subUsername: '',
      subPassword: '',
      enabled: true,
      recordingEnabled: true,
      audioEnabled: true,
      retentionDays: '',
    };
  }
  return {
    id: cam.id,
    name: cam.name,
    mainUrl: '',
    mainUrlDirty: false,
    mainUsername: '',
    mainPassword: '',
    subUrl: '',
    subUrlDirty: false,
    subCleared: false,
    subUsername: '',
    subPassword: '',
    enabled: cam.enabled,
    recordingEnabled: cam.recordingEnabled,
    audioEnabled: cam.audioEnabled,
    retentionDays: typeof cam.retentionDays === 'number' && cam.retentionDays >= 1 ? String(cam.retentionDays) : '',
  };
}

export const NvrCameraModal: React.FC<NvrCameraModalProps> = ({
  isOpen,
  editingCamera,
  runtimeCtx,
  triggerElementId,
  triggerRef,
  onClose,
  onSaved,
}) => {
  const [mode, setMode] = useState<ModalMode>(() => (editingCamera ? 'manual' : 'discover'));
  const [draft, setDraft] = useState<NvrCameraDraft>(() => makeInitialDraft(editingCamera));
  const [probing, setProbing] = useState(false);
  const [saving, setSaving] = useState(false);
  const [probeResult, setProbeResult] = useState<NvrCameraProbed | null>(editingCamera?.probed ?? null);
  const formRef = useRef<HTMLDivElement | null>(null);
  const errorId = useId();
  const validation = useFormValidation<'name' | 'mainUrl' | 'subUrl' | 'mainPassword' | 'subPassword' | 'retentionDays'>();
  const { reset: resetValidation } = validation;

  // ONVIF discovery & Profile S resolution state
  const [activeDiscoverMode, setActiveDiscoverMode] = useState<'lan' | 'range' | null>(null);
  const [activeResolveMode, setActiveResolveMode] = useState<'single' | 'batch' | null>(null);
  const [hasScanned, setHasScanned] = useState(false);
  const [lastScanMode, setLastScanMode] = useState<'lan' | 'range' | null>(null);
  const [lastScannedHosts, setLastScannedHosts] = useState(0);
  const [ipRange, setIpRange] = useState('');
  const [devices, setDevices] = useState<NvrDiscoveredCamera[]>([]);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [sharedCreds, setSharedCreds] = useState<NvrOnvifCredentials>({ username: '', password: '' });
  const [perDeviceCreds, setPerDeviceCreds] = useState<Record<string, NvrOnvifCredentials>>({});
  const [expandedCredIds, setExpandedCredIds] = useState<string[]>([]);
  const [discoverError, setDiscoverError] = useState<string | null>(null);
  const [resolvedSummary, setResolvedSummary] = useState<string | null>(null);
  const [batchOutcomes, setBatchOutcomes] = useState<Record<string, NvrBatchDeviceOutcome>>({});
  const ipRangeInputRef = useRef<HTMLInputElement>(null);

  const discovering = activeDiscoverMode !== null;
  const resolving = activeResolveMode !== null;

  useEffect(() => {
    if (isOpen) {
      setMode(editingCamera ? 'manual' : 'discover');
      setDraft(makeInitialDraft(editingCamera));
      setProbeResult(editingCamera?.probed ?? null);
      resetValidation();
      setProbing(false);
      setSaving(false);
      setActiveDiscoverMode(null);
      setActiveResolveMode(null);
      setHasScanned(false);
      setLastScanMode(null);
      setLastScannedHosts(0);
      setIpRange('');
      setDevices([]);
      setSelectedIds([]);
      setSharedCreds({ username: '', password: '' });
      setPerDeviceCreds({});
      setExpandedCredIds([]);
      setDiscoverError(null);
      setResolvedSummary(null);
      setBatchOutcomes({});
    }
  }, [isOpen, editingCamera, resetValidation]);

  const selectedDevices = useMemo(
    () => selectPendingBatchDevices(devices, selectedIds, batchOutcomes),
    [devices, selectedIds, batchOutcomes],
  );
  const selectionAction = useMemo(
    () => resolveOnvifSelectionAction(selectedDevices, batchOutcomes, activeResolveMode),
    [selectedDevices, batchOutcomes, activeResolveMode],
  );
  const useBatchAction = selectionAction.mode === 'batch';

  const mainPolicy = useMemo(
    () =>
      resolveRtspEditPasswordPolicy({
        isEditing: Boolean(editingCamera),
        originalMaskedUrl: editingCamera?.mainUrlMasked ?? '',
        draftUrl: draft.mainUrl,
        urlDirty: draft.mainUrlDirty,
        hasExistingCredentials: editingCamera?.hasMainCredentials ?? false,
        draftUsername: draft.mainUsername,
      }),
    [editingCamera, draft.mainUrl, draft.mainUrlDirty, draft.mainUsername],
  );

  const subPolicy = useMemo(
    () =>
      resolveRtspEditPasswordPolicy({
        isEditing: Boolean(editingCamera),
        originalMaskedUrl: editingCamera?.subUrlMasked ?? '',
        draftUrl: draft.subUrl,
        urlDirty: draft.subUrlDirty,
        hasExistingCredentials: editingCamera?.hasSubCredentials ?? false,
        draftUsername: draft.subUsername,
      }),
    [editingCamera, draft.subUrl, draft.subUrlDirty, draft.subUsername],
  );

  const toggleSelectDevice = (deviceId: string, checked: boolean) => {
    if (checked && batchOutcomes[deviceId]?.status === 'saved') {
      return;
    }
    setSelectedIds((prev) => {
      if (checked) {
        return prev.includes(deviceId) ? prev : [...prev, deviceId];
      }
      return prev.filter((id) => id !== deviceId);
    });
  };

  const toggleExpandDeviceCreds = (deviceId: string) => {
    setExpandedCredIds((prev) =>
      prev.includes(deviceId) ? prev.filter((id) => id !== deviceId) : [...prev, deviceId],
    );
  };

  const handleDiscover = async (scanMode: 'lan' | 'range') => {
    setDiscoverError(null);
    if (!runtimeCtx) {
      setDiscoverError('未获取到 NVR 服务上下文，无法发起扫描');
      return;
    }
    if (scanMode === 'range' && !ipRange.trim()) {
      setDiscoverError('请输入局域网私有 IPv4 地址段，例如 192.168.31.100-150 或 192.168.31.0/24');
      ipRangeInputRef.current?.focus();
      return;
    }
    setActiveDiscoverMode(scanMode);
    try {
      const payload: Record<string, unknown> = { mode: scanMode };
      if (scanMode === 'range') {
        payload.ipRange = ipRange.trim();
      }
      const res = await workbenchApiPost<NvrDiscoverResponse>(
        runtimeCtx,
        '/api/cameras/discover',
        payload,
        { timeoutMs: 45_000 },
      );
      if (!res.ok || !res.data) {
        setDiscoverError(res.error || 'ONVIF 扫描失败');
        return;
      }
      const found = Array.isArray(res.data.devices) ? res.data.devices : [];
      setDevices(found);
      setHasScanned(true);
      setLastScanMode(scanMode);
      setLastScannedHosts(res.data.scannedHosts ?? 0);
      setBatchOutcomes({});
      setExpandedCredIds([]);
      // Auto-select the first newly discovered (not already added) camera for quick single-click flow.
      const firstNew = found.find((d) => !d.alreadyAdded);
      setSelectedIds(firstNew ? [firstNew.id] : []);
    } finally {
      setActiveDiscoverMode(null);
    }
  };

  const handleResolveSingle = async () => {
    setDiscoverError(null);
    const target = selectedDevices[0];
    if (!target) {
      setDiscoverError('请先勾选一台已发现的 ONVIF 摄像机');
      return;
    }
    if (!runtimeCtx) {
      setDiscoverError('未获取到 NVR 服务上下文，无法解析 ONVIF 码流');
      return;
    }
    const creds = resolveBatchDeviceCredentials(target.id, sharedCreds, perDeviceCreds);
    if (creds.password && !creds.username) {
      setDiscoverError('填写密码时必须同时填写 ONVIF 用户名');
      return;
    }
    setActiveResolveMode('single');
    try {
      const payload: Record<string, unknown> = { xaddr: target.xaddr };
      if (creds.username) payload.username = creds.username;
      if (creds.password) payload.password = creds.password;
      const res = await workbenchApiPost<NvrOnvifResolveResponse>(
        runtimeCtx,
        '/api/cameras/onvif-resolve',
        payload,
        { timeoutMs: 25_000 },
      );
      if (!res.ok || !res.data?.mainUrl) {
        setDiscoverError(res.error || 'ONVIF 码流解析失败，请检查设备状态或凭据');
        return;
      }
      const nextDraft = applyOnvifResolveToDraft(draft, res.data, creds);
      setDraft(nextDraft);
      setProbeResult(null);
      resetValidation();
      const modelLabel = [res.data.device.manufacturer, res.data.device.model].filter(Boolean).join(' ') || target.ip;
      setResolvedSummary(
        `已通过 ONVIF Profile S 解析 ${modelLabel}：已自动填入主码流${res.data.subUrl ? '与子码流' : ''}，可直接点击「探测码流」或「保存摄像机」。`,
      );
      setMode('manual');
    } finally {
      setActiveResolveMode(null);
    }
  };

  const handleBatchAdd = async () => {
    setDiscoverError(null);
    const targets = selectedDevices;
    if (targets.length === 0) {
      setDiscoverError('请先勾选需要批量添加的 ONVIF 摄像机');
      return;
    }
    if (!runtimeCtx) {
      setDiscoverError('未获取到 NVR 服务上下文，无法批量添加');
      return;
    }
    setActiveResolveMode('batch');
    setBatchOutcomes((prev) => mergePendingBatchOutcomes(prev, targets));

    let savedCount = 0;
    let failedCount = 0;
    const savedHostSet = new Set<string>();
    const savedCamerasById = new Map<string, NvrCameraItem>();

    try {
      for (const dev of targets) {
        const creds = resolveBatchDeviceCredentials(dev.id, sharedCreds, perDeviceCreds);
        if (creds.password && !creds.username) {
          failedCount += 1;
          setBatchOutcomes((prev) => ({
            ...prev,
            [dev.id]: { status: 'error', message: '填写密码时必须同时填写用户名' },
          }));
          continue;
        }
        const resolvePayload: Record<string, unknown> = { xaddr: dev.xaddr };
        if (creds.username) resolvePayload.username = creds.username;
        if (creds.password) resolvePayload.password = creds.password;
        const resolvedRes = await workbenchApiPost<NvrOnvifResolveResponse>(
          runtimeCtx,
          '/api/cameras/onvif-resolve',
          resolvePayload,
          { timeoutMs: 25_000 },
        );
        if (!resolvedRes.ok || !resolvedRes.data?.mainUrl) {
          failedCount += 1;
          setBatchOutcomes((prev) => ({
            ...prev,
            [dev.id]: { status: 'error', message: resolvedRes.error || 'ONVIF 解析失败' },
          }));
          continue;
        }
        const camDraft = applyOnvifResolveToDraft(makeInitialDraft(null), resolvedRes.data, creds);
        const savePayload = buildSaveCameraRequestBody(camDraft, null);
        const saveRes = await workbenchApiPost<{ camera?: NvrCameraItem }>(
          runtimeCtx,
          '/api/cameras/save',
          savePayload,
          { timeoutMs: 60_000 },
        );
        if (!saveRes.ok || !saveRes.data?.camera) {
          failedCount += 1;
          setBatchOutcomes((prev) => ({
            ...prev,
            [dev.id]: { status: 'error', message: saveRes.error || '保存摄像机失败' },
          }));
          continue;
        }
        const savedCamera = saveRes.data.camera;
        savedCount += 1;
        savedHostSet.add(dev.ip);
        savedCamerasById.set(dev.id, savedCamera);
        onSaved(savedCamera);
        setSelectedIds((prev) => prev.filter((id) => id !== dev.id));
        setExpandedCredIds((prev) => prev.filter((id) => id !== dev.id));
        setBatchOutcomes((prev) => ({
          ...prev,
          [dev.id]: { status: 'saved', message: `已添加为「${savedCamera.name}」` },
        }));
      }

      if (savedHostSet.size > 0) {
        setDevices((prev) =>
          prev.map((d) => {
            const savedCamera = savedCamerasById.get(d.id);
            if (savedCamera) {
              return {
                ...d,
                alreadyAdded: true,
                existingCameraId: savedCamera.id,
                existingCameraName: savedCamera.name,
              };
            }
            return savedHostSet.has(d.ip) ? { ...d, alreadyAdded: true } : d;
          }),
        );
      }
      if (failedCount === 0 && savedCount > 0) {
        onClose();
      } else if (failedCount > 0) {
        setDiscoverError(
          `批量添加完成：成功 ${savedCount} 台，失败 ${failedCount} 台。已自动取消勾选成功项，请检查失败设备的凭据或状态后重试。`,
        );
      }
    } finally {
      setActiveResolveMode(null);
    }
  };

  const handleProbe = async () => {
    validation.setFieldErrors({}, null, false);
    if (!editingCamera || draft.mainUrl.trim()) {
      const mainCheck = validateRtspUrl(draft.mainUrl);
      if (!mainCheck.valid) {
        validation.setFieldErrors({ mainUrl: mainCheck.message }, null, true);
        scheduleFocusFirstInvalidField(() => formRef.current);
        return;
      }
    }
    if (!draft.subCleared && draft.subUrl.trim()) {
      const subCheck = validateRtspUrl(draft.subUrl);
      if (!subCheck.valid) {
        validation.setFieldErrors({ subUrl: subCheck.message }, null, true);
        scheduleFocusFirstInvalidField(() => formRef.current);
        return;
      }
    }
    if (!runtimeCtx) {
      validation.setFormError('未获取到 NVR 服务上下文，无法发起探测');
      return;
    }
    setProbing(true);
    try {
      const payload = buildProbeCameraRequestBody(draft, editingCamera);
      const res = await workbenchApiPost<{ probed?: NvrCameraProbed }>(
        runtimeCtx,
        '/api/cameras/probe',
        payload,
        { timeoutMs: 25000 },
      );
      if (!res.ok || !res.data?.probed) {
        validation.setFormError(res.error || 'RTSP 探测失败');
        return;
      }
      setProbeResult(res.data.probed);
    } finally {
      setProbing(false);
    }
  };

  const handleSave = async () => {
    validation.setFieldErrors({}, null, false);
    if (!draft.name.trim()) {
      const msg = '请输入摄像机名称';
      validation.setFieldErrors({ name: msg }, null, true);
      scheduleFocusFirstInvalidField(() => formRef.current);
      return;
    }
    if (!editingCamera || draft.mainUrl.trim()) {
      const mainCheck = validateRtspUrl(draft.mainUrl);
      if (!mainCheck.valid) {
        validation.setFieldErrors({ mainUrl: mainCheck.message }, null, true);
        scheduleFocusFirstInvalidField(() => formRef.current);
        return;
      }
    }
    if (!draft.subCleared && draft.subUrl.trim()) {
      const subCheck = validateRtspUrl(draft.subUrl);
      if (!subCheck.valid) {
        validation.setFieldErrors({ subUrl: subCheck.message }, null, true);
        scheduleFocusFirstInvalidField(() => formRef.current);
        return;
      }
    }
    if (mainPolicy.requiresPasswordReentry && !draft.mainPassword) {
      const msg = '已更改主码流地址，请重新输入主码流 RTSP 密码';
      validation.setFieldErrors({ mainPassword: msg }, null, true);
      scheduleFocusFirstInvalidField(() => formRef.current);
      return;
    }
    if (!draft.subCleared && subPolicy.requiresPasswordReentry && !draft.subPassword) {
      const msg = '已更改子码流地址，请重新输入子码流 RTSP 密码';
      validation.setFieldErrors({ subPassword: msg }, null, true);
      scheduleFocusFirstInvalidField(() => formRef.current);
      return;
    }
    const retentionText = (draft.retentionDays ?? '').trim();
    if (retentionText !== '') {
      const parsedDays = Number(retentionText);
      if (!Number.isInteger(parsedDays) || parsedDays < 1 || parsedDays > 3650) {
        const msg = '独立保留天数需为 1 至 3650 之间的整数，留空则沿用全局保留天数';
        validation.setFieldErrors({ retentionDays: msg }, null, true);
        scheduleFocusFirstInvalidField(() => formRef.current);
        return;
      }
    }

    if (!runtimeCtx) {
      validation.setFormError('未获取到 NVR 服务上下文，无法保存');
      return;
    }
    setSaving(true);
    try {
      const payload = buildSaveCameraRequestBody(draft, editingCamera);
      const res = await workbenchApiPost<{ camera?: NvrCameraItem }>(
        runtimeCtx,
        '/api/cameras/save',
        payload,
        { timeoutMs: 60_000 },
      );
      if (!res.ok || !res.data?.camera) {
        validation.setFormError(res.error || '保存摄像机失败');
        return;
      }
      onSaved(res.data.camera);
      onClose();
    } finally {
      setSaving(false);
    }
  };

  const busy = probing || saving || discovering || resolving;
  const isDiscoverView = !editingCamera && mode === 'discover';

  return (
    <HyperGlassModal
      isOpen={isOpen}
      modalId="nvr-camera-modal"
      title={editingCamera ? `编辑摄像机 · ${editingCamera.name}` : '添加 RTSP 摄像机'}
      subtitle={
        editingCamera
          ? '支持标准 RTSP/RTSPS 摄像机，可先探测或直接保存'
          : '支持局域网 ONVIF 自动发现、IP 段扫描解析，或手动填写 RTSP 地址'
      }
      size="wide"
      triggerElementId={triggerElementId}
      triggerRef={triggerRef}
      closeDisabled={busy}
      dialogTestId="nvr-camera-modal"
      onClose={onClose}
      footerError={isDiscoverView ? null : validation.activeError}
      footerErrorId={errorId}
      footerErrorTestId="nvr-camera-modal-error"
      footer={({ onRequestClose }) => (
        <div className="hg-nvr-modal-footer">
          {isDiscoverView ? (
            <>
              <button
                type="button"
                className="hg-btn"
                onClick={() => setMode('manual')}
                disabled={busy}
                data-testid="nvr-switch-manual-btn"
              >
                切换手动填写 RTSP
              </button>
              <div className="hg-nvr-modal-footer-right">
                <button
                  type="button"
                  className="hg-btn"
                  onClick={onRequestClose}
                  disabled={busy}
                >
                  取消
                </button>
                {useBatchAction ? (
                  <button
                    type="button"
                    className="hg-btn hg-btn-primary"
                    onClick={() => void handleBatchAdd()}
                    disabled={busy}
                    data-testid="nvr-onvif-batch-add-btn"
                  >
                    {activeResolveMode === 'batch'
                      ? '正在批量添加…'
                      : selectionAction.isRetryOnly
                        ? `重试失败项（${selectedDevices.length} 台）`
                        : `批量解析并添加（${selectedDevices.length} 台）`}
                  </button>
                ) : (
                  <button
                    type="button"
                    className="hg-btn hg-btn-primary"
                    onClick={() => void handleResolveSingle()}
                    disabled={busy || selectedDevices.length === 0}
                    data-testid="nvr-onvif-resolve-btn"
                  >
                    {activeResolveMode === 'single' ? '正在解析码流…' : '解析 ONVIF 码流并填入'}
                  </button>
                )}
              </div>
            </>
          ) : (
            <>
              <button
                type="button"
                className="hg-btn"
                onClick={() => void handleProbe()}
                disabled={busy}
                data-testid="nvr-probe-camera-btn"
              >
                {probing ? '正在探测…' : '探测码流'}
              </button>
              <div className="hg-nvr-modal-footer-right">
                <button
                  type="button"
                  className="hg-btn"
                  onClick={onRequestClose}
                  disabled={busy}
                >
                  取消
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-primary"
                  onClick={() => void handleSave()}
                  disabled={busy}
                  data-testid="nvr-save-camera-btn"
                >
                  {saving ? '保存中…' : '保存摄像机'}
                </button>
              </div>
            </>
          )}
        </div>
      )}
    >
      <div ref={formRef} className="hg-nvr-form">
        {!editingCamera ? (
          <div className="hg-nvr-mode-tabs" role="tablist" aria-label="摄像机添加方式">
            <button
              type="button"
              role="tab"
              aria-selected={mode === 'discover'}
              className={`hg-nvr-mode-tab${mode === 'discover' ? ' is-active' : ''}`}
              onClick={() => setMode('discover')}
              disabled={busy}
              data-testid="nvr-mode-discover-tab"
            >
              ONVIF 自动发现
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={mode === 'manual'}
              className={`hg-nvr-mode-tab${mode === 'manual' ? ' is-active' : ''}`}
              onClick={() => setMode('manual')}
              disabled={busy}
              data-testid="nvr-mode-manual-tab"
            >
              手动配置 RTSP
            </button>
          </div>
        ) : null}

        {isDiscoverView ? (
          <div className="hg-nvr-form" data-testid="nvr-onvif-discover-panel">
            {discoverError ? (
              <div className="hg-nvr-banner is-error" role="alert" data-testid="nvr-onvif-error">
                {discoverError}
              </div>
            ) : null}

            <div className="hg-nvr-form-section">
              <h4 className="hg-nvr-section-subtitle">局域网自动发现与 IP 段扫描</h4>
              <div className="hg-nvr-discover-bar">
                <button
                  type="button"
                  className="hg-btn hg-btn-primary"
                  onClick={() => void handleDiscover('lan')}
                  disabled={busy}
                  data-testid="nvr-onvif-lan-scan-btn"
                >
                  {activeDiscoverMode === 'lan' ? '正在扫描局域网…' : '扫描局域网（ONVIF）'}
                </button>
                <div className="hg-nvr-discover-range">
                  <input
                    ref={ipRangeInputRef}
                    type="text"
                    className="hg-text-input"
                    aria-label="局域网 IPv4 扫描范围"
                    placeholder="IP 段，如 192.168.31.100-150 或 192.168.31.0/24"
                    value={ipRange}
                    onChange={(e) => setIpRange(e.target.value)}
                    disabled={busy}
                    data-testid="nvr-onvif-ip-range-input"
                  />
                  <button
                    type="button"
                    className="hg-btn"
                    onClick={() => void handleDiscover('range')}
                    disabled={busy}
                    data-testid="nvr-onvif-range-scan-btn"
                  >
                    {activeDiscoverMode === 'range' ? '扫描中…' : '扫描 IP 段'}
                  </button>
                </div>
              </div>
              <p className="hg-field-hint">
                优先通过 WS-Discovery 组播自动发现同网段 ONVIF 摄像机；若跨子网或组播受限，可输入不超过 254 台主机的内网 RFC1918 IP 段进行扫描。
              </p>
            </div>

            {devices.length > 0 ? (
              <div className="hg-nvr-form-section">
                <div className="hg-nvr-section-head-row">
                  <h4 className="hg-nvr-section-subtitle">
                    已发现 {devices.length} 台 ONVIF 设备
                    {lastScannedHosts > 0 ? `（共扫描 ${lastScannedHosts} 个主机）` : ''}
                  </h4>
                  <span className="hg-field-hint">
                    已选 {selectedDevices.length} 台
                  </span>
                </div>
                <div className="hg-nvr-device-list" data-testid="nvr-onvif-device-list">
                  {devices.map((dev) => {
                    const outcome = batchOutcomes[dev.id];
                    const isSavedInBatch = outcome?.status === 'saved';
                    const checked = !isSavedInBatch && selectedIds.includes(dev.id);
                    const credsExpanded = expandedCredIds.includes(dev.id);
                    const customCreds = perDeviceCreds[dev.id] ?? { username: '', password: '' };
                    const displayTitle = dev.name || `ONVIF ${dev.ip}`;
                    const showPerDeviceCreds =
                      checked &&
                      (useBatchAction ||
                        Boolean(customCreds.username || customCreds.password));
                    const subtitleParts = [
                      dev.manufacturer,
                      dev.model && dev.model !== dev.name ? dev.model : '',
                      `${dev.ip}:${dev.port}`,
                    ].filter(Boolean);
                    return (
                      <div
                        key={dev.id}
                        className={`hg-nvr-device-card${checked ? ' is-selected' : ''}`}
                        data-testid="nvr-onvif-device-item"
                      >
                        <div className="hg-nvr-device-row">
                          <div className="hg-nvr-device-main">
                            <HyperGlassCheckbox
                              id={`nvr-onvif-dev-${dev.ip}-${dev.port}`}
                              checked={checked}
                              onChange={(nextChecked) => toggleSelectDevice(dev.id, nextChecked)}
                              className="hg-nvr-device-check"
                              label={
                                <span className="hg-nvr-device-info">
                                  <span className="hg-nvr-device-title">{displayTitle}</span>
                                  <span className="hg-nvr-device-meta hg-tabular-nums">
                                    {subtitleParts.join(' · ')}
                                  </span>
                                </span>
                              }
                              disabled={busy || isSavedInBatch}
                            />
                          </div>
                          <div className="hg-nvr-device-badges">
                            <span className="hg-nvr-device-badge">
                              {dev.source === 'ip-scan' ? 'IP 段扫描' : 'WS-Discovery'}
                            </span>
                            {dev.alreadyAdded ? (
                              <span
                                className="hg-nvr-device-badge is-added"
                                data-testid="nvr-onvif-already-added-badge"
                              >
                                已添加{dev.existingCameraName ? `（${dev.existingCameraName}）` : ''}
                              </span>
                            ) : null}
                            {outcome?.status === 'saved' ? (
                              <span className="hg-nvr-device-badge is-success">{outcome.message || '已添加'}</span>
                            ) : null}
                            {outcome?.status === 'error' ? (
                              <span className="hg-nvr-device-badge is-error">{outcome.message || '失败'}</span>
                            ) : null}
                            {showPerDeviceCreds ? (
                              <button
                                type="button"
                                className="hg-btn hg-btn-sm"
                                onClick={() => toggleExpandDeviceCreds(dev.id)}
                                disabled={busy}
                              >
                                {credsExpanded ? '收起独立凭据' : '独立凭据'}
                              </button>
                            ) : null}
                          </div>
                        </div>

                        {showPerDeviceCreds && credsExpanded ? (
                          <div className="hg-nvr-per-device-creds hg-wb-grid-2">
                            <div>
                              <label className="hg-field-label" htmlFor={`nvr-onvif-user-${dev.ip}`}>
                                独立用户名（留空使用统一凭据）
                              </label>
                              <input
                                id={`nvr-onvif-user-${dev.ip}`}
                                type="text"
                                className="hg-text-input"
                                placeholder={sharedCreds.username || 'admin'}
                                value={customCreds.username}
                                onChange={(e) =>
                                  setPerDeviceCreds((prev) => ({
                                    ...prev,
                                    [dev.id]: { ...customCreds, username: e.target.value },
                                  }))
                                }
                                disabled={busy}
                              />
                            </div>
                            <div>
                              <label className="hg-field-label" htmlFor={`nvr-onvif-pass-${dev.ip}`}>
                                独立密码
                              </label>
                              <HyperGlassPasswordInput
                                id={`nvr-onvif-pass-${dev.ip}`}
                                className="hg-text-input"
                                placeholder="留空使用统一密码"
                                value={customCreds.password}
                                onChange={(e) =>
                                  setPerDeviceCreds((prev) => ({
                                    ...prev,
                                    [dev.id]: { ...customCreds, password: e.target.value },
                                  }))
                                }
                                disabled={busy}
                              />
                            </div>
                          </div>
                        ) : null}
                      </div>
                    );
                  })}
                </div>
              </div>
            ) : hasScanned ? (
              <div className="hg-nvr-discover-empty" data-testid="nvr-onvif-empty-state">
                <strong>未发现可用的 ONVIF 摄像机</strong>
                <span>
                  {lastScanMode === 'lan'
                    ? '当前局域网未收到 ONVIF 组播应答。请确认摄像机已开启 ONVIF 功能，或尝试输入私有 IPv4 网段进行单播扫描，也可直接切换手动填写 RTSP 地址。'
                    : '指定 IP 段内未检测到 ONVIF 服务端口。请核对摄像机 IP 与端口，或切换手动填写 RTSP 地址。'}
                </span>
                <div className="hg-nvr-actions-row">
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    onClick={() => ipRangeInputRef.current?.focus()}
                  >
                    输入 IP 段扫描
                  </button>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    onClick={() => setMode('manual')}
                  >
                    手动配置 RTSP
                  </button>
                </div>
              </div>
            ) : (
              <div className="hg-nvr-discover-empty">
                <span>点击上方「扫描局域网（ONVIF）」自动查找同网段摄像机，或输入局域网 IP 段进行扫描。</span>
              </div>
            )}

            {devices.length > 0 ? (
              <div className="hg-nvr-form-section">
                <h4 className="hg-nvr-section-subtitle">
                  {selectedDevices.length > 1 ? '统一 ONVIF 凭据（可选独立覆盖）' : 'ONVIF 登录凭据'}
                </h4>
                <div className="hg-wb-grid-2">
                  <div>
                    <label className="hg-field-label" htmlFor="nvr-onvif-username">
                      ONVIF 用户名
                    </label>
                    <input
                      id="nvr-onvif-username"
                      type="text"
                      className="hg-text-input"
                      placeholder="admin（免认证设备可留空）"
                      value={sharedCreds.username}
                      onChange={(e) => setSharedCreds((prev) => ({ ...prev, username: e.target.value }))}
                      disabled={busy}
                      data-testid="nvr-onvif-username-input"
                    />
                  </div>
                  <div>
                    <label className="hg-field-label" htmlFor="nvr-onvif-password">
                      ONVIF 密码
                    </label>
                    <HyperGlassPasswordInput
                      id="nvr-onvif-password"
                      className="hg-text-input"
                      placeholder="无密码可留空"
                      value={sharedCreds.password}
                      onChange={(e) => setSharedCreds((prev) => ({ ...prev, password: e.target.value }))}
                      disabled={busy}
                      data-testid="nvr-onvif-password-input"
                    />
                  </div>
                </div>
                <p className="hg-field-hint">
                  凭据仅用于通过 ONVIF Profile S 获取主/子码流 RTSP 地址，并在你确认保存时写入本机私有凭据库，不会被记录到日志。
                </p>
              </div>
            ) : null}
          </div>
        ) : (
          <>
            {resolvedSummary ? (
              <div className="hg-nvr-notice-box" data-testid="nvr-onvif-resolved-banner">
                <strong>ONVIF 已自动填入：</strong>
                <span>{resolvedSummary}</span>
              </div>
            ) : null}

            <div className="hg-nvr-form-row">
              <label className="hg-field-label" htmlFor="nvr-cam-name">
                摄像机名称
              </label>
              <input
                id="nvr-cam-name"
                type="text"
                className="hg-text-input"
                placeholder="例如：大门口 / 车库 / 客厅"
                maxLength={60}
                value={draft.name}
                {...validation.getFieldAriaProps('name', { errorId })}
                onChange={(e) => {
                  setDraft((prev) => ({ ...prev, name: e.target.value }));
                  validation.clearFieldError('name');
                }}
                data-testid="nvr-cam-name-input"
              />
            </div>

            <div className="hg-nvr-form-section">
              <h4 className="hg-nvr-section-subtitle">主码流（用于高清录像与高清预览）</h4>
              <div className="hg-nvr-form-row">
                <label className="hg-field-label" htmlFor="nvr-cam-main-url">
                  主码流 RTSP 地址
                </label>
                <input
                  id="nvr-cam-main-url"
                  type="text"
                  className="hg-text-input"
                  placeholder={
                    editingCamera
                      ? `留空保留已保存地址（${editingCamera.mainUrlMasked}）`
                      : 'rtsp://192.168.31.120:554/Streaming/Channels/101'
                  }
                  value={draft.mainUrl}
                  {...validation.getFieldAriaProps('mainUrl', { errorId })}
                  onChange={(e) => {
                    setDraft((prev) => ({ ...prev, mainUrl: e.target.value, mainUrlDirty: true }));
                    validation.clearFieldError('mainUrl');
                  }}
                  data-testid="nvr-cam-main-url-input"
                />
              </div>
              <div className="hg-wb-grid-2">
                <div>
                  <label className="hg-field-label" htmlFor="nvr-cam-main-user">
                    主码流用户名（可选）
                  </label>
                  <input
                    id="nvr-cam-main-user"
                    type="text"
                    className="hg-text-input"
                    placeholder={editingCamera?.hasMainCredentials ? '留空沿用已保存用户名' : 'admin'}
                    value={draft.mainUsername}
                    onChange={(e) => {
                      setDraft((prev) => ({ ...prev, mainUsername: e.target.value }));
                      validation.clearFieldError();
                    }}
                  />
                </div>
                <div>
                  <label className="hg-field-label" htmlFor="nvr-cam-main-pass">
                    主码流密码（可选）
                  </label>
                  <HyperGlassPasswordInput
                    id="nvr-cam-main-pass"
                    className="hg-text-input"
                    placeholder={editingCamera?.hasMainCredentials ? '留空沿用已保存密码' : '无密码留空'}
                    value={draft.mainPassword}
                    {...validation.getFieldAriaProps('mainPassword', { errorId })}
                    onChange={(e) => {
                      setDraft((prev) => ({ ...prev, mainPassword: e.target.value }));
                      validation.clearFieldError('mainPassword');
                    }}
                  />
                </div>
              </div>
              <p className={`hg-field-hint ${mainPolicy.requiresPasswordReentry ? 'is-warn' : ''}`}>
                {mainPolicy.hintText}
              </p>
            </div>

            <div className="hg-nvr-form-section">
              <div className="hg-nvr-section-head-row">
                <h4 className="hg-nvr-section-subtitle">流畅子码流（可选 · 用于移动端/HEVC回退）</h4>
                {editingCamera?.subUrlMasked && !draft.subCleared ? (
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    onClick={() => {
                      setDraft((prev) => ({
                        ...prev,
                        subUrl: '',
                        subUrlDirty: true,
                        subCleared: true,
                        subUsername: '',
                        subPassword: '',
                      }));
                      validation.clearFieldError('subPassword');
                    }}
                  >
                    清除子码流
                  </button>
                ) : null}
              </div>
              <div className="hg-nvr-form-row">
                <label className="hg-field-label" htmlFor="nvr-cam-sub-url">
                  子码流 RTSP 地址
                </label>
                <input
                  id="nvr-cam-sub-url"
                  type="text"
                  className="hg-text-input"
                  placeholder={
                    editingCamera?.subUrlMasked && !draft.subCleared
                      ? `留空保留已保存地址（${editingCamera.subUrlMasked}）`
                      : '可选：rtsp://192.168.31.120:554/Streaming/Channels/102'
                  }
                  value={draft.subUrl}
                  {...validation.getFieldAriaProps('subUrl', { errorId })}
                  onChange={(e) => {
                    setDraft((prev) => ({
                      ...prev,
                      subUrl: e.target.value,
                      subUrlDirty: true,
                      subCleared: false,
                    }));
                    validation.clearFieldError('subUrl');
                  }}
                />
              </div>
              <div className="hg-wb-grid-2">
                <div>
                  <label className="hg-field-label" htmlFor="nvr-cam-sub-user">
                    子码流用户名（可选）
                  </label>
                  <input
                    id="nvr-cam-sub-user"
                    type="text"
                    className="hg-text-input"
                    placeholder={editingCamera?.hasSubCredentials ? '留空沿用已保存用户名' : '留空则按需填写'}
                    value={draft.subUsername}
                    onChange={(e) => {
                      setDraft((prev) => ({ ...prev, subUsername: e.target.value }));
                      validation.clearFieldError();
                    }}
                  />
                </div>
                <div>
                  <label className="hg-field-label" htmlFor="nvr-cam-sub-pass">
                    子码流密码（可选）
                  </label>
                  <HyperGlassPasswordInput
                    id="nvr-cam-sub-pass"
                    className="hg-text-input"
                    placeholder={editingCamera?.hasSubCredentials ? '留空沿用已保存密码' : '无密码留空'}
                    value={draft.subPassword}
                    {...validation.getFieldAriaProps('subPassword', { errorId })}
                    onChange={(e) => {
                      setDraft((prev) => ({ ...prev, subPassword: e.target.value }));
                      validation.clearFieldError('subPassword');
                    }}
                  />
                </div>
              </div>
              {editingCamera?.subUrlMasked && !draft.subCleared ? (
                <p className={`hg-field-hint ${subPolicy.requiresPasswordReentry ? 'is-warn' : ''}`}>
                  {subPolicy.hintText}
                </p>
              ) : null}
            </div>

            <div className="hg-nvr-form-row">
              <label className="hg-field-label" htmlFor="nvr-cam-retention-days">
                独立录像保留天数（可选 · 1–3650 天）
              </label>
              <HyperGlassNumberInput
                id="nvr-cam-retention-days"
                min={1}
                max={3650}
                step={1}
                unit="天"
                stepperLabel="独立录像保留天数"
                placeholder="留空则沿用存储页全局保留天数"
                value={draft.retentionDays ?? ''}
                {...validation.getFieldAriaProps('retentionDays', { errorId })}
                onChange={(value) => {
                  setDraft((prev) => ({ ...prev, retentionDays: value }));
                  validation.clearFieldError('retentionDays');
                }}
                data-testid="nvr-cam-retention-days-input"
              />
              <p className="hg-field-hint">
                设置后该摄像机的旧录像将按此天数独立清理，不影响其他摄像机的保留周期。
              </p>
            </div>

            <PreferenceGroup recessed>
              <PreferenceSwitchRow
                id="nvr-cam-enabled"
                title="启用摄像机接入"
                checked={draft.enabled}
                onChange={(checked) => setDraft((prev) => ({ ...prev, enabled: checked }))}
              />
              <PreferenceSwitchRow
                id="nvr-cam-recording"
                title="持续录像写入存储"
                checked={draft.recordingEnabled}
                onChange={(checked) => setDraft((prev) => ({ ...prev, recordingEnabled: checked }))}
              />
              <PreferenceSwitchRow
                id="nvr-cam-audio"
                title="启用音频采集与播放"
                checked={draft.audioEnabled}
                onChange={(checked) => setDraft((prev) => ({ ...prev, audioEnabled: checked }))}
              />
            </PreferenceGroup>

            {probeResult ? (
              <div className="hg-nvr-probe-box" data-testid="nvr-probe-result">
                <div>
                  <strong>主码流探测：</strong>
                  <span>{formatStreamProbeSummary(probeResult.main)}</span>
                </div>
                <div>
                  <strong>子码流探测：</strong>
                  <span>{formatStreamProbeSummary(probeResult.sub)}</span>
                </div>
                {probeResult.error ? (
                  <div className="hg-field-hint is-warn">提示：{probeResult.error}</div>
                ) : null}
              </div>
            ) : null}
          </>
        )}
      </div>
    </HyperGlassModal>
  );
};
