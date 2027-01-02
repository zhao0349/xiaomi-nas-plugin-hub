import React, { useState } from 'react';
import { AdaptivePicker } from '../../../frontend/src/components/AdaptivePicker';
import { usePickerPosition } from '../../../frontend/src/components/usePickerPosition';
import { HyperGlassIcon } from '../../../frontend/src/components/HyperGlassIcon';
import { HyperGlassNumberInput } from '../../../frontend/src/components/HyperGlassNumberInput';
import { TransferRouteSummary } from '../../../frontend/src/components/TransferRouteSummary';
import type { AdaptivePickerOption } from '../../../frontend/src/lib/pickerState';
import {
  WEBDAV_SCHEDULE_OPTIONS,
  type WebdavSchedule,
} from '../../../frontend/src/lib/pluginWorkbenches';
import type { useFormValidation } from '../../../frontend/src/lib/useFormValidation';
import type {
  PcBackupAuthorizedSource,
  PcBackupDeviceItem,
  PcBackupRetentionMode,
} from './model';
import { PCBACKUP_RETENTION_MODE_OPTIONS } from './presentationModel';

export type CreateJobValidationField = 'device' | 'source' | 'nasTarget';

export interface JobCreateWizardProps {
  panelRef: React.RefObject<HTMLElement | null>;
  errorId: string;
  validation: ReturnType<typeof useFormValidation<CreateJobValidationField>>;
  deviceOptions: readonly AdaptivePickerOption[];
  sourceOptions: readonly AdaptivePickerOption[];
  deviceDisplayLabels: ReadonlyMap<string, string>;
  selectedDeviceId: string;
  selectedSourceId: string;
  selectedDeviceObj: PcBackupDeviceItem | null;
  selectedSourceObj: PcBackupAuthorizedSource | null;
  nasTargetPath: string;
  schedule: WebdavSchedule;
  retentionMode: PcBackupRetentionMode;
  retentionMaxVersions: number;
  retentionDays: number;
  mutationBusy: boolean;
  onSelectDevice: (deviceId: string) => void;
  onSelectSource: (sourceId: string) => void;
  onOpenFolderModal: () => void;
  onChangeSchedule: (schedule: WebdavSchedule) => void;
  onChangeRetentionMode: (mode: PcBackupRetentionMode) => void;
  onChangeRetentionMaxVersions: (value: number) => void;
  onChangeRetentionDays: (value: number) => void;
  onCreateJob: () => void;
}

export const JobCreateWizard: React.FC<JobCreateWizardProps> = ({
  panelRef,
  errorId,
  validation,
  deviceOptions,
  sourceOptions,
  deviceDisplayLabels,
  selectedDeviceId,
  selectedSourceId,
  selectedDeviceObj,
  selectedSourceObj,
  nasTargetPath,
  schedule,
  retentionMode,
  retentionMaxVersions,
  retentionDays,
  mutationBusy,
  onSelectDevice,
  onSelectSource,
  onOpenFolderModal,
  onChangeSchedule,
  onChangeRetentionMode,
  onChangeRetentionMaxVersions,
  onChangeRetentionDays,
  onCreateJob,
}) => {
  const [topbarHeight, setTopbarHeight] = useState(0);
  const maxMenuHeight = 240;
  const schedulePicker = usePickerPosition(maxMenuHeight + topbarHeight);

  const pcBackupMissingHint = !selectedDeviceId
    ? '请先在步骤 1 选择已配对 Windows 电脑，即可创建任务'
    : !selectedSourceId
      ? '请先在步骤 2 选择该电脑在本机已授权的目录，即可创建任务'
      : !nasTargetPath.trim()
        ? '请先在步骤 3 选择小米 NAS 目标目录，即可创建任务'
        : null;
  const selectedDeviceLabel = selectedDeviceObj
    ? (deviceDisplayLabels.get(selectedDeviceObj.deviceId) ?? selectedDeviceObj.deviceName)
    : '';
  const pcBackupRouteSource =
    selectedDeviceObj && selectedSourceObj
      ? `${selectedDeviceLabel} · ${selectedSourceObj.displayPath}`
      : selectedDeviceObj
        ? `${selectedDeviceLabel} · 待选择`
        : '待选择';
  const pcBackupRouteDestination = nasTargetPath.trim()
    ? `小米 NAS · ${nasTargetPath.trim()}`
    : '小米 NAS · 待选择';
  const pcBackupInlineHint = !selectedDeviceId
    ? '请先选择已配对 Windows 电脑'
    : !selectedSourceId
      ? '请先选择已授权的本机目录'
      : !nasTargetPath.trim()
        ? '请先选择小米 NAS 目标目录'
        : null;

  return (
    <section ref={panelRef} className="hg-dm-panel" data-testid="pcbackup-wizard-panel">
      <div className="hg-dm-panel-head" style={{ flexWrap: 'wrap', gap: 8 }}>
        <div className="hg-dm-panel-title-wrap">
          <span className="hg-dm-section-icon">
            <HyperGlassIcon name="pc-sync" size={18} />
          </span>
          <div>
            <h2 className="hg-dm-panel-title">新建单向增量备份任务</h2>
          </div>
        </div>
        <span className="hg-dm-status-pill hg-pill-system">测试版</span>
      </div>

      <div className="hg-wb-grid-2">
        <div style={{ minWidth: 0 }}>
          <label className="hg-field-label" htmlFor="pcbackup-device-select">
            1 · 选择已配对 Windows 电脑
          </label>
          <AdaptivePicker
            id="pcbackup-device-select"
            sheetTitle="选择已配对 Windows 电脑"
            variant="dual-line"
            options={deviceOptions}
            value={selectedDeviceId}
            disabled={deviceOptions.length === 0}
            triggerLabel={deviceOptions.length === 0 ? '暂无可用已配对设备（请先完成配对）' : undefined}
            {...validation.getFieldAriaProps('device', { errorId })}
            onChange={(nextId) => {
              onSelectDevice(nextId);
              validation.clearFieldError('device');
            }}
            testId="pcbackup-device-select"
          />
        </div>

        <div style={{ minWidth: 0 }}>
          <label className="hg-field-label" htmlFor="pcbackup-source-select">
            2 · 选择该电脑在本机已授权的目录
          </label>
          <AdaptivePicker
            id="pcbackup-source-select"
            sheetTitle="选择已授权目录"
            variant="dual-line"
            options={sourceOptions}
            value={selectedSourceId}
            disabled={sourceOptions.length === 0}
            triggerLabel={sourceOptions.length === 0 ? '该设备暂无本机已授权目录' : undefined}
            {...validation.getFieldAriaProps('source', { errorId })}
            onChange={(nextId) => {
              onSelectSource(nextId);
              validation.clearFieldError('source');
            }}
            testId="pcbackup-source-select"
          />
        </div>
      </div>

      <div style={{ minWidth: 0 }}>
        <label className="hg-field-label" htmlFor="pcbackup-nas-target-input">
          3 · 选择小米 NAS 目标目录（仅支持写入 /nas/pool0 数据池，与其他任务目录隔离）
        </label>
        <div className="hg-folder-new-row">
          <input
            id="pcbackup-nas-target-input"
            type="text"
            readOnly
            className="hg-input hg-tabular-nums"
            style={{ flex: '1 1 0', minWidth: 0 }}
            value={nasTargetPath}
            placeholder="请点击右侧选择 NAS 目标备份目录"
            {...validation.getFieldAriaProps('nasTarget', { errorId })}
          />
          <button
            id="pcbackup-choose-nas-btn"
            type="button"
            className="hg-btn"
            onClick={onOpenFolderModal}
            data-testid="pcbackup-choose-nas-btn"
          >
            <HyperGlassIcon name="folder" size={14} />
            <span>选择目录…</span>
          </button>
        </div>
      </div>

      <div className="hg-wb-grid-2">
        <div style={{ minWidth: 0 }}>
          <label className="hg-field-label" htmlFor="pcbackup-retention-mode-picker">
            4 · 历史版本保留策略（防误改与误删覆盖）
          </label>
          <AdaptivePicker
            id="pcbackup-retention-mode-picker"
            sheetTitle="选择历史版本保留策略"
            variant="dual-line"
            options={PCBACKUP_RETENTION_MODE_OPTIONS}
            value={retentionMode}
            onChange={onChangeRetentionMode}
            testId="pcbackup-retention-mode-picker"
          />
        </div>
        {retentionMode === 'count' ? (
          <div style={{ minWidth: 0 }}>
            <label className="hg-field-label" htmlFor="pcbackup-retention-max-versions">
              保留最新历史版本数（1–1000）
            </label>
            <HyperGlassNumberInput
              id="pcbackup-retention-max-versions"
              stepperLabel="保留最新历史版本数"
              min={1}
              max={1000}
              step={1}
              inputClassName="hg-tabular-nums"
              value={retentionMaxVersions}
              onChange={(val) => onChangeRetentionMaxVersions(Number(val) || 1)}
              data-testid="pcbackup-retention-max-versions"
            />
          </div>
        ) : retentionMode === 'days' ? (
          <div style={{ minWidth: 0 }}>
            <label className="hg-field-label" htmlFor="pcbackup-retention-days">
              历史版本保留天数（1–3650 天）
            </label>
            <HyperGlassNumberInput
              id="pcbackup-retention-days"
              stepperLabel="历史版本保留天数"
              min={1}
              max={3650}
              step={1}
              unit="天"
              inputClassName="hg-tabular-nums"
              value={retentionDays}
              onChange={(val) => onChangeRetentionDays(Number(val) || 1)}
              data-testid="pcbackup-retention-days"
            />
          </div>
        ) : (
          <div style={{ minWidth: 0, display: 'flex', alignItems: 'flex-end' }}>
            <div className="hg-modal-info-box" style={{ width: '100%', padding: '8px 10px' }}>
              默认关闭，仅保留最新镜像文件，不额外归档修改前历史版本；需要时可切换为按版本数量或按天数保留。
            </div>
          </div>
        )}
      </div>

      <TransferRouteSummary
        directionLabel="Windows → 小米 NAS（单向增量）"
        source={pcBackupRouteSource}
        destination={pcBackupRouteDestination}
        sourcePending={!selectedDeviceObj || !selectedSourceObj}
        destinationPending={!nasTargetPath.trim()}
        statusHint={pcBackupMissingHint}
        testId="pcbackup-route-summary"
        directionTestId="pcbackup-summary-direction"
        sourceTestId="pcbackup-summary-source"
        destinationTestId="pcbackup-summary-destination"
        statusHintTestId="pcbackup-route-summary-hint"
      />

      <div className="hg-wb-toolbar">
        <div ref={schedulePicker.anchor}>
          <AdaptivePicker
            label="5 · 自动备份计划"
            sheetTitle="选择自动备份频率"
            variant="wheel"
            options={WEBDAV_SCHEDULE_OPTIONS}
            value={schedule}
            onChange={onChangeSchedule}
            onOpen={(event, mobile) => {
              if (mobile) return;
              const shell = event.currentTarget.closest('.hg-app-shell');
              setTopbarHeight(shell?.querySelector<HTMLElement>('.hg-topbar')?.offsetHeight ?? 0);
              schedulePicker.show(event);
            }}
            onClose={schedulePicker.hide}
            desktopPosition={{
              ...schedulePicker,
              availableHeight: Math.max(
                0,
                Math.min(
                  maxMenuHeight,
                  schedulePicker.availableHeight - (schedulePicker.flip ? topbarHeight : 0),
                ),
              ),
            }}
            testId="pcbackup-schedule-picker"
          />
        </div>
        <div className="hg-submit-inline-wrap">
          {pcBackupInlineHint ? (
            <span
              id="pcbackup-create-job-hint"
              className="hg-submit-inline-hint"
              role="status"
              data-testid="pcbackup-create-job-hint"
            >
              <HyperGlassIcon name="info-circle" size={14} />
              <span>{pcBackupInlineHint}</span>
            </span>
          ) : null}
          <button
            id="pcbackup-create-job-btn"
            type="button"
            className="hg-btn hg-btn-primary"
            disabled={mutationBusy}
            aria-describedby={
              validation.activeError
                ? errorId
                : pcBackupInlineHint
                  ? 'pcbackup-create-job-hint'
                  : undefined
            }
            onClick={onCreateJob}
            data-testid="pcbackup-create-job-btn"
          >
            <HyperGlassIcon name="check-circle" size={15} />
            <span>创建增量备份任务</span>
          </button>
        </div>
      </div>
      {validation.activeError ? (
        <p
          id={errorId}
          role="alert"
          className="hg-field-hint is-error"
          data-testid="pcbackup-create-job-error"
        >
          {validation.activeError}
        </p>
      ) : null}
    </section>
  );
};
