import React from 'react';
import { AdaptivePicker } from '../../components/AdaptivePicker';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import { HyperGlassNumberInput } from '../../components/HyperGlassNumberInput';
import { HyperGlassTextarea } from '../../components/HyperGlassTextarea';
import { SegmentedControl } from '../../components/SegmentedControl';
import { TransferRouteSummary } from '../../components/TransferRouteSummary';
import {
  CLOUD_SYNC_CONFLICT_POLICY_OPTIONS,
  CLOUD_SYNC_PROVIDERS,
  type CloudSyncConflictPolicy,
  type CloudSyncDirection,
  type CloudSyncProviderId,
  WEBDAV_SCHEDULE_OPTIONS,
  type WebdavSchedule,
} from '../../lib/pluginWorkbenches';
import type { useFormValidation } from '../../lib/useFormValidation';
import type { CloudSyncTaskFormField } from './types';

export interface CloudSyncTaskModalProps {
  providerId: CloudSyncProviderId;
  isOpen: boolean;
  editingTaskId: string | null;
  folderPickerOpen: boolean;
  mutationBusy: boolean;
  triggerElementId: string;
  formRef: React.RefObject<HTMLDivElement | null>;
  errorId: string;
  validation: ReturnType<typeof useFormValidation<CloudSyncTaskFormField>>;
  name: string;
  direction: CloudSyncDirection;
  conflictPolicy: CloudSyncConflictPolicy;
  nasPath: string;
  cloudPath: string;
  schedule: WebdavSchedule;
  excludeGlobs: string;
  excludeExtensions: string;
  maxFileSizeMb: string;
  uploadLimitKbps: string;
  downloadLimitKbps: string;
  onNameChange: (val: string) => void;
  onDirectionChange: (val: CloudSyncDirection) => void;
  onConflictPolicyChange: (val: CloudSyncConflictPolicy) => void;
  onOpenFolderPicker: () => void;
  onCloudPathChange: (val: string) => void;
  onScheduleChange: (val: WebdavSchedule) => void;
  onExcludeGlobsChange: (val: string) => void;
  onExcludeExtensionsChange: (val: string) => void;
  onMaxFileSizeMbChange: (val: string) => void;
  onUploadLimitKbpsChange: (val: string) => void;
  onDownloadLimitKbpsChange: (val: string) => void;
  onClose: () => void;
  onSave: () => void;
}

export const CloudSyncTaskModal: React.FC<CloudSyncTaskModalProps> = ({
  providerId,
  isOpen,
  editingTaskId,
  folderPickerOpen,
  mutationBusy,
  triggerElementId,
  formRef,
  errorId,
  validation,
  name,
  direction,
  conflictPolicy,
  nasPath,
  cloudPath,
  schedule,
  excludeGlobs,
  excludeExtensions,
  maxFileSizeMb,
  uploadLimitKbps,
  downloadLimitKbps,
  onNameChange,
  onDirectionChange,
  onConflictPolicyChange,
  onOpenFolderPicker,
  onCloudPathChange,
  onScheduleChange,
  onExcludeGlobsChange,
  onExcludeExtensionsChange,
  onMaxFileSizeMbChange,
  onUploadLimitKbpsChange,
  onDownloadLimitKbpsChange,
  onClose,
  onSave,
}) => {
  const providerMeta = CLOUD_SYNC_PROVIDERS[providerId];

  return (
    <HyperGlassModal
      isOpen={isOpen}
      modalId={`cloudsync-new-task-modal-${providerId}`}
      title={
        editingTaskId
          ? `编辑${providerMeta.providerName}同步任务`
          : `新建${providerMeta.providerName}同步任务`
      }
      coveredByNestedModal={folderPickerOpen}
      closeDisabled={mutationBusy}
      triggerElementId={triggerElementId}
      backdropTestId="cloudsync-new-task-modal"
      closeAriaLabel={editingTaskId ? '关闭编辑同步任务弹窗' : '关闭新建同步任务弹窗'}
      closeButtonAutoFocus
      onClose={onClose}
      footerError={validation.activeError}
      footerErrorId={errorId}
      footerErrorTestId="cloudsync-new-task-error"
      footer={({ onRequestClose }) => (
        <>
          <button type="button" className="hg-btn" disabled={mutationBusy} onClick={onRequestClose}>
            取消
          </button>
          <button
            type="button"
            className="hg-btn hg-btn-primary"
            disabled={mutationBusy}
            onClick={onSave}
            data-testid="cloudsync-save-task-btn"
          >
            {mutationBusy ? '正在保存…' : editingTaskId ? '保存修改' : '保存任务'}
          </button>
        </>
      )}
    >
      <div ref={formRef} className="hg-workbench-stack" style={{ gap: 14 }}>
        <div>
          <label className="hg-field-label" htmlFor="cloudsync-new-task-name">
            任务名称
          </label>
          <input
            id="cloudsync-new-task-name"
            type="text"
            className="hg-input"
            disabled={mutationBusy}
            value={name}
            {...validation.getFieldAriaProps('name', { errorId })}
            onChange={(e) => onNameChange(e.target.value)}
            data-testid="cloudsync-new-task-name-input"
          />
        </div>

        <div>
          <span className="hg-field-label">同步方向</span>
          <SegmentedControl
            role="radiogroup"
            ariaLabel="云盘同步方向"
            layout="equal"
            wrapOnCompact
            value={direction}
            onChange={(nextId) => onDirectionChange(nextId as CloudSyncDirection)}
            options={[
              {
                id: 'upload',
                label: '上传 (NAS→云)',
              },
              {
                id: 'download',
                label: '下载 (云→NAS)',
              },
              {
                id: 'bidirectional',
                label: '双向 (NAS⇄云)',
              },
            ]}
          />
        </div>

        {direction === 'bidirectional' ? (
          <AdaptivePicker
            label="双向冲突策略"
            sheetTitle="选择双向同步冲突处理策略"
            variant="dual-line"
            options={CLOUD_SYNC_CONFLICT_POLICY_OPTIONS}
            value={conflictPolicy}
            disabled={mutationBusy}
            onChange={onConflictPolicyChange}
            testId="cloudsync-conflict-policy-picker"
          />
        ) : null}

        <div>
          <label className="hg-field-label" htmlFor="cloudsync-new-task-nas-path">
            NAS 目录
          </label>
          <div className="hg-folder-new-row">
            <input
              id="cloudsync-new-task-nas-path"
              type="text"
              readOnly
              className="hg-input hg-tabular-nums"
              value={nasPath}
              {...validation.getFieldAriaProps('nasPath', { errorId })}
            />
            <button
              id="cloudsync-choose-nas-btn"
              type="button"
              className="hg-btn"
              disabled={mutationBusy}
              onClick={onOpenFolderPicker}
              data-testid="cloudsync-choose-nas-btn"
            >
              选择目录…
            </button>
          </div>
        </div>

        <div>
          <label className="hg-field-label" htmlFor="cloudsync-new-task-cloud-path">
            {providerMeta.providerName}目录
          </label>
          <div className="hg-folder-new-row">
            <input
              id="cloudsync-new-task-cloud-path"
              type="text"
              placeholder="/Backup/MiNAS_Photos"
              className="hg-input hg-tabular-nums"
              disabled={mutationBusy}
              value={cloudPath}
              {...validation.getFieldAriaProps('cloudPath', { errorId })}
              onChange={(e) => onCloudPathChange(e.target.value)}
            />
          </div>
        </div>

        <TransferRouteSummary
          directionLabel={
            direction === 'upload'
              ? `NAS → ${providerMeta.providerName} · 上传`
              : direction === 'bidirectional'
                ? `NAS ⇄ ${providerMeta.providerName} · 双向同步`
                : `${providerMeta.providerName} → NAS · 下载`
          }
          sourceLabel={direction === 'bidirectional' ? '本地目录' : '来源'}
          destinationLabel={direction === 'bidirectional' ? '云端目录' : '目的地'}
          source={
            direction === 'upload' || direction === 'bidirectional'
              ? nasPath.trim()
                ? `NAS · ${nasPath.trim()}`
                : 'NAS · 待选择'
              : cloudPath.trim()
                ? `${providerMeta.providerName} · ${cloudPath.trim()}`
                : `${providerMeta.providerName} · 待选择`
          }
          destination={
            direction === 'upload' || direction === 'bidirectional'
              ? cloudPath.trim()
                ? `${providerMeta.providerName} · ${cloudPath.trim()}`
                : `${providerMeta.providerName} · 待选择`
              : nasPath.trim()
                ? `NAS · ${nasPath.trim()}`
                : 'NAS · 待选择'
          }
          sourcePending={
            direction === 'upload' || direction === 'bidirectional'
              ? !nasPath.trim()
              : !cloudPath.trim()
          }
          destinationPending={
            direction === 'upload' || direction === 'bidirectional'
              ? !cloudPath.trim()
              : !nasPath.trim()
          }
          statusHint={
            !nasPath.trim()
              ? '请先选择 NAS 目录'
              : !cloudPath.trim()
                ? `请先填写${providerMeta.providerName}目录`
                : null
          }
          testId="cloudsync-route-summary"
          directionTestId="cloudsync-summary-direction"
          sourceTestId="cloudsync-summary-source"
          destinationTestId="cloudsync-summary-destination"
          statusHintTestId="cloudsync-route-summary-hint"
        />

        <AdaptivePicker
          label="运行计划"
          sheetTitle="选择云同步运行计划"
          variant="wheel"
          options={WEBDAV_SCHEDULE_OPTIONS}
          value={schedule}
          disabled={mutationBusy}
          onChange={onScheduleChange}
          testId="cloudsync-schedule-picker"
        />

        {/* File exclusion rules */}
        <div>
          <label className="hg-field-label" htmlFor="cloudsync-exclude-globs">
            排除路径 / Glob 规则（每行一条或逗号分隔）
          </label>
          <HyperGlassTextarea
            id="cloudsync-exclude-globs"
            variant="code"
            rows={3}
            disabled={mutationBusy}
            placeholder={'*.tmp\n.DS_Store\n@eaDir/**'}
            value={excludeGlobs}
            onChange={(e) => onExcludeGlobsChange(e.target.value)}
            data-testid="cloudsync-exclude-globs-input"
          />
        </div>

        <div>
          <label className="hg-field-label" htmlFor="cloudsync-exclude-extensions">
            排除扩展名（逗号分隔，如 .tmp, .log, .part）
          </label>
          <input
            id="cloudsync-exclude-extensions"
            type="text"
            className="hg-input hg-tabular-nums"
            disabled={mutationBusy}
            placeholder=".tmp, .log, .part"
            value={excludeExtensions}
            onChange={(e) => onExcludeExtensionsChange(e.target.value)}
            data-testid="cloudsync-exclude-extensions-input"
          />
        </div>

        {/* Size cap & bandwidth throttling */}
        <div
          style={{
            display: 'grid',
            gridTemplateColumns: 'repeat(auto-fit, minmax(150px, 1fr))',
            gap: 12,
          }}
        >
          <div>
            <label className="hg-field-label" htmlFor="cloudsync-max-file-size-mb">
              单文件上限（0 不限）
            </label>
            <HyperGlassNumberInput
              id="cloudsync-max-file-size-mb"
              value={maxFileSizeMb}
              {...validation.getFieldAriaProps('maxFileSize', { errorId })}
              onChange={onMaxFileSizeMbChange}
              min={0}
              step={50}
              unit="MB"
              stepperLabel="单文件上限"
              disabled={mutationBusy}
              data-testid="cloudsync-max-file-size-input"
            />
          </div>
          <div>
            <label className="hg-field-label" htmlFor="cloudsync-upload-limit-kbps">
              上传限速（0 不限）
            </label>
            <HyperGlassNumberInput
              id="cloudsync-upload-limit-kbps"
              value={uploadLimitKbps}
              {...validation.getFieldAriaProps('uploadLimit', { errorId })}
              onChange={onUploadLimitKbpsChange}
              min={0}
              step={128}
              unit="KB/s"
              stepperLabel="上传限速"
              disabled={mutationBusy}
              data-testid="cloudsync-upload-limit-input"
            />
          </div>
          <div>
            <label className="hg-field-label" htmlFor="cloudsync-download-limit-kbps">
              下载限速（0 不限）
            </label>
            <HyperGlassNumberInput
              id="cloudsync-download-limit-kbps"
              value={downloadLimitKbps}
              {...validation.getFieldAriaProps('downloadLimit', { errorId })}
              onChange={onDownloadLimitKbpsChange}
              min={0}
              step={128}
              unit="KB/s"
              stepperLabel="下载限速"
              disabled={mutationBusy}
              data-testid="cloudsync-download-limit-input"
            />
          </div>
        </div>
      </div>
    </HyperGlassModal>
  );
};
