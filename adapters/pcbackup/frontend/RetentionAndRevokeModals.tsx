import React from 'react';
import { AdaptivePicker } from '../../../frontend/src/components/AdaptivePicker';
import { HyperGlassModal } from '../../../frontend/src/components/HyperGlassModal';
import { HyperGlassNumberInput } from '../../../frontend/src/components/HyperGlassNumberInput';
import type {
  PcBackupDeviceItem,
  PcBackupJobItem,
  PcBackupRetentionMode,
} from './model';
import { PCBACKUP_RETENTION_MODE_OPTIONS } from './presentationModel';

export interface RevokeDeviceModalProps {
  revokeTargetDevice: PcBackupDeviceItem | null;
  deviceDisplayLabels: ReadonlyMap<string, string>;
  mutationBusy: boolean;
  revokeModalError: string | null;
  onClose: () => void;
  onConfirmRevoke: () => void;
}

export const RevokeDeviceModal: React.FC<RevokeDeviceModalProps> = ({
  revokeTargetDevice,
  deviceDisplayLabels,
  mutationBusy,
  revokeModalError,
  onClose,
  onConfirmRevoke,
}) => {
  return (
    <HyperGlassModal
      isOpen={Boolean(revokeTargetDevice)}
      modalId="pcbackup-revoke-device-modal"
      title="吊销 Windows 电脑同步授权"
      subtitle={
        revokeTargetDevice
          ? (deviceDisplayLabels.get(revokeTargetDevice.deviceId) ?? revokeTargetDevice.deviceName)
          : undefined
      }
      closeDisabled={mutationBusy}
      dialogTestId="pcbackup-revoke-device-dialog"
      onClose={onClose}
      footer={({ onRequestClose }) => (
        <>
          <button type="button" className="hg-btn" disabled={mutationBusy} onClick={onRequestClose}>
            取消
          </button>
          <button
            type="button"
            className="hg-btn hg-btn-danger"
            disabled={mutationBusy}
            onClick={onConfirmRevoke}
            data-testid="pcbackup-confirm-revoke-device-btn"
          >
            {mutationBusy ? '正在吊销…' : '确认吊销此设备'}
          </button>
        </>
      )}
    >
      <div className="hg-workbench-stack" style={{ gap: 12 }}>
        <div className="hg-modal-danger-box">
          吊销后，该 Windows 电脑持有的设备令牌与进行中的未提交会话将立即失效，后续同步请求将被 NAS 拒绝；
          <strong>已经提交写入到 NAS 存储池的历史备份文件将完整保留，不会被删除。</strong>
        </div>
        {revokeModalError ? (
          <div
            className="hg-modal-danger-box"
            role="alert"
            data-testid="pcbackup-revoke-error"
          >
            {revokeModalError}
          </div>
        ) : null}
      </div>
    </HyperGlassModal>
  );
};

export interface RetentionPolicyModalProps {
  retentionEditJob: PcBackupJobItem | null;
  editRetentionMode: PcBackupRetentionMode;
  editRetentionMaxVersions: number;
  editRetentionDays: number;
  retentionModalBusy: boolean;
  retentionModalError: string | null;
  onChangeMode: (mode: PcBackupRetentionMode) => void;
  onChangeMaxVersions: (value: number) => void;
  onChangeDays: (value: number) => void;
  onClose: () => void;
  onSave: () => void;
}

export const RetentionPolicyModal: React.FC<RetentionPolicyModalProps> = ({
  retentionEditJob,
  editRetentionMode,
  editRetentionMaxVersions,
  editRetentionDays,
  retentionModalBusy,
  retentionModalError,
  onChangeMode,
  onChangeMaxVersions,
  onChangeDays,
  onClose,
  onSave,
}) => {
  return (
    <HyperGlassModal
      isOpen={Boolean(retentionEditJob)}
      modalId="pcbackup-retention-modal"
      title="配置历史版本保留策略"
      subtitle={
        retentionEditJob
          ? `${retentionEditJob.pcName} · ${retentionEditJob.nasTargetPath}`
          : undefined
      }
      closeDisabled={retentionModalBusy}
      dialogTestId="pcbackup-retention-dialog"
      onClose={onClose}
      footer={({ onRequestClose }) => (
        <>
          <button type="button" className="hg-btn" disabled={retentionModalBusy} onClick={onRequestClose}>
            取消
          </button>
          <button
            type="button"
            className="hg-btn hg-btn-primary"
            disabled={retentionModalBusy}
            onClick={onSave}
            data-testid="pcbackup-save-retention-btn"
          >
            {retentionModalBusy ? '正在保存…' : '保存保留策略'}
          </button>
        </>
      )}
    >
      <div className="hg-workbench-stack" style={{ gap: 12 }}>
        <div>
          <label className="hg-field-label" htmlFor="pcbackup-edit-retention-mode">
            保留模式
          </label>
          <AdaptivePicker
            id="pcbackup-edit-retention-mode"
            sheetTitle="选择历史版本保留模式"
            variant="dual-line"
            options={PCBACKUP_RETENTION_MODE_OPTIONS}
            value={editRetentionMode}
            onChange={onChangeMode}
            testId="pcbackup-edit-retention-mode"
          />
        </div>
        {editRetentionMode === 'count' ? (
          <div>
            <label className="hg-field-label" htmlFor="pcbackup-edit-retention-count">
              每个文件最多保留历史版本数（1–1000）
            </label>
            <HyperGlassNumberInput
              id="pcbackup-edit-retention-count"
              stepperLabel="每个文件最多保留历史版本数"
              min={1}
              max={1000}
              step={1}
              inputClassName="hg-tabular-nums"
              value={editRetentionMaxVersions}
              disabled={retentionModalBusy}
              onChange={(val) => onChangeMaxVersions(Number(val) || 1)}
              data-testid="pcbackup-edit-retention-count"
            />
          </div>
        ) : editRetentionMode === 'days' ? (
          <div>
            <label className="hg-field-label" htmlFor="pcbackup-edit-retention-days">
              历史版本保留天数（1–3650 天）
            </label>
            <HyperGlassNumberInput
              id="pcbackup-edit-retention-days"
              stepperLabel="历史版本保留天数"
              min={1}
              max={3650}
              step={1}
              unit="天"
              inputClassName="hg-tabular-nums"
              value={editRetentionDays}
              disabled={retentionModalBusy}
              onChange={(val) => onChangeDays(Number(val) || 1)}
              data-testid="pcbackup-edit-retention-days"
            />
          </div>
        ) : (
          <div className="hg-modal-info-box">
            关闭历史版本后，后续备份提交将不再归档旧版本，已归档的历史版本仍保留在归档目录中可供恢复。
          </div>
        )}
        <div className="hg-modal-info-box">
          保存后，若选择按版本数或按天数保留，系统会立即按新规则清理已过期的历史版本，且不会触碰当前最新备份镜像。
        </div>
        {retentionModalError ? (
          <div className="hg-modal-danger-box" role="alert" data-testid="pcbackup-retention-error">
            {retentionModalError}
          </div>
        ) : null}
      </div>
    </HyperGlassModal>
  );
};
