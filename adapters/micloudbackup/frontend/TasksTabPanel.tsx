import type { ReactNode } from 'react';
import { ProgressBar } from '../../../frontend/src/components/ProgressBar';
import { SegmentedControl } from '../../../frontend/src/components/SegmentedControl';
import { computeTaskOverlaps, formatOverlapLabelPreview } from './overlap';
import { TaskRunStatus } from './TaskRunStatus';
import {
  dirPresetLabel,
  driveSyncModeLabel,
  formatBytes,
  formatDriveScopeSummary,
  formatRecorderCategoriesSummary,
  formatTimestamp,
  isRealtimeSupportedTaskType,
  mediaFilterLabel,
  scheduleLabel,
  taskTypeLabel,
  type MiCloudTaskSummary,
  type MiCloudTaskType,
} from './types';
import type { MiCloudBackupWorkbenchController } from './useMiCloudBackupWorkbench';

interface TasksTabPanelProps {
  ctrl: MiCloudBackupWorkbenchController;
  renderAccountPicker: (scope: 'tasks' | 'runs') => ReactNode;
  onDeleteTask: (task: MiCloudTaskSummary) => void;
}

export function TasksTabPanel({ ctrl, renderAccountPicker, onDeleteTask }: TasksTabPanelProps) {
  const {
    accounts,
    tasks,
    accountById,
    accountFilterState,
    accountFilteredTasks,
    filteredTasks,
    taskTypeFilter,
    setTaskTypeFilter,
    galleryTaskCount,
    recorderTaskCount,
    driveTaskCount,
    noteTaskCount,
    contactTaskCount,
    smsTaskCount,
    calllogTaskCount,
    highlightedTaskId,
    busyTaskIds,
    setEditingTask,
    setTaskModalOpen,
    setVerifyTaskId,
    setVerifySourceRunId,
    setVerifySessionId,
    setVerifyActionSubmitted,
    verifySessionRef,
    verifyActionSubmittedRef,
    openFailedModal,
    handleTaskAction,
  } = ctrl;

  return (
            <>
          {tasks.length > 0 || accountFilterState.showPicker ? (
            <div className="mcb-filter-bar">
              {tasks.length > 0 ? (
                <SegmentedControl
                  options={[
                    { id: 'all', label: '全部', count: accountFilteredTasks.length },
                    { id: 'gallery', label: '云相册', count: galleryTaskCount },
                    { id: 'recorder', label: '云录音', count: recorderTaskCount },
                    { id: 'drive', label: '云盘', count: driveTaskCount },
                    { id: 'note', label: '云笔记', count: noteTaskCount },
                    { id: 'contact', label: '通讯录', count: contactTaskCount },
                    { id: 'sms', label: '短信', count: smsTaskCount },
                    { id: 'calllog', label: '通话记录', count: calllogTaskCount },
                  ]}
                  value={taskTypeFilter}
                  onChange={(next) => setTaskTypeFilter(next as 'all' | MiCloudTaskType)}
                  ariaLabel="按类型筛选任务"
                />
              ) : null}
              {renderAccountPicker('tasks')}
            </div>
          ) : null}

          {filteredTasks.length === 0 ? (
            <div className="mcb-card mcb-empty">
              <h2>{tasks.length === 0 ? '暂无备份任务' : '当前筛选条件下暂无任务'}</h2>
              <p>
                {accounts.length === 0
                  ? '请先添加一个小米账号（支持扫码、密码及导入 cURL），随后即可创建云相册、云录音、云盘、云笔记、通讯录、短信或通话记录自动备份任务。'
                  : tasks.length === 0
                    ? '点击右上角「新建备份任务」，选择备份数据类型与 NAS 目标目录即可开始。'
                    : '可切换上方类型或账号筛选条件查看全部任务。'}
              </p>
            </div>
          ) : (
            <div className="mcb-grid">
              {filteredTasks.map((task) => {
                const isRecorder = task.taskType === 'recorder';
                const isDrive = task.taskType === 'drive';
                const legacyRebuild = task.blockedCode === 'REBUILD_REVIEW_REQUIRED';
                const isNote = task.taskType === 'note';
                const isContact = task.taskType === 'contact';
                const isSms = task.taskType === 'sms';
                const isCalllog = task.taskType === 'calllog';
                const isStructured = isNote || isContact || isSms || isCalllog;
                const rtSupported = isRealtimeSupportedTaskType(task.taskType);
                const overlapUnit = isRecorder ? '个分类' : isDrive ? '项范围' : isStructured ? '项' : '个相册';
                const prog = task.progress;
                const phaseLabel = prog?.phase === 'scanning'
                  ? isRecorder ? '正在扫描云端录音'
                    : isDrive ? '正在扫描云盘目录树'
                      : isNote ? '正在扫描云笔记与待办'
                        : isContact ? '正在拉取云端通讯录'
                          : isSms ? '正在扫描云端短信'
                            : isCalllog ? '正在拉取云端通话记录' : '正在扫描云端相册'
                  : prog?.phase === 'verifying' ? '正在校验本地文件'
                    : prog?.phase === 'repairing' ? '正在补拉异常文件'
                      : prog?.phase === 'local_only' ? '正在生成本地文件清单'
                        : prog?.phase === 'rebuilding' ? '正在核对本地文件'
                          : prog?.phase === 'resolve_conflicts' ? '正在处理重建冲突'
                            : prog?.phase === 'downloading' ? '正在同步文件' : '正在处理';

                const cardOverlaps = computeTaskOverlaps(
                  {
                    id: task.id,
                    taskType: task.taskType,
                    accountId: task.accountId,
                    targetDir: task.targetDir,
                    dirPreset: task.dirPreset,
                    mediaFilter: task.mediaFilter,
                    selectedAlbumIds: task.selectedAlbumIds,
                    selectedSharedAlbumIds: task.selectedSharedAlbumIds,
                    selectedCategories: task.selectedCategories,
                    driveScope: task.driveScope,
                    selectedDriveFolderIds: task.selectedDriveFolderIds,
                    includeDriveRootFiles: task.includeDriveRootFiles,
                    includePrivateAlbum: isNote ? Boolean(task.includePrivateNotes) : task.includePrivateAlbum,
                    privateEffectivePath: (isNote ? task.includePrivateNotes : task.includePrivateAlbum) ? task.privateEffectivePath : '',
                  },
                  tasks,
                );
                const diffOverlaps = cardOverlaps.filter((o) => o.diffDestLabels.length > 0);
                const hasPrivatePath = Boolean(
                  ((!isRecorder && !isDrive && !isStructured && task.includePrivateAlbum) ||
                    (isNote && task.includePrivateNotes)) &&
                    task.privateEffectivePath,
                );
                const verifySum = task.lastVerifySummary;
                const verifyAnomaly = verifySum
                  ? verifySum.missingCount + verifySum.mismatchCount + verifySum.unreadableCount
                  : 0;
                const parentAcct = accountById.get(task.accountId);
                const rtUnavailable = Boolean(!task.enabled || !parentAcct);
                const rtAuthExpired = Boolean(
                  rtSupported &&
                    task.realtimeEnabled &&
                    !rtUnavailable &&
                    (parentAcct?.status === 'auth_expired' || parentAcct?.realtimeStatus === 'auth_expired'),
                );
                const typeBadgeClass = isRecorder
                  ? 'mcb-badge-recorder'
                  : isDrive
                    ? 'mcb-badge-drive'
                    : isNote
                      ? 'mcb-badge-note'
                      : isContact
                        ? 'mcb-badge-contact'
                        : isSms
                          ? 'mcb-badge-sms'
                          : isCalllog
                            ? 'mcb-badge-calllog'
                            : 'mcb-badge-primary';
                const busyAction = busyTaskIds[task.id];
                const isTaskBusy = Boolean(busyAction);
                const busyLabel = busyAction === 'stop' ? '停止中…' : '提交中…';
                return (
                  <article
                    key={task.id}
                    tabIndex={-1}
                    className={`mcb-card${highlightedTaskId === task.id ? ' mcb-card-highlight' : ''}`}
                    data-testid={`mcb-task-card-${task.id}`}
                  >
                    <div className="mcb-card-header">
                      <div className="mcb-card-title-wrap">
                        <div className="mcb-card-title-row">
                          <h2 className="mcb-card-title">{task.name}</h2>
                          <div className="mcb-badges">
                            <span className={`mcb-badge ${typeBadgeClass}`}>
                              {taskTypeLabel(task.taskType)}
                            </span>
                            {isRecorder ? (
                              <>
                                {task.metadataSidecar ? <span className="mcb-badge mcb-badge-neutral">JSON</span> : null}
                                {task.audioTagBackfillMp3 ? <span className="mcb-badge mcb-badge-neutral">ID3</span> : null}
                              </>
                            ) : isDrive ? (
                              <span className="mcb-badge mcb-badge-neutral">{driveSyncModeLabel(task.driveSyncMode)}</span>
                            ) : isNote ? (
                              <>
                                {task.includeTodo !== false ? <span className="mcb-badge mcb-badge-neutral">含待办</span> : null}
                                {task.noteArchiveHistory !== false ? <span className="mcb-badge mcb-badge-neutral">保留历史</span> : null}
                                {task.includePrivateNotes ? <span className="mcb-badge mcb-badge-warning">含私密笔记</span> : null}
                              </>
                            ) : isContact ? (
                              <span className="mcb-badge mcb-badge-neutral">
                                {Number(task.contactSnapshotRetention || 0) > 0
                                  ? `保留 ${task.contactSnapshotRetention} 份快照`
                                  : '无限快照'}
                              </span>
                            ) : isSms ? (
                              <>
                                {task.smsIncludeLocked !== false ? <span className="mcb-badge mcb-badge-neutral">含收藏</span> : null}
                                {task.smsExportMarkdown !== false ? <span className="mcb-badge mcb-badge-neutral">MD</span> : null}
                                {task.smsExportCsv !== false ? <span className="mcb-badge mcb-badge-neutral">CSV</span> : null}
                              </>
                            ) : isCalllog ? (
                              <>
                                {task.calllogExportCsv !== false ? <span className="mcb-badge mcb-badge-neutral">CSV</span> : null}
                                {task.calllogLookupContacts !== false ? <span className="mcb-badge mcb-badge-neutral">关联联系人</span> : null}
                              </>
                            ) : (
                              <>
                                {task.mediaFilter && task.mediaFilter !== 'all' ? (
                                  <span className="mcb-badge mcb-badge-neutral">{mediaFilterLabel(task.mediaFilter)}</span>
                                ) : null}
                                {task.xmpSidecar ? <span className="mcb-badge mcb-badge-neutral">XMP</span> : null}
                                {task.includePrivateAlbum ? <span className="mcb-badge mcb-badge-warning">含私密相册</span> : null}
                              </>
                            )}
                            {rtSupported && task.realtimeEnabled ? (
                              <span
                                className={`mcb-badge ${
                                  rtUnavailable
                                    ? 'mcb-badge-neutral'
                                    : rtAuthExpired
                                      ? 'mcb-badge-danger'
                                      : 'mcb-badge-primary'
                                }`}
                              >
                                {rtUnavailable ? '实时已暂停' : rtAuthExpired ? '实时需重登' : '实时触发'}
                              </span>
                            ) : null}
                            {task.blockedCode ? (
                              <span className="mcb-badge mcb-badge-danger" data-testid={`mcb-task-blocked-badge-${task.id}`}>
                                {legacyRebuild ? '旧版重建记录' : task.blockedCode === 'TASK_DIR_CONFLICT' ? '目录冲突' : '已阻塞'}
                              </span>
                            ) : null}
                            {task.rebuildPending && <span className="mcb-badge mcb-badge-warning">
                              {task.runtimeState === 'idle' ? '待继续重建' : '原位重建'}
                            </span>}
                            <TaskRunStatus
                              task={task}
                              onInspect={(id) => openFailedModal(id, 'tasks', `mcb-failed-btn-${id}`)}
                            />
                          </div>
                        </div>
                        <span className="mcb-card-sub">{task.accountLabel}</span>
                      </div>
                      <div className="mcb-card-actions">
                        {task.runtimeState === 'idle' ? (
                          <button
                            type="button"
                            className="hg-btn hg-btn-sm hg-btn-primary"
                            disabled={legacyRebuild || isTaskBusy}
                            aria-busy={isTaskBusy || undefined}
                            onClick={() => void handleTaskAction('tasks/run', task, `已将任务「${task.name}」加入${task.rebuildPending ? '重建' : '备份'}队列`)}
                            id={`mcb-run-task-${task.id}`}
                            data-testid={`mcb-run-task-${task.id}`}
                          >
                            {isTaskBusy ? busyLabel : task.rebuildPending ? '继续重建' : '立即备份'}
                          </button>
                        ) : (
                          <button
                            type="button"
                            className="hg-btn hg-btn-sm"
                            disabled={isTaskBusy}
                            aria-busy={isTaskBusy || undefined}
                            id={`mcb-run-task-${task.id}`}
                            onClick={() => void handleTaskAction('tasks/stop', task, `已请求停止任务「${task.name}」`)}
                          >
                            {isTaskBusy ? busyLabel : '停止'}
                          </button>
                        )}
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          disabled={legacyRebuild || task.rebuildPending}
                          onClick={() => {
                            const nextSessionId = verifySessionRef.current.sessionId + 1;
                            verifySessionRef.current = { sessionId: nextSessionId, sourceRunId: null };
                            setVerifySessionId(nextSessionId);
                            setVerifySourceRunId(null);
                            verifyActionSubmittedRef.current = false;
                            setVerifyActionSubmitted(false);
                            setVerifyTaskId(task.id);
                          }}
                          id={`mcb-verify-btn-${task.id}`}
                          data-testid={`mcb-verify-btn-${task.id}`}
                        >
                          {verifyAnomaly > 0 ? `校验 (${verifyAnomaly})` : '校验'}
                        </button>
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          disabled={legacyRebuild}
                          onClick={() => {
                            setEditingTask(task);
                            setTaskModalOpen(true);
                          }}
                        >
                          编辑
                        </button>
                        <button
                          type="button"
                          id={`mcb-delete-task-${task.id}`}
                          className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                          data-testid={`mcb-delete-task-${task.id}`}
                          onClick={() => onDeleteTask(task)}
                        >
                          删除
                        </button>
                      </div>
                    </div>

                    <dl className="mcb-meta-list">
                      <div className={hasPrivatePath ? 'mcb-meta-item mcb-meta-item-half' : 'mcb-meta-item mcb-meta-item-full'}>
                        <dt>目标目录</dt>
                        <dd>{task.targetDir}</dd>
                      </div>
                      {hasPrivatePath ? (
                        <div className="mcb-meta-item mcb-meta-item-half">
                          <dt>{isNote ? '私密笔记目录' : '私密目录'}</dt>
                          <dd>{task.privateEffectivePath}</dd>
                        </div>
                      ) : null}
                      <div className="mcb-meta-item">
                        <dt>
                          {isRecorder
                            ? '录音分类'
                            : isDrive
                              ? '云盘范围'
                              : isStructured
                                ? '归档内容'
                                : '相册范围'}
                        </dt>
                        <dd>
                          {isRecorder ? (
                            formatRecorderCategoriesSummary(task.selectedCategories)
                          ) : isDrive ? (
                            formatDriveScopeSummary(task)
                          ) : isNote ? (
                            <>
                              Markdown + JSON + 附件
                              {task.includeTodo !== false ? ' · 待办' : ''}
                              {task.includePrivateNotes ? ' · 私密笔记' : ''}
                            </>
                          ) : isContact ? (
                            'vCard 3.0 + JSON + 头像'
                          ) : isSms ? (
                            <>
                              JSON{task.smsExportCsv !== false ? ' + CSV' : ''}
                              {task.smsExportMarkdown !== false ? ' + 对话 MD' : ''}
                              {task.smsIncludeLocked !== false ? '（含收藏）' : ''}
                            </>
                          ) : isCalllog ? (
                            <>
                              JSON{task.calllogExportCsv !== false ? ' + CSV' : ''}
                              {task.calllogLookupContacts !== false ? '（关联联系人）' : ''}
                            </>
                          ) : (
                            <>
                              普通 {task.selectedAlbumIds.length} · 共享 {task.selectedSharedAlbumIds.length}
                              {task.includePrivateAlbum ? ' · 私密相册' : ''}
                              {' · '}{mediaFilterLabel(task.mediaFilter)}
                            </>
                          )}
                        </dd>
                      </div>
                      <div className="mcb-meta-item">
                        <dt>{isDrive ? '模式与计划' : isStructured ? '同步计划' : '目录与计划'}</dt>
                        <dd>
                          {isDrive ? `${driveSyncModeLabel(task.driveSyncMode)} · ` : isStructured ? '' : `${dirPresetLabel(task.dirPreset, task.taskType)} · `}
                          {!task.enabled
                            ? '已停用自动触发'
                            : !rtSupported
                              ? scheduleLabel(task.schedule, task.dailyTime)
                              : !parentAcct && task.realtimeEnabled
                                ? '所属账号已移除（实时已暂停）'
                                : rtAuthExpired && task.schedule === 'manual'
                                  ? '实时触发已暂停（需重新登录）'
                                  : rtAuthExpired
                                    ? `${scheduleLabel(task.schedule, task.dailyTime)} · 实时需重登`
                                    : task.realtimeEnabled && task.schedule === 'manual'
                                      ? '实时触发（60 秒防抖）'
                                      : task.realtimeEnabled
                                        ? `${scheduleLabel(task.schedule, task.dailyTime)} + 实时触发`
                                        : scheduleLabel(task.schedule, task.dailyTime)}
                        </dd>
                      </div>
                      <div className="mcb-meta-item">
                        <dt>已同步 / 失败</dt>
                        <dd className="hg-tabular-nums">
                          {task.syncedCount} / {task.failedCount}
                          {verifySum
                            ? ` · 校验${verifyAnomaly > 0 ? `异常 ${verifyAnomaly}` : '正常'}`
                            : ''}
                        </dd>
                      </div>
                      <div className="mcb-meta-item">
                        <dt>上次运行</dt>
                        <dd className="hg-tabular-nums">{formatTimestamp(task.lastRunAt)}</dd>
                      </div>
                    </dl>

                    {task.blockedCode ? (
                      <div className="hg-modal-danger-box mcb-form-stack" role="alert" data-testid={`mcb-task-blocked-${task.id}`}>
                        <p style={{ margin: 0 }}>
                          <strong>{legacyRebuild ? '旧版重建记录未启用：' : '自动备份已阻塞：'}</strong>
                          {task.blockedReason || '目标目录存在冲突，请修改为独立目录后自动恢复。'}
                        </p>
                        {!legacyRebuild ? <div>
                          <button
                            type="button"
                            className="hg-btn hg-btn-sm"
                            onClick={() => {
                              setEditingTask(task);
                              setTaskModalOpen(true);
                            }}
                          >
                            修改目录
                          </button>
                        </div> : null}
                      </div>
                    ) : null}

                    {task.runtimeState === 'running' && prog ? (
                      <div className="mcb-form-stack">
                        {typeof prog.percent === 'number' && Number.isFinite(prog.percent) ? (
                          <ProgressBar
                            ariaLabel={`${task.name} 备份进度`}
                            spec={{ kind: 'task', percent: prog.percent, phase: 'running' }}
                          />
                        ) : (
                          <div
                            className="hg-op-indeterminate-track"
                            role="progressbar"
                            aria-label={`${task.name} 备份进度`}
                            aria-valuetext={phaseLabel}
                          >
                            <div className="hg-op-indeterminate-bar" />
                          </div>
                        )}
                        <span className="mcb-card-sub">
                          {phaseLabel}{prog.currentFile ? `：${prog.currentFile}` : '…'}
                          {typeof prog.totalItems === 'number' && prog.totalItems > 0
                            ? `（${prog.processed ?? prog.downloaded + prog.skipped + prog.failed}/${prog.totalItems}）`
                            : typeof prog.processed === 'number' && prog.processed > 0 ? `（已处理 ${prog.processed} 项）` : ''}
                          {prog.phase !== 'verifying' && <> · 新增 {prog.downloaded} / 跳过 {prog.skipped}
                            {prog.reused ? `（含已复用 ${prog.reused}）` : ''} / 失败 {prog.failed}
                            {prog.conflicts ? `（含待处理冲突 ${prog.conflicts}）` : ''}</>}
                          {prog.bytes > 0 ? ` · 已传输 ${formatBytes(prog.bytes)}` : ''}
                        </span>
                      </div>
                    ) : task.lastRunMessage ? (
                      <span className="mcb-card-sub">{task.lastRunMessage}</span>
                    ) : null}

                    {!task.blockedCode && diffOverlaps.length > 0 ? (
                      <span className="mcb-card-sub" data-testid={`mcb-task-overlap-${task.id}`}>
                        {diffOverlaps.map((o) => `与「${o.task.name}」（${formatOverlapLabelPreview(o.diffDestLabels, 3, overlapUnit)}）存在不同目录副本`).join('；')}
                      </span>
                    ) : null}
                  </article>
                );
              })}
            </div>
          )}
            </>
  );
}
