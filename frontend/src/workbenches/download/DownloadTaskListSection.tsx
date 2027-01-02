import React from 'react';
import { AdaptivePicker } from '../../components/AdaptivePicker';
import { HyperGlassCheckbox } from '../../components/HyperGlassCheckbox';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import { ProgressBar } from '../../components/ProgressBar';
import { SegmentedControl } from '../../components/SegmentedControl';
import { WorkbenchListState } from '../../components/WorkbenchListState';
import {
  DOWNLOAD_SORT_OPTIONS,
  type DownloadTaskSortBy,
  type DownloadTaskSortDirection,
} from './batchModel';
import {
  DOWNLOAD_FILTER_OPTIONS,
  type DownloadOrphanTaskItem,
  type DownloadTaskFilter,
  type DownloadTaskItem,
  formatDownloadOrphanSummary,
  resolveDownloadDeleteModalModel,
  resolveDownloadTaskCardModel,
} from './model';
import type { DownloadSpeedStatusSnapshot } from './speedScheduleModel';
import type { DownloadProviderId } from './types';

export interface DownloadTaskListSectionProps {
  providerId: DownloadProviderId;
  filter: DownloadTaskFilter;
  setFilter: React.Dispatch<React.SetStateAction<DownloadTaskFilter>>;
  searchQuery: string;
  setSearchQuery: React.Dispatch<React.SetStateAction<string>>;
  sortBy: DownloadTaskSortBy;
  setSortBy: React.Dispatch<React.SetStateAction<DownloadTaskSortBy>>;
  sortDirection: DownloadTaskSortDirection;
  setSortDirection: React.Dispatch<React.SetStateAction<DownloadTaskSortDirection>>;
  visibleTasks: DownloadTaskItem[];
  pausableCount: number;
  resumableCount: number;
  orphanTasks: DownloadOrphanTaskItem[];
  speedStatus: DownloadSpeedStatusSnapshot;
  liveLoaded: boolean;
  loadingStatus: boolean;
  loadingTaskList: boolean;
  statusLoadError: string | null;
  mutationBusy: boolean;
  deleteModalTask: DownloadTaskItem | null;
  deleteWithFilesChecked: boolean;
  setDeleteWithFilesChecked: React.Dispatch<React.SetStateAction<boolean>>;
  deleteTaskError: string | null;
  onStepDownloadLimit: (delta: number) => void;
  onStepUploadLimit: (delta: number) => void;
  onBulkTaskAction: (action: 'pause' | 'resume') => void;
  onOpenScheduleModal: () => void;
  onRequestClearOrphans: () => void;
  onRetryStatus: () => void;
  onCopyTaskLink: (task: DownloadTaskItem, sourceUri: string | null) => void;
  onTogglePauseResume: (taskId: string) => void;
  onOpenDeleteModal: (task: DownloadTaskItem) => void;
  onCloseDeleteModal: () => void;
  onConfirmDeleteTask: () => void;
}

export const DownloadTaskListSection: React.FC<DownloadTaskListSectionProps> = ({
  providerId,
  filter,
  setFilter,
  searchQuery,
  setSearchQuery,
  sortBy,
  setSortBy,
  sortDirection,
  setSortDirection,
  visibleTasks,
  pausableCount,
  resumableCount,
  orphanTasks,
  speedStatus,
  liveLoaded,
  loadingStatus,
  loadingTaskList,
  statusLoadError,
  mutationBusy,
  deleteModalTask,
  deleteWithFilesChecked,
  setDeleteWithFilesChecked,
  deleteTaskError,
  onStepDownloadLimit,
  onStepUploadLimit,
  onBulkTaskAction,
  onOpenScheduleModal,
  onRequestClearOrphans,
  onRetryStatus,
  onCopyTaskLink,
  onTogglePauseResume,
  onOpenDeleteModal,
  onCloseDeleteModal,
  onConfirmDeleteTask,
}) => {
  const {
    downloadLimitMib,
    uploadLimitMib,
    speedSchedule,
    activeSpeedMode,
    effectiveSpeedLimits,
    scheduledSpeedMode,
    scheduledSpeedLimits,
    speedScheduleSyncStatus,
    speedScheduleError,
  } = speedStatus;

  const deleteModalModel = deleteModalTask
    ? resolveDownloadDeleteModalModel(deleteModalTask)
    : null;

  return (
    <>
      {/* Category I Inline SegmentedControl + Custom Stepper Speed Limits */}
      <div className="hg-wb-toolbar" style={{ marginBottom: 14 }}>
        <SegmentedControl
          ariaLabel="下载任务状态筛选"
          dataTestId="download-status-segmented"
          value={filter}
          onChange={(nextId) => setFilter(nextId as DownloadTaskFilter)}
          options={DOWNLOAD_FILTER_OPTIONS.map((opt) => ({
            id: opt.value,
            label: opt.label,
            testId: `download-filter-${opt.value}`,
          }))}
        />

        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'center' }}>
          <div className="hg-stepper-box" data-testid="download-speed-stepper">
            <span style={{ fontSize: 12, color: 'var(--text-secondary)', fontWeight: 600 }}>
              下载限速
            </span>
            <button
              type="button"
              className="hg-stepper-btn"
              aria-label="降低下载限速"
              disabled={mutationBusy}
              onClick={() => onStepDownloadLimit(-10)}
              data-testid="download-limit-dec-btn"
            >
              −
            </button>
            <span className="hg-stepper-val" data-testid="download-limit-value">
              {liveLoaded ? `${downloadLimitMib} MiB/s` : '未读取'}
            </span>
            <button
              type="button"
              className="hg-stepper-btn"
              aria-label="提高下载限速"
              disabled={mutationBusy}
              onClick={() => onStepDownloadLimit(10)}
              data-testid="download-limit-inc-btn"
            >
              +
            </button>
          </div>

          <div className="hg-stepper-box" data-testid="upload-speed-stepper">
            <span style={{ fontSize: 12, color: 'var(--text-secondary)', fontWeight: 600 }}>
              上传限速
            </span>
            <button
              type="button"
              className="hg-stepper-btn"
              aria-label="降低上传限速"
              disabled={mutationBusy}
              onClick={() => onStepUploadLimit(-5)}
              data-testid="upload-limit-dec-btn"
            >
              −
            </button>
            <span className="hg-stepper-val" data-testid="upload-limit-value">
              {liveLoaded ? `${uploadLimitMib} MiB/s` : '未读取'}
            </span>
            <button
              type="button"
              className="hg-stepper-btn"
              aria-label="提高上传限速"
              disabled={mutationBusy}
              onClick={() => onStepUploadLimit(5)}
              data-testid="upload-limit-inc-btn"
            >
              +
            </button>
          </div>
        </div>
      </div>

      {/* Search, Sort, Bulk Pause/Resume, and Weekly Speed Schedule Controls */}
      <div
        className="hg-wb-toolbar"
        style={{ marginBottom: 14, gap: 10, alignItems: 'center', flexWrap: 'wrap' }}
        data-testid="download-secondary-toolbar"
      >
        <input
          type="search"
          className="hg-input"
          aria-label="搜索下载任务"
          placeholder="搜索任务名称、链接或保存路径…"
          value={searchQuery}
          onChange={(e) => setSearchQuery(e.target.value)}
          style={{ flex: '1 1 200px', minWidth: 0, maxWidth: 340 }}
          data-testid="download-search-input"
        />

        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, alignItems: 'center' }}>
          <div style={{ minWidth: 120 }}>
            <AdaptivePicker
              sheetTitle="任务排序方式"
              ariaLabel="任务排序方式"
              variant="wheel"
              options={DOWNLOAD_SORT_OPTIONS}
              value={sortBy}
              onChange={(nextSort) => setSortBy(nextSort)}
              testId="download-sort-picker"
            />
          </div>
          <button
            type="button"
            className="hg-btn hg-btn-sm"
            aria-label={sortDirection === 'asc' ? '切换为降序' : '切换为升序'}
            onClick={() => setSortDirection((prev) => (prev === 'asc' ? 'desc' : 'asc'))}
            data-testid="download-sort-dir-btn"
          >
            {sortDirection === 'asc' ? '升序 ↑' : '降序 ↓'}
          </button>
          <button
            type="button"
            className="hg-btn hg-btn-sm"
            disabled={mutationBusy || pausableCount === 0}
            onClick={() => onBulkTaskAction('pause')}
            data-testid="download-bulk-pause-btn"
          >
            全部暂停
          </button>
          <button
            type="button"
            className="hg-btn hg-btn-sm"
            disabled={mutationBusy || resumableCount === 0}
            onClick={() => onBulkTaskAction('resume')}
            data-testid="download-bulk-resume-btn"
          >
            全部继续
          </button>
          <button
            id="download-schedule-open-btn"
            type="button"
            className={
              speedSchedule.enabled && speedScheduleSyncStatus === 'error'
                ? 'hg-btn hg-btn-sm hg-btn-danger'
                : speedSchedule.enabled && activeSpeedMode === 'alternative' && speedScheduleSyncStatus === 'synced'
                  ? 'hg-btn hg-btn-sm hg-btn-primary'
                  : 'hg-btn hg-btn-sm'
            }
            disabled={mutationBusy}
            onClick={onOpenScheduleModal}
            data-testid="download-schedule-open-btn"
          >
            {!speedSchedule.enabled
              ? '定时限速'
              : speedScheduleSyncStatus === 'error'
                ? '定时限速 · 切换失败'
                : speedScheduleSyncStatus === 'pending'
                  ? '定时限速 · 待同步'
                  : activeSpeedMode === 'alternative' && effectiveSpeedLimits
                    ? `定时限速 · 备用生效 (${effectiveSpeedLimits.downloadLimitMib}/${effectiveSpeedLimits.uploadLimitMib}M)`
                    : '定时限速 · 已开启'}
          </button>
        </div>
      </div>

      {speedSchedule.enabled && speedScheduleSyncStatus === 'error' ? (
        <div
          className="hg-modal-danger-box"
          role="alert"
          style={{ marginBottom: 12 }}
          data-testid="download-schedule-error-banner"
        >
          定时限速切换未生效：计划目标为{scheduledSpeedMode === 'alternative' ? '备用限速' : '默认限速'}（
          {scheduledSpeedLimits.downloadLimitMib}/{scheduledSpeedLimits.uploadLimitMib} MiB/s），
          {activeSpeedMode === 'unknown' || !effectiveSpeedLimits
            ? '当前引擎实际限速状态未知（尚未确认下发）。'
            : `当前引擎实际确认仍为${activeSpeedMode === 'alternative' ? '备用限速' : '默认限速'}（${effectiveSpeedLimits.downloadLimitMib}/${effectiveSpeedLimits.uploadLimitMib} MiB/s）。`}
          {speedScheduleError ? `原因：${speedScheduleError}` : ''}
        </div>
      ) : null}

      {orphanTasks.length > 0 ? (
        <div
          className="hg-modal-info-box"
          role="status"
          data-testid="download-orphan-banner"
          style={{
            display: 'flex',
            flexWrap: 'wrap',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 10,
            marginBottom: 12,
          }}
        >
          <div style={{ flex: '1 1 260px', fontSize: 13, lineHeight: 1.5 }}>
            检测到下载引擎中存在 {orphanTasks.length} 个未登记的残留任务（
            {formatDownloadOrphanSummary(orphanTasks)}），可能仍在后台下载或于重启后恢复。
          </div>
          <button
            id={`download-clear-orphans-btn-${providerId}`}
            type="button"
            className="hg-btn hg-btn-sm hg-btn-danger-subtle"
            disabled={mutationBusy}
            onClick={onRequestClearOrphans}
            data-testid="download-clear-orphans-btn"
          >
            {mutationBusy ? '清除中…' : '一键清除残留任务'}
          </button>
        </div>
      ) : null}

      {/* Task List with Type B Task Completion Progress Bars */}
      <div className="hg-dm-docker-list" data-testid="download-task-list">
        {statusLoadError ? (
          <div
            className="hg-modal-danger-box hg-inline-alert-row"
            role="alert"
            style={{ marginTop: 0 }}
            data-testid="download-status-load-error"
          >
            <div className="hg-inline-alert-main">
              <HyperGlassIcon name="alert-triangle" size={16} className="hg-inline-alert-icon" />
              <span className="hg-inline-alert-text">{statusLoadError}</span>
            </div>
            <button
              type="button"
              className="hg-btn hg-btn-sm hg-inline-alert-action"
              disabled={loadingStatus || mutationBusy}
              onClick={onRetryStatus}
              data-testid="download-status-retry-btn"
            >
              {loadingStatus ? '加载中…' : '重新加载'}
            </button>
          </div>
        ) : null}
        {!statusLoadError || visibleTasks.length > 0 ? (
          <WorkbenchListState
            isLoading={loadingTaskList}
            isLoaded={liveLoaded}
            isEmpty={visibleTasks.length === 0}
            loadingText="正在读取下载引擎任务列表…"
            errorText="尚未获取到下载引擎任务列表，请刷新重试。"
            emptyText="当前筛选条件下暂无下载任务。"
            testId="download-live-empty-state"
          >
            {visibleTasks.map((task) => {
              const model = resolveDownloadTaskCardModel(task, providerId);
              return (
                <div
                  key={task.id}
                  className="hg-dm-drive-card hg-dl-task-card"
                  data-testid={`download-task-card-${task.id}`}
                >
                  <div className="hg-dl-task-top">
                    <div className="hg-dl-task-main">
                      <div className="hg-dl-task-header">
                        <span
                          className={`hg-dl-status-badge is-${model.statusTone}`}
                          data-testid={`download-task-badge-${task.id}`}
                        >
                          {model.statusLabel}
                        </span>
                        <span
                          className="hg-dl-task-title"
                          title={task.name}
                          data-testid={`download-task-title-${task.id}`}
                        >
                          {task.name}
                        </span>
                      </div>

                      <div className="hg-dl-task-metrics hg-tabular-nums">
                        <span>
                          ↓ {task.downloadSpeedText} · ↑ {task.uploadSpeedText}
                        </span>
                        <span>·</span>
                        <span data-testid={`download-task-size-${task.id}`}>
                          {model.sizeProgressText}
                        </span>
                        {model.errorReason ? (
                          <>
                            <span>·</span>
                            <span
                              className="hg-dl-error-reason"
                              data-testid={`download-task-error-${task.id}`}
                            >
                              {model.errorReason}
                            </span>
                          </>
                        ) : null}
                        {model.activityText ? (
                          <>
                            <span>·</span>
                            <span>{model.activityText}</span>
                          </>
                        ) : null}
                      </div>

                      <div className="hg-dl-task-path-row hg-tabular-nums">
                        <span
                          className="hg-dl-path-text"
                          title={model.sourceUri ?? undefined}
                          data-testid={`download-task-uri-${task.id}`}
                        >
                          下载地址：{model.sourceUri ?? '未记录'}
                        </span>
                      </div>

                      <div className="hg-dl-task-path-row hg-tabular-nums">
                        <span
                          className="hg-dl-path-text"
                          title={task.savePath}
                          data-testid={`download-task-savepath-${task.id}`}
                        >
                          落盘路径：{task.savePath}
                        </span>
                      </div>
                    </div>

                    <div className="hg-dl-task-side">
                      <div className="hg-dl-task-actions">
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          disabled={!model.canCopyLink}
                          onClick={() => onCopyTaskLink(task, model.sourceUri)}
                          title={model.canCopyLink ? '复制完整下载链接' : '该任务未记录原始下载链接'}
                          data-testid={`download-copy-link-${task.id}`}
                        >
                          复制下载链接
                        </button>
                        {model.primaryToggleLabel ? (
                          <button
                            type="button"
                            className="hg-btn hg-btn-sm"
                            disabled={mutationBusy}
                            onClick={() => onTogglePauseResume(task.id)}
                            data-testid={`download-toggle-pause-${task.id}`}
                          >
                            {model.primaryToggleLabel}
                          </button>
                        ) : null}
                        <button
                          id={`download-delete-task-btn-${task.id}`}
                          type="button"
                          className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                          disabled={mutationBusy}
                          onClick={() => onOpenDeleteModal(task)}
                          data-testid={`download-delete-task-${task.id}`}
                        >
                          删除
                        </button>
                      </div>

                      <span
                        className={`hg-dm-status-pill hg-dl-percent-pill hg-tabular-nums ${
                          model.percentTone === 'success'
                            ? 'hg-pill-ok'
                            : model.percentTone === 'warning'
                              ? 'hg-pill-warn'
                              : model.percentTone === 'danger'
                                ? 'hg-pill-danger'
                                : 'hg-pill-system'
                        }`}
                        data-testid={`download-task-status-${task.id}`}
                      >
                        {model.percentText}
                      </span>
                    </div>
                  </div>

                  <ProgressBar
                    trackOnly
                    ariaLabel={`${task.name} 下载进度`}
                    fillTestId={`download-progress-fill-${task.id}`}
                    model={{
                      kind: 'task',
                      fillPercent: model.widthPercent,
                      tone:
                        model.percentTone === 'success'
                          ? 'ok'
                          : model.percentTone === 'warning'
                            ? 'warn'
                            : model.percentTone === 'danger'
                              ? 'danger'
                              : 'primary',
                      valueLabel: model.percentText,
                      statusLabel: null,
                      captionLabel: null,
                    }}
                  />
                </div>
              );
            })}
          </WorkbenchListState>
        ) : null}
      </div>

      {/* Delete Task Confirmation Modal */}
      <HyperGlassModal
        isOpen={deleteModalTask !== null}
        modalId={`download-delete-task-modal-${providerId}`}
        title={deleteModalModel?.title ?? '删除下载任务'}
        subtitle={deleteModalTask?.name}
        triggerElementId={
          deleteModalTask ? `download-delete-task-btn-${deleteModalTask.id}` : undefined
        }
        closeDisabled={mutationBusy}
        closeAriaLabel="关闭删除任务确认弹窗"
        dialogTestId="download-delete-task-modal"
        onClose={onCloseDeleteModal}
        footer={({ onRequestClose }) => (
          <>
            <button
              type="button"
              className="hg-btn"
              disabled={mutationBusy}
              onClick={onRequestClose}
            >
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-danger"
              disabled={mutationBusy}
              onClick={onConfirmDeleteTask}
              data-testid="download-delete-confirm-btn"
            >
              {mutationBusy ? '删除中…' : (deleteModalModel?.confirmLabel ?? '确认删除')}
            </button>
          </>
        )}
      >
        <div className="hg-modal-info-box" style={{ marginTop: 0 }}>
          {deleteModalModel?.description}
        </div>
        <div style={{ marginTop: 12 }}>
          <HyperGlassCheckbox
            id={`download-delete-with-files-${providerId}`}
            checked={deleteWithFilesChecked}
            disabled={mutationBusy}
            onChange={setDeleteWithFilesChecked}
            testId="download-delete-with-files-checkbox"
            label={deleteModalModel?.checkboxLabel ?? '同时删除未完成的临时文件'}
          />
          {deleteModalModel?.checkboxHint ? (
            <div className="hg-field-hint" style={{ paddingLeft: 28 }}>
              {deleteModalModel.checkboxHint}
            </div>
          ) : null}
        </div>
        {deleteTaskError ? (
          <div role="alert" className="hg-modal-danger-box" style={{ marginTop: 12 }}>
            {deleteTaskError}
          </div>
        ) : null}
      </HyperGlassModal>
    </>
  );
};
