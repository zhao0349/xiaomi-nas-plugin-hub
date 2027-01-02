import React from 'react';
import { HyperGlassIcon } from '../../../frontend/src/components/HyperGlassIcon';
import { ProgressBar } from '../../../frontend/src/components/ProgressBar';
import { WorkbenchListState } from '../../../frontend/src/components/WorkbenchListState';
import {
  formatBytesHuman,
  PC_BACKUP_NON_DESTRUCTIVE_RECOVERY_NOTE,
  type PcBackupDeviceItem,
  type PcBackupJobItem,
} from './model';
import {
  formatPcBackupRetentionLabel,
  resolvePcBackupJobPresentation,
} from './presentationModel';

export interface JobsPanelProps {
  jobs: readonly PcBackupJobItem[];
  deviceById: ReadonlyMap<string, PcBackupDeviceItem>;
  deviceDisplayLabels: ReadonlyMap<string, string>;
  loadingStatus: boolean;
  liveLoaded: boolean;
  poolReady: boolean;
  mutationBusy: boolean;
  expandedIssuesJobs: Readonly<Record<string, boolean>>;
  onToggleIssues: (jobId: string) => void;
  onOpenRestoreBrowser: (job: PcBackupJobItem) => void;
  onOpenRetentionModal: (job: PcBackupJobItem) => void;
  onJobAction: (jobId: string, action: 'trigger' | 'full_verify' | 'pause' | 'resume') => void;
  onRequestDeleteJob: (job: PcBackupJobItem) => void;
}

export const JobsPanel: React.FC<JobsPanelProps> = ({
  jobs,
  deviceById,
  deviceDisplayLabels,
  loadingStatus,
  liveLoaded,
  poolReady,
  mutationBusy,
  expandedIssuesJobs,
  onToggleIssues,
  onOpenRestoreBrowser,
  onOpenRetentionModal,
  onJobAction,
  onRequestDeleteJob,
}) => {
  return (
    <section className="hg-dm-panel" data-testid="pcbackup-jobs-panel">
      <div className="hg-dm-panel-head">
        <div className="hg-dm-panel-title-wrap">
          <span className="hg-dm-section-icon">
            <HyperGlassIcon name="storage-pool" size={18} />
          </span>
          <div>
            <h2 className="hg-dm-panel-title">增量备份任务与恢复指引</h2>
          </div>
        </div>
      </div>

      <div className="hg-modal-info-box" data-testid="pcbackup-recovery-note">
        {PC_BACKUP_NON_DESTRUCTIVE_RECOVERY_NOTE}
      </div>

      <div className="hg-dm-docker-list" data-testid="pcbackup-jobs-list">
        <WorkbenchListState
          isLoading={loadingStatus}
          isLoaded={liveLoaded}
          isEmpty={jobs.length === 0}
          loadingText="正在读取 PC 增量备份任务列表…"
          errorText="尚未获取到 PC 增量备份任务列表，请刷新重试。"
          emptyText={
            poolReady
              ? '已连接 PC 备份服务端 · 当前暂无备份任务，请先配对电脑并授权本机目录后在上方创建。'
              : '已连接 PC 备份服务端 · 数据存储池暂未就绪（/nas/pool0），挂载就绪后可创建备份任务。'
          }
          testId="pcbackup-live-empty-state"
        >
          {jobs.map((job) => {
            const presentation = resolvePcBackupJobPresentation(job);
            const { progress } = presentation;
            const summary = job.reportSummary;
            const issues = summary?.issues ?? [];
            const issuesExpanded = Boolean(expandedIssuesJobs[job.id]);
            const canPauseResume = !job.deviceRevoked;
            const matchedDevice = job.deviceId ? deviceById.get(job.deviceId) : undefined;
            const jobDeviceLabel =
              matchedDevice && matchedDevice.deviceName.trim() === job.pcName.trim()
                ? (deviceDisplayLabels.get(matchedDevice.deviceId) ?? job.pcName)
                : job.pcName;
            return (
              <div
                key={job.id}
                className="hg-dm-drive-card"
                data-testid={`pcbackup-job-${job.id}`}
              >
                <div className="hg-dm-drive-head" style={{ flexWrap: 'wrap' }}>
                  <div className="hg-dm-drive-title-group" style={{ flex: '1 1 220px', minWidth: 0 }}>
                    <span className="hg-dm-drive-dev">{jobDeviceLabel}</span>
                    <span className="hg-dm-drive-model" title={job.sourcePath}>
                      {job.sourceName ? `${job.sourceName} (${job.sourcePath})` : job.sourcePath}
                    </span>
                  </div>
                  <div className="hg-wb-actions" style={{ minWidth: 0, maxWidth: '100%', flex: '0 1 auto' }}>
                    <span
                      className={`hg-dm-status-pill ${
                        presentation.badgeTone === 'success'
                          ? 'hg-pill-ok'
                          : presentation.badgeTone === 'warning'
                            ? 'hg-pill-warn'
                            : presentation.badgeTone === 'danger'
                              ? 'hg-pill-danger'
                              : presentation.badgeTone === 'neutral'
                                ? 'hg-pill-neutral'
                                : 'hg-pill-system'
                      }`}
                      data-testid={`pcbackup-job-status-${job.id}`}
                    >
                      {presentation.badgeLabel}
                    </span>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm hg-btn-primary"
                      disabled={mutationBusy || !poolReady}
                      onClick={() => onOpenRestoreBrowser(job)}
                      data-testid={`pcbackup-restore-${job.id}`}
                    >
                      <HyperGlassIcon name="rollback" size={14} />
                      <span>浏览与恢复</span>
                    </button>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      disabled={mutationBusy}
                      onClick={() => onOpenRetentionModal(job)}
                      data-testid={`pcbackup-retention-${job.id}`}
                    >
                      <HyperGlassIcon name="settings-gear" size={14} />
                      <span>版本策略</span>
                    </button>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      disabled={mutationBusy || job.status === 'paused' || Boolean(job.deviceRevoked)}
                      onClick={() => onJobAction(job.id, 'trigger')}
                      data-testid={`pcbackup-trigger-${job.id}`}
                    >
                      立即备份
                    </button>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      disabled={mutationBusy || job.status === 'paused' || Boolean(job.deviceRevoked)}
                      onClick={() => onJobAction(job.id, 'full_verify')}
                      data-testid={`pcbackup-verify-${job.id}`}
                    >
                      完整校验
                    </button>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      disabled={mutationBusy || !canPauseResume}
                      onClick={() =>
                        onJobAction(job.id, job.status === 'paused' ? 'resume' : 'pause')
                      }
                      data-testid={`pcbackup-toggle-${job.id}`}
                    >
                      {job.status === 'paused' ? '继续' : '暂停'}
                    </button>
                    <button
                      id={`pcbackup-delete-${job.id}`}
                      type="button"
                      className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                      disabled={mutationBusy}
                      onClick={() => onRequestDeleteJob(job)}
                      data-testid={`pcbackup-delete-${job.id}`}
                    >
                      删除
                    </button>
                  </div>
                </div>

                <div className="hg-dm-docker-meta hg-tabular-nums" style={{ overflowWrap: 'anywhere' }}>
                  <span>NAS 目标：{job.nasTargetPath}</span>
                  <span>·</span>
                  <span>计划：{job.scheduleLabel}</span>
                  <span>·</span>
                  <span data-testid={`pcbackup-job-retention-${job.id}`}>
                    版本策略：{job.retentionLabel || formatPcBackupRetentionLabel(job.retentionPolicy)}
                  </span>
                  <span>·</span>
                  <span data-testid={`pcbackup-job-archive-usage-${job.id}`}>
                    历史归档：{job.versionArchiveBytesText || formatBytesHuman(job.versionArchiveBytes ?? 0)}（{job.versionArchiveCount ?? 0} 个版本）
                  </span>
                  <span>·</span>
                  <span>已传输：{job.transferredBytesText}</span>
                </div>

                {job.pendingCommand && job.pendingCommand.status === 'dispatched' ? (
                  <div style={{ fontSize: 12, color: 'var(--status-system-text)' }}>
                    指令待执行：{job.pendingCommand.type === 'full_verify' ? '完整哈希校验' : '立即增量备份'}
                    （等待伴侣下一次心跳/调度确认）
                  </div>
                ) : null}

                <div className="hg-progress-wrap">
                  <div className="hg-progress-meta hg-tabular-nums">
                    <span style={{ overflowWrap: 'anywhere' }}>{job.lastSyncAt}</span>
                    <span>{progress.statusText}</span>
                  </div>
                  <ProgressBar
                    trackOnly
                    ariaLabel={`${job.pcName} ${job.sourceName || job.sourcePath} 备份进度`}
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

                <div className="hg-dm-drive-stats hg-tabular-nums">
                  <div className="hg-dm-drive-stat">
                    <span>新增/更新</span>
                    <strong>{summary ? summary.backedUp : job.addedFiles + job.modifiedFiles}</strong>
                  </div>
                  <div className="hg-dm-drive-stat">
                    <span>未变化</span>
                    <strong>{summary ? summary.unchanged : job.unchangedFiles}</strong>
                  </div>
                  <div className="hg-dm-drive-stat">
                    <span>规则过滤</span>
                    <strong>{summary ? summary.filtered : 0}</strong>
                  </div>
                  <div className="hg-dm-drive-stat">
                    <span>跳过异常</span>
                    <strong>{summary ? summary.skipped : 0}</strong>
                  </div>
                  <div className="hg-dm-drive-stat">
                    <span>失败条目</span>
                    <strong>{summary ? summary.failed : 0}</strong>
                  </div>
                </div>

                {issues.length > 0 ? (
                  <div>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      aria-expanded={issuesExpanded}
                      aria-controls={`pcbackup-issues-panel-${job.id}`}
                      onClick={() => onToggleIssues(job.id)}
                      data-testid={`pcbackup-issues-toggle-${job.id}`}
                    >
                      {issuesExpanded ? `收起明细 (${issues.length})` : `查看跳过/失败明细 (${issues.length})`}
                    </button>
                    {issuesExpanded ? (
                      <div
                        id={`pcbackup-issues-panel-${job.id}`}
                        className="hg-completed-path-list"
                        style={{ marginTop: 8, overflowWrap: 'anywhere' }}
                      >
                        {issues.map((it, idx) => (
                          <div key={`${job.id}-issue-${idx}`}>
                            [{it.kind}] {it.path} — {it.reason}
                          </div>
                        ))}
                      </div>
                    ) : null}
                  </div>
                ) : null}
              </div>
            );
          })}
        </WorkbenchListState>
      </div>
    </section>
  );
};
