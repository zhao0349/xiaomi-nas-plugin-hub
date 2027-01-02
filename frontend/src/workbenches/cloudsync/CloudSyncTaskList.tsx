import React from 'react';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';
import { ProgressBar } from '../../components/ProgressBar';
import { resolveTaskProgressPresentation } from '../../lib/taskProgressState';
import {
  CLOUD_SYNC_PROVIDERS,
  type CloudSyncProviderId,
  type CloudSyncState,
  type CloudSyncTask,
} from '../../lib/pluginWorkbenches';
import { formatCloudSyncTaskRuleSummary } from './presentationModel';

export interface CloudSyncTaskListProps {
  providerId: CloudSyncProviderId;
  state: CloudSyncState;
  activeTasks: readonly CloudSyncTask[];
  mutationBusy: boolean;
  onTaskAction: (taskId: string, action: 'pause' | 'resume' | 'run_now' | 'delete') => void;
  onOpenEditTaskModal: (task: CloudSyncTask) => void;
  onOpenHistoryModal: (task: CloudSyncTask) => void;
  onRequestDeleteTask: (task: CloudSyncTask) => void;
}

export const CloudSyncTaskList: React.FC<CloudSyncTaskListProps> = ({
  providerId,
  state,
  activeTasks,
  mutationBusy,
  onTaskAction,
  onOpenEditTaskModal,
  onOpenHistoryModal,
  onRequestDeleteTask,
}) => {
  const providerMeta = CLOUD_SYNC_PROVIDERS[providerId];

  return (
    <section className="hg-dm-panel" data-testid="cloudsync-tasks-panel">
      <div className="hg-dm-panel-head">
        <div className="hg-dm-panel-title-wrap">
          <span className="hg-dm-section-icon">
            <HyperGlassIcon name="folder" size={18} />
          </span>
          <div>
            <h2 className="hg-dm-panel-title">同步任务列表</h2>
          </div>
        </div>
      </div>

      {state.phase !== 'connected' || !state.activeAccount ? (
        <div
          className="hg-modal-info-box"
          style={{ textAlign: 'center', padding: '24px 16px' }}
          data-testid="cloudsync-unconnected-tasks-placeholder"
        >
          连接账号后查看同步任务
        </div>
      ) : activeTasks.length === 0 ? (
        <div
          className="hg-modal-info-box"
          style={{ textAlign: 'center', padding: '24px 16px' }}
          data-testid="cloudsync-empty-account-tasks"
        >
          还没有同步任务
        </div>
      ) : (
        <div className="hg-dm-docker-list" data-testid="cloudsync-account-task-list">
          {activeTasks.map((task) => {
            const progress = resolveTaskProgressPresentation(
              task.percent,
              task.serverConfirmedCompleted,
              task.status,
            );
            const ruleChips = formatCloudSyncTaskRuleSummary(task);
            return (
              <div
                key={task.id}
                className="hg-dm-drive-card"
                data-testid={`cloudsync-task-card-${task.id}`}
              >
                <div className="hg-dm-drive-head">
                  <div className="hg-dm-drive-title-group">
                    <span className="hg-dm-drive-dev">{task.name}</span>
                    <span className="hg-dm-drive-model hg-tabular-nums">
                      {task.direction === 'bidirectional'
                        ? `NAS (${task.nasPath}) ⇄ ${providerMeta.providerName} (${task.cloudPath})`
                        : task.direction === 'upload'
                          ? `NAS (${task.nasPath}) → ${providerMeta.providerName} (${task.cloudPath})`
                          : `${providerMeta.providerName} (${task.cloudPath}) → NAS (${task.nasPath})`}
                    </span>
                    {ruleChips.length > 0 ? (
                      <div
                        style={{
                          display: 'flex',
                          flexWrap: 'wrap',
                          gap: 6,
                          marginTop: 6,
                        }}
                        data-testid={`cloudsync-task-rules-${task.id}`}
                      >
                        {ruleChips.map((chip) => (
                          <span
                            key={chip}
                            className="hg-status-chip hg-tabular-nums"
                            style={{ fontSize: 11.5 }}
                          >
                            {chip}
                          </span>
                        ))}
                      </div>
                    ) : null}
                  </div>
                  <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8 }}>
                    <span
                      className={`hg-dm-status-pill ${
                        progress.tone === 'success'
                          ? 'hg-pill-ok'
                          : progress.tone === 'warning'
                            ? 'hg-pill-warn'
                            : progress.tone === 'danger'
                              ? 'hg-pill-danger'
                              : 'hg-pill-system'
                      }`}
                      data-testid={`cloudsync-task-status-${task.id}`}
                    >
                      {progress.statusText}
                    </span>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      disabled={mutationBusy}
                      onClick={() => onTaskAction(task.id, 'run_now')}
                      data-testid={`cloudsync-task-run-${task.id}`}
                    >
                      立即同步
                    </button>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      disabled={mutationBusy}
                      onClick={() =>
                        onTaskAction(
                          task.id,
                          task.status === 'paused' ? 'resume' : 'pause',
                        )
                      }
                      data-testid={`cloudsync-task-toggle-${task.id}`}
                    >
                      {task.status === 'paused' ? '继续' : '暂停'}
                    </button>
                    <button
                      id={`cloudsync-task-edit-${task.id}`}
                      type="button"
                      className="hg-btn hg-btn-sm"
                      disabled={mutationBusy}
                      onClick={() => onOpenEditTaskModal(task)}
                      data-testid={`cloudsync-task-edit-${task.id}`}
                    >
                      编辑
                    </button>
                    <button
                      id={`cloudsync-task-history-${task.id}`}
                      type="button"
                      className="hg-btn hg-btn-sm"
                      disabled={mutationBusy}
                      onClick={() => onOpenHistoryModal(task)}
                      data-testid={`cloudsync-task-history-${task.id}`}
                    >
                      历史
                    </button>
                    <button
                      id={`cloudsync-task-delete-${task.id}`}
                      type="button"
                      className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                      disabled={mutationBusy}
                      onClick={() => onRequestDeleteTask(task)}
                      data-testid={`cloudsync-task-delete-${task.id}`}
                    >
                      删除
                    </button>
                  </div>
                </div>

                <div className="hg-progress-wrap">
                  <div className="hg-progress-meta hg-tabular-nums">
                    <span>{task.lastRunText}</span>
                    <span>{progress.statusText}</span>
                  </div>
                  <ProgressBar
                    trackOnly
                    ariaLabel={`${task.name} 同步进度`}
                    model={{
                      kind: 'task',
                      fillPercent: progress.widthPercent,
                      tone:
                        progress.tone === 'success'
                          ? 'ok'
                          : progress.tone === 'warning'
                            ? 'warn'
                            : progress.tone === 'danger'
                              ? 'danger'
                              : 'primary',
                      valueLabel: progress.statusText,
                      statusLabel: null,
                      captionLabel: null,
                    }}
                  />
                </div>
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
};
