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

export type CloudSyncTaskField =
  | 'name'
  | 'nasPath'
  | 'cloudPath'
  | 'maxFileSize'
  | 'uploadLimit'
  | 'downloadLimit';

export interface CloudSyncTaskEditorModalProps {
  providerId: CloudSyncProviderId;
  isOpen: boolean;
  editingTaskId: string | null;
  folderPickerOpen: boolean;
  mutationBusy: boolean;
  taskModalTriggerId: string;
  newTaskFormRef: React.RefObject<HTMLDivElement | null>;
  newTaskErrorId: string;
  newTaskValidation: ReturnType<typeof useFormValidation<CloudSyncTaskField>>;
  newTaskName: string;
  setNewTaskName: (val: string) => void;
  newTaskDirection: CloudSyncDirection;
  setNewTaskDirection: (val: CloudSyncDirection) => void;
  newTaskConflictPolicy: CloudSyncConflictPolicy;
  setNewTaskConflictPolicy: (val: CloudSyncConflictPolicy) => void;
  newTaskNasPath: string;
  newTaskCloudPath: string;
  setNewTaskCloudPath: (val: string) => void;
  newTaskSchedule: WebdavSchedule;
  setNewTaskSchedule: (val: WebdavSchedule) => void;
  newTaskExcludeGlobs: string;
  setNewTaskExcludeGlobs: (val: string) => void;
  newTaskExcludeExtensions: string;
  setNewTaskExcludeExtensions: (val: string) => void;
  newTaskMaxFileSizeMb: string;
  setNewTaskMaxFileSizeMb: (val: string) => void;
  newTaskUploadLimitKbps: string;
  setNewTaskUploadLimitKbps: (val: string) => void;
  newTaskDownloadLimitKbps: string;
  setNewTaskDownloadLimitKbps: (val: string) => void;
  onOpenFolderPicker: () => void;
  onClose: () => void;
  onSave: () => void;
}

export const CloudSyncTaskEditorModal: React.FC<CloudSyncTaskEditorModalProps> = ({
  providerId,
  isOpen,
  editingTaskId,
  folderPickerOpen,
  mutationBusy,
  taskModalTriggerId,
  newTaskFormRef,
  newTaskErrorId,
  newTaskValidation,
  newTaskName,
  setNewTaskName,
  newTaskDirection,
  setNewTaskDirection,
  newTaskConflictPolicy,
  setNewTaskConflictPolicy,
  newTaskNasPath,
  newTaskCloudPath,
  setNewTaskCloudPath,
  newTaskSchedule,
  setNewTaskSchedule,
  newTaskExcludeGlobs,
  setNewTaskExcludeGlobs,
  newTaskExcludeExtensions,
  setNewTaskExcludeExtensions,
  newTaskMaxFileSizeMb,
  setNewTaskMaxFileSizeMb,
  newTaskUploadLimitKbps,
  setNewTaskUploadLimitKbps,
  newTaskDownloadLimitKbps,
  setNewTaskDownloadLimitKbps,
  onOpenFolderPicker,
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
      triggerElementId={taskModalTriggerId}
      backdropTestId="cloudsync-new-task-modal"
      closeAriaLabel={editingTaskId ? '关闭编辑同步任务弹窗' : '关闭新建同步任务弹窗'}
      closeButtonAutoFocus
      onClose={onClose}
      footerError={newTaskValidation.activeError}
      footerErrorId={newTaskErrorId}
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
      <div ref={newTaskFormRef} className="hg-workbench-stack" style={{ gap: 14 }}>
        <div>
          <label className="hg-field-label" htmlFor="cloudsync-new-task-name">
            任务名称
          </label>
          <input
            id="cloudsync-new-task-name"
            type="text"
            className="hg-input"
            disabled={mutationBusy}
            value={newTaskName}
            {...newTaskValidation.getFieldAriaProps('name', { errorId: newTaskErrorId })}
            onChange={(e) => {
              setNewTaskName(e.target.value);
              newTaskValidation.clearFieldError('name');
            }}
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
            value={newTaskDirection}
            onChange={(nextId) => {
              setNewTaskDirection(nextId as CloudSyncDirection);
              newTaskValidation.setFormError(null);
            }}
            options={[
              { id: 'upload', label: '上传 (NAS→云)' },
              { id: 'download', label: '下载 (云→NAS)' },
              { id: 'bidirectional', label: '双向 (NAS⇄云)' },
            ]}
          />
        </div>

        {newTaskDirection === 'bidirectional' ? (
          <AdaptivePicker
            label="双向冲突策略"
            sheetTitle="选择双向同步冲突处理策略"
            variant="dual-line"
            options={CLOUD_SYNC_CONFLICT_POLICY_OPTIONS}
            value={newTaskConflictPolicy}
            disabled={mutationBusy}
            onChange={(nextPolicy) => {
              setNewTaskConflictPolicy(nextPolicy);
              newTaskValidation.setFormError(null);
            }}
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
              value={newTaskNasPath}
              {...newTaskValidation.getFieldAriaProps('nasPath', { errorId: newTaskErrorId })}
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
              value={newTaskCloudPath}
              {...newTaskValidation.getFieldAriaProps('cloudPath', { errorId: newTaskErrorId })}
              onChange={(e) => {
                setNewTaskCloudPath(e.target.value);
                newTaskValidation.clearFieldError('cloudPath');
              }}
            />
          </div>
        </div>

        <TransferRouteSummary
          directionLabel={
            newTaskDirection === 'upload'
              ? `NAS → ${providerMeta.providerName} · 上传`
              : newTaskDirection === 'bidirectional'
                ? `NAS ⇄ ${providerMeta.providerName} · 双向同步`
                : `${providerMeta.providerName} → NAS · 下载`
          }
          sourceLabel={newTaskDirection === 'bidirectional' ? '本地目录' : '来源'}
          destinationLabel={newTaskDirection === 'bidirectional' ? '云端目录' : '目的地'}
          source={
            newTaskDirection === 'upload' || newTaskDirection === 'bidirectional'
              ? newTaskNasPath.trim()
                ? `NAS · ${newTaskNasPath.trim()}`
                : 'NAS · 待选择'
              : newTaskCloudPath.trim()
                ? `${providerMeta.providerName} · ${newTaskCloudPath.trim()}`
                : `${providerMeta.providerName} · 待选择`
          }
          destination={
            newTaskDirection === 'upload' || newTaskDirection === 'bidirectional'
              ? newTaskCloudPath.trim()
                ? `${providerMeta.providerName} · ${newTaskCloudPath.trim()}`
                : `${providerMeta.providerName} · 待选择`
              : newTaskNasPath.trim()
                ? `NAS · ${newTaskNasPath.trim()}`
                : 'NAS · 待选择'
          }
          sourcePending={
            newTaskDirection === 'upload' || newTaskDirection === 'bidirectional'
              ? !newTaskNasPath.trim()
              : !newTaskCloudPath.trim()
          }
          destinationPending={
            newTaskDirection === 'upload' || newTaskDirection === 'bidirectional'
              ? !newTaskCloudPath.trim()
              : !newTaskNasPath.trim()
          }
          statusHint={
            !newTaskNasPath.trim()
              ? '请先选择 NAS 目录'
              : !newTaskCloudPath.trim()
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
          value={newTaskSchedule}
          disabled={mutationBusy}
          onChange={(nextSchedule) => {
            setNewTaskSchedule(nextSchedule);
            newTaskValidation.setFormError(null);
          }}
          testId="cloudsync-schedule-picker"
        />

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
            value={newTaskExcludeGlobs}
            onChange={(e) => {
              setNewTaskExcludeGlobs(e.target.value);
              newTaskValidation.setFormError(null);
            }}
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
            value={newTaskExcludeExtensions}
            onChange={(e) => {
              setNewTaskExcludeExtensions(e.target.value);
              newTaskValidation.setFormError(null);
            }}
            data-testid="cloudsync-exclude-extensions-input"
          />
        </div>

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
              value={newTaskMaxFileSizeMb}
              {...newTaskValidation.getFieldAriaProps('maxFileSize', { errorId: newTaskErrorId })}
              onChange={(val) => {
                setNewTaskMaxFileSizeMb(val);
                newTaskValidation.clearFieldError('maxFileSize');
              }}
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
              value={newTaskUploadLimitKbps}
              {...newTaskValidation.getFieldAriaProps('uploadLimit', { errorId: newTaskErrorId })}
              onChange={(val) => {
                setNewTaskUploadLimitKbps(val);
                newTaskValidation.clearFieldError('uploadLimit');
              }}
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
              value={newTaskDownloadLimitKbps}
              {...newTaskValidation.getFieldAriaProps('downloadLimit', { errorId: newTaskErrorId })}
              onChange={(val) => {
                setNewTaskDownloadLimitKbps(val);
                newTaskValidation.clearFieldError('downloadLimit');
              }}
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
