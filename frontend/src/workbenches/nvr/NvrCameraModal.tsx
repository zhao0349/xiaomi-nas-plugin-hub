import React, { useEffect, useMemo, useState } from 'react';
import { HyperGlassCheckbox } from '../../components/HyperGlassCheckbox';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import {
  buildProbeCameraRequestBody,
  buildSaveCameraRequestBody,
  formatStreamProbeSummary,
  resolveRtspEditPasswordPolicy,
  type NvrCameraDraft,
  type NvrCameraItem,
  type NvrCameraProbed,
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
  const [draft, setDraft] = useState<NvrCameraDraft>(() => makeInitialDraft(editingCamera));
  const [probing, setProbing] = useState(false);
  const [saving, setSaving] = useState(false);
  const [probeResult, setProbeResult] = useState<NvrCameraProbed | null>(editingCamera?.probed ?? null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [invalidField, setInvalidField] = useState<'name' | 'mainUrl' | 'subUrl' | null>(null);

  useEffect(() => {
    if (isOpen) {
      setDraft(makeInitialDraft(editingCamera));
      setProbeResult(editingCamera?.probed ?? null);
      setErrorMsg(null);
      setInvalidField(null);
      setProbing(false);
      setSaving(false);
    }
  }, [isOpen, editingCamera]);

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

  const handleProbe = async () => {
    setErrorMsg(null);
    setInvalidField(null);
    if (!editingCamera || draft.mainUrl.trim()) {
      const mainCheck = validateRtspUrl(draft.mainUrl);
      if (!mainCheck.valid) {
        setInvalidField('mainUrl');
        setErrorMsg(mainCheck.message);
        return;
      }
    }
    if (!draft.subCleared && draft.subUrl.trim()) {
      const subCheck = validateRtspUrl(draft.subUrl);
      if (!subCheck.valid) {
        setInvalidField('subUrl');
        setErrorMsg(subCheck.message);
        return;
      }
    }
    if (!runtimeCtx) {
      setErrorMsg('未获取到 NVR 服务上下文，无法发起探测');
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
        setErrorMsg(res.error || 'RTSP 探测失败');
        return;
      }
      setProbeResult(res.data.probed);
    } finally {
      setProbing(false);
    }
  };

  const handleSave = async () => {
    setErrorMsg(null);
    setInvalidField(null);
    if (!draft.name.trim()) {
      setInvalidField('name');
      setErrorMsg('请输入摄像机名称');
      return;
    }
    if (!editingCamera || draft.mainUrl.trim()) {
      const mainCheck = validateRtspUrl(draft.mainUrl);
      if (!mainCheck.valid) {
        setInvalidField('mainUrl');
        setErrorMsg(mainCheck.message);
        return;
      }
    }
    if (!draft.subCleared && draft.subUrl.trim()) {
      const subCheck = validateRtspUrl(draft.subUrl);
      if (!subCheck.valid) {
        setInvalidField('subUrl');
        setErrorMsg(subCheck.message);
        return;
      }
    }
    if (mainPolicy.requiresPasswordReentry && !draft.mainPassword) {
      setErrorMsg('已更改主码流地址，请重新输入主码流 RTSP 密码');
      return;
    }
    if (!draft.subCleared && subPolicy.requiresPasswordReentry && !draft.subPassword) {
      setErrorMsg('已更改子码流地址，请重新输入子码流 RTSP 密码');
      return;
    }

    if (!runtimeCtx) {
      setErrorMsg('未获取到 NVR 服务上下文，无法保存');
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
        setErrorMsg(res.error || '保存摄像机失败');
        return;
      }
      onSaved(res.data.camera);
      onClose();
    } finally {
      setSaving(false);
    }
  };

  return (
    <HyperGlassModal
      isOpen={isOpen}
      modalId="nvr-camera-modal"
      title={editingCamera ? `编辑摄像机 · ${editingCamera.name}` : '添加 RTSP 摄像机'}
      subtitle="支持标准 RTSP/RTSPS 摄像机，可先探测或直接保存"
      size="wide"
      triggerElementId={triggerElementId}
      triggerRef={triggerRef}
      closeDisabled={probing || saving}
      dialogTestId="nvr-camera-modal"
      onClose={onClose}
      footer={({ onRequestClose }) => (
        <div className="hg-nvr-modal-footer">
          <button
            type="button"
            className="hg-btn"
            onClick={() => void handleProbe()}
            disabled={probing || saving}
            data-testid="nvr-probe-camera-btn"
          >
            {probing ? '正在探测…' : '探测码流'}
          </button>
          <div className="hg-nvr-modal-footer-right">
            <button
              type="button"
              className="hg-btn"
              onClick={onRequestClose}
              disabled={probing || saving}
            >
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              onClick={() => void handleSave()}
              disabled={probing || saving}
              data-testid="nvr-save-camera-btn"
            >
              {saving ? '保存中…' : '保存摄像机'}
            </button>
          </div>
        </div>
      )}
    >
      <div className="hg-nvr-form">
        {errorMsg ? (
          <div id="nvr-camera-modal-error" className="hg-nvr-banner is-error" role="alert">
            {errorMsg}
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
            aria-invalid={invalidField === 'name' ? true : undefined}
            aria-describedby={invalidField === 'name' && errorMsg ? 'nvr-camera-modal-error' : undefined}
            onChange={(e) => {
              setDraft((prev) => ({ ...prev, name: e.target.value }));
              if (errorMsg) {
                setErrorMsg(null);
              }
              if (invalidField) {
                setInvalidField(null);
              }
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
              aria-invalid={invalidField === 'mainUrl' ? true : undefined}
              aria-describedby={invalidField === 'mainUrl' && errorMsg ? 'nvr-camera-modal-error' : undefined}
              onChange={(e) => {
                setDraft((prev) => ({ ...prev, mainUrl: e.target.value, mainUrlDirty: true }));
                if (errorMsg) {
                  setErrorMsg(null);
                }
                if (invalidField) {
                  setInvalidField(null);
                }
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
                onChange={(e) => setDraft((prev) => ({ ...prev, mainUsername: e.target.value }))}
              />
            </div>
            <div>
              <label className="hg-field-label" htmlFor="nvr-cam-main-pass">
                主码流密码（可选）
              </label>
              <input
                id="nvr-cam-main-pass"
                type="password"
                className="hg-text-input"
                placeholder={editingCamera?.hasMainCredentials ? '留空沿用已保存密码' : '无密码留空'}
                value={draft.mainPassword}
                onChange={(e) => setDraft((prev) => ({ ...prev, mainPassword: e.target.value }))}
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
                onClick={() =>
                  setDraft((prev) => ({
                    ...prev,
                    subUrl: '',
                    subUrlDirty: true,
                    subCleared: true,
                    subUsername: '',
                    subPassword: '',
                  }))
                }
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
              aria-invalid={invalidField === 'subUrl' ? true : undefined}
              aria-describedby={invalidField === 'subUrl' && errorMsg ? 'nvr-camera-modal-error' : undefined}
              onChange={(e) => {
                setDraft((prev) => ({
                  ...prev,
                  subUrl: e.target.value,
                  subUrlDirty: true,
                  subCleared: false,
                }));
                if (errorMsg) {
                  setErrorMsg(null);
                }
                if (invalidField) {
                  setInvalidField(null);
                }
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
                onChange={(e) => setDraft((prev) => ({ ...prev, subUsername: e.target.value }))}
              />
            </div>
            <div>
              <label className="hg-field-label" htmlFor="nvr-cam-sub-pass">
                子码流密码（可选）
              </label>
              <input
                id="nvr-cam-sub-pass"
                type="password"
                className="hg-text-input"
                placeholder={editingCamera?.hasSubCredentials ? '留空沿用已保存密码' : '无密码留空'}
                value={draft.subPassword}
                onChange={(e) => setDraft((prev) => ({ ...prev, subPassword: e.target.value }))}
              />
            </div>
          </div>
          {editingCamera?.subUrlMasked && !draft.subCleared ? (
            <p className={`hg-field-hint ${subPolicy.requiresPasswordReentry ? 'is-warn' : ''}`}>
              {subPolicy.hintText}
            </p>
          ) : null}
        </div>

        <div className="hg-nvr-form-checks">
          <HyperGlassCheckbox
            id="nvr-cam-enabled"
            checked={draft.enabled}
            onChange={(checked) => setDraft((prev) => ({ ...prev, enabled: checked }))}
            label="启用摄像机接入"
          />
          <HyperGlassCheckbox
            id="nvr-cam-recording"
            checked={draft.recordingEnabled}
            onChange={(checked) => setDraft((prev) => ({ ...prev, recordingEnabled: checked }))}
            label="持续录像写入存储"
          />
          <HyperGlassCheckbox
            id="nvr-cam-audio"
            checked={draft.audioEnabled}
            onChange={(checked) => setDraft((prev) => ({ ...prev, audioEnabled: checked }))}
            label="启用音频采集与播放"
          />
        </div>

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
      </div>
    </HyperGlassModal>
  );
};
