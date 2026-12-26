import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AdaptivePicker } from '../components/AdaptivePicker';
import { HyperGlassModal } from '../components/HyperGlassModal';
import { useToast } from '../components/NotificationCenterProvider';
import { ProgressBar } from '../components/ProgressBar';
import { SegmentedControl } from '../components/SegmentedControl';
import { AccountLoginModal, E2eeUnlockModal } from './micloudbackup/AccountModals';
import { mcbGet, mcbPost } from './micloudbackup/client';
import { computeTaskOverlaps, formatOverlapLabelPreview } from './micloudbackup/overlap';
import { TaskModal } from './micloudbackup/TaskModal';
import { computeLatestVerifyRunMarker, VerifyModal } from './micloudbackup/VerifyModal';
import {
  dirPresetLabel,
  driveSyncModeLabel,
  formatBytes,
  formatDriveScopeSummary,
  formatRecorderCategoriesSummary,
  formatTimestamp,
  isRealtimeSupportedTaskType,
  mediaFilterLabel,
  realtimeStatusMeta,
  runStatusMeta,
  scheduleLabel,
  taskTypeLabel,
  triggerLabel,
  type MiCloudAccountSummary,
  type MiCloudFailedItem,
  type MiCloudStateResponse,
  type MiCloudTaskSummary,
  type MiCloudTaskType,
} from './micloudbackup/types';
import './micloudbackup/micloudbackup.css';

type MainTab = 'tasks' | 'accounts' | 'runs';

export function MiCloudBackupWorkbench() {
  const [tab, setTab] = useState<MainTab>('tasks');
  const [state, setState] = useState<MiCloudStateResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const toast = useToast();
  const [accountFilter, setAccountFilter] = useState('all');
  const [taskTypeFilter, setTaskTypeFilter] = useState<'all' | MiCloudTaskType>('all');

  // Modals
  const [loginModalOpen, setLoginModalOpen] = useState(false);
  const [reloginAccount, setReloginAccount] = useState<MiCloudAccountSummary | null>(null);
  const [e2eeAccount, setE2eeAccount] = useState<MiCloudAccountSummary | null>(null);
  const [taskModalOpen, setTaskModalOpen] = useState(false);
  const [editingTask, setEditingTask] = useState<MiCloudTaskSummary | null>(null);
  const [confirmDeleteAccount, setConfirmDeleteAccount] = useState<MiCloudAccountSummary | null>(null);
  const [confirmDeleteTask, setConfirmDeleteTask] = useState<MiCloudTaskSummary | null>(null);

  // Failed items & verify modals
  const [failedTask, setFailedTask] = useState<MiCloudTaskSummary | null>(null);
  const [failedItems, setFailedItems] = useState<MiCloudFailedItem[]>([]);
  const [failedLoading, setFailedLoading] = useState(false);
  const [verifyTaskId, setVerifyTaskId] = useState<string | null>(null);
  const [modalBusy, setModalBusy] = useState(false);
  const [modalError, setModalError] = useState('');

  const abortRef = useRef<AbortController | null>(null);

  const refreshState = useCallback(async (quiet = false) => {
    abortRef.current?.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    if (!quiet) setError('');
    try {
      const resp = await mcbGet<MiCloudStateResponse>('state', ctrl.signal);
      if (!ctrl.signal.aborted) {
        setState(resp);
        setLoading(false);
      }
    } catch (e) {
      if (!ctrl.signal.aborted) {
        setError(e instanceof Error ? e.message : '无法读取小米云备份状态');
        setLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    void refreshState(false);
    return () => {
      abortRef.current?.abort();
    };
  }, [refreshState]);

  const hasActiveQueue = Boolean(state?.queue.activeTaskId || (state?.queue.queuedTaskIds?.length ?? 0) > 0);
  useEffect(() => {
    const intervalMs = hasActiveQueue ? 2500 : 12000;
    const timer = window.setInterval(() => {
      if (!document.hidden) void refreshState(true);
    }, intervalMs);
    return () => window.clearInterval(timer);
  }, [hasActiveQueue, refreshState]);

  const accounts = state?.accounts ?? [];
  const tasks = state?.tasks ?? [];
  const recentRuns = state?.recentRuns ?? [];
  const accountById = useMemo(
    () => new Map(accounts.map((a) => [a.accountId, a])),
    [accounts],
  );
  const verifyTask = useMemo(
    () => (verifyTaskId ? tasks.find((t) => t.id === verifyTaskId) ?? null : null),
    [verifyTaskId, tasks],
  );

  const filteredTasks = useMemo(() => {
    return tasks.filter((t) => {
      if (accountFilter !== 'all' && t.accountId !== accountFilter) return false;
      if (taskTypeFilter !== 'all' && (t.taskType || 'gallery') !== taskTypeFilter) return false;
      return true;
    });
  }, [tasks, accountFilter, taskTypeFilter]);

  const galleryTaskCount = useMemo(
    () => tasks.filter((t) => (t.taskType || 'gallery') === 'gallery').length,
    [tasks],
  );
  const recorderTaskCount = useMemo(
    () => tasks.filter((t) => t.taskType === 'recorder').length,
    [tasks],
  );
  const driveTaskCount = useMemo(
    () => tasks.filter((t) => t.taskType === 'drive').length,
    [tasks],
  );
  const noteTaskCount = useMemo(
    () => tasks.filter((t) => t.taskType === 'note').length,
    [tasks],
  );
  const contactTaskCount = useMemo(
    () => tasks.filter((t) => t.taskType === 'contact').length,
    [tasks],
  );
  const smsTaskCount = useMemo(
    () => tasks.filter((t) => t.taskType === 'sms').length,
    [tasks],
  );
  const calllogTaskCount = useMemo(
    () => tasks.filter((t) => t.taskType === 'calllog').length,
    [tasks],
  );

  const filterOptions = useMemo(
    () => [
      { value: 'all', label: '全部小米账号' },
      ...accounts.map((a) => ({ value: a.accountId, label: `${a.nickname}（${a.maskedUserId}）` })),
    ],
    [accounts],
  );

  const openFailedModal = async (task: MiCloudTaskSummary) => {
    setModalError('');
    setFailedTask(task);
    setFailedLoading(true);
    try {
      const resp = await mcbGet<{ items: MiCloudFailedItem[] }>(`tasks/failed?taskId=${encodeURIComponent(task.id)}`);
      setFailedItems(resp.items || []);
    } catch (e) {
      setModalError(e instanceof Error ? e.message : '读取失败项列表出错');
    } finally {
      setFailedLoading(false);
    }
  };

  const handleRefreshAccount = async (acct: MiCloudAccountSummary) => {
    setError('');
    try {
      await mcbPost('accounts/refresh', { accountId: acct.accountId });
      toast(`已刷新账号「${acct.nickname}」状态`);
      await refreshState(true);
    } catch (e) {
      setError(e instanceof Error ? e.message : '刷新账号失败');
      await refreshState(true);
    }
  };

  const handleTaskAction = async (path: string, task: MiCloudTaskSummary, successMsg: string) => {
    setError('');
    try {
      await mcbPost(path, { taskId: task.id });
      toast(successMsg);
      await refreshState(true);
    } catch (e) {
      setError(e instanceof Error ? e.message : '任务操作失败');
    }
  };

  return (
    <div className="mcb-workbench" data-testid="mcb-workbench">
      <div className="mcb-toolbar">
        <SegmentedControl
          options={[
            { id: 'tasks', label: '备份任务', count: tasks.length },
            { id: 'accounts', label: '小米账号', count: accounts.length },
            { id: 'runs', label: '运行记录', count: recentRuns.length },
          ]}
          value={tab}
          onChange={(next) => setTab(next as MainTab)}
          ariaLabel="小米云备份视图"
        />
        <div className="mcb-toolbar-actions">
          <button
            type="button"
            className="hg-btn hg-btn-sm"
            onClick={() => void refreshState(false)}
            data-testid="mcb-refresh-btn"
          >
            刷新
          </button>
          {tab === 'accounts' ? (
            <button
              type="button"
              className="hg-btn hg-btn-sm hg-btn-primary"
              onClick={() => {
                setReloginAccount(null);
                setLoginModalOpen(true);
              }}
              data-testid="mcb-add-account-btn"
            >
              添加小米账号
            </button>
          ) : (
            <button
              type="button"
              className="hg-btn hg-btn-sm hg-btn-primary"
              onClick={() => {
                if (accounts.length === 0) {
                  setTab('accounts');
                  setReloginAccount(null);
                  setLoginModalOpen(true);
                } else {
                  setEditingTask(null);
                  setTaskModalOpen(true);
                }
              }}
              data-testid="mcb-add-task-btn"
            >
              {accounts.length === 0 ? '先添加小米账号' : '新建备份任务'}
            </button>
          )}
        </div>
      </div>

      {error ? <p role="alert" className="hg-modal-danger-box">{error}</p> : null}

      {loading && !state ? (
        <section className="mcb-card mcb-empty" aria-busy="true">
          <p>正在读取小米云备份状态…</p>
        </section>
      ) : null}

      {!loading && tab === 'tasks' ? (
        <section className="mcb-section" data-testid="mcb-tasks-section">
          {tasks.length > 0 || accounts.length > 1 ? (
            <div className="mcb-filter-bar">
              {tasks.length > 0 ? (
                <SegmentedControl
                  options={[
                    { id: 'all', label: '全部', count: tasks.length },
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
              {accounts.length > 1 ? (
                <AdaptivePicker
                  sheetTitle="按账号筛选任务"
                  variant="wheel"
                  options={filterOptions}
                  value={accountFilter}
                  onChange={setAccountFilter}
                />
              ) : null}
            </div>
          ) : null}

          {filteredTasks.length === 0 ? (
            <div className="mcb-card mcb-empty">
              <h3>{tasks.length === 0 ? '暂无备份任务' : '当前筛选条件下暂无任务'}</h3>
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
                const isNote = task.taskType === 'note';
                const isContact = task.taskType === 'contact';
                const isSms = task.taskType === 'sms';
                const isCalllog = task.taskType === 'calllog';
                const isStructured = isNote || isContact || isSms || isCalllog;
                const rtSupported = isRealtimeSupportedTaskType(task.taskType);
                const overlapUnit = isRecorder ? '个分类' : isDrive ? '项范围' : isStructured ? '项' : '个相册';
                const stMeta = runStatusMeta(
                  task.runtimeState !== 'idle' ? task.runtimeState : task.lastRunStatus,
                );
                const prog = task.progress;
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
                const sameOverlaps = cardOverlaps.filter((o) => o.sameDestLabels.length > 0);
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
                return (
                  <article key={task.id} className="mcb-card" data-testid={`mcb-task-card-${task.id}`}>
                    <div className="mcb-card-header">
                      <div className="mcb-card-title-wrap">
                        <div className="mcb-card-title-row">
                          <h3 className="mcb-card-title">{task.name}</h3>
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
                                {task.blockedCode === 'TASK_DIR_CONFLICT' ? '目录冲突' : '已阻塞'}
                              </span>
                            ) : null}
                            <span className={`mcb-badge mcb-badge-${stMeta.tone}`}>{stMeta.label}</span>
                          </div>
                        </div>
                        <span className="mcb-card-sub">{task.accountLabel}</span>
                      </div>
                      <div className="mcb-card-actions">
                        {task.runtimeState === 'idle' ? (
                          <button
                            type="button"
                            className="hg-btn hg-btn-sm hg-btn-primary"
                            onClick={() => void handleTaskAction('tasks/run', task, `已将任务「${task.name}」加入备份队列`)}
                            data-testid={`mcb-run-task-${task.id}`}
                          >
                            立即备份
                          </button>
                        ) : (
                          <button
                            type="button"
                            className="hg-btn hg-btn-sm"
                            onClick={() => void handleTaskAction('tasks/stop', task, `已请求停止任务「${task.name}」`)}
                          >
                            停止
                          </button>
                        )}
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          onClick={() => setVerifyTaskId(task.id)}
                          data-testid={`mcb-verify-btn-${task.id}`}
                        >
                          {verifyAnomaly > 0 ? `校验 (${verifyAnomaly})` : '校验'}
                        </button>
                        {task.failedCount > 0 ? (
                          <button
                            type="button"
                            className="hg-btn hg-btn-sm"
                            onClick={() => void openFailedModal(task)}
                            data-testid={`mcb-failed-btn-${task.id}`}
                          >
                            失败项 ({task.failedCount})
                          </button>
                        ) : null}
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          onClick={() => {
                            setEditingTask(task);
                            setTaskModalOpen(true);
                          }}
                        >
                          编辑
                        </button>
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          onClick={() => {
                            setModalError('');
                            setConfirmDeleteTask(task);
                          }}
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
                          <strong>自动备份已阻塞：</strong>
                          {task.blockedReason || '目标目录存在冲突，请修改为独立目录后自动恢复。'}
                        </p>
                        <div>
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
                        </div>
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
                            aria-valuetext={
                              prog.phase === 'scanning'
                                ? isRecorder
                                  ? '正在扫描云端录音'
                                  : isDrive
                                    ? '正在扫描云盘目录树'
                                    : isNote
                                      ? '正在扫描云笔记与待办'
                                      : isContact
                                        ? '正在拉取云端通讯录'
                                        : isSms
                                          ? '正在扫描云端短信'
                                          : isCalllog
                                            ? '正在拉取云端通话记录'
                                            : '正在扫描云端相册'
                                : prog.phase === 'verifying'
                                  ? '正在校验本地文件'
                                  : prog.phase === 'repairing'
                                    ? '正在补拉异常文件'
                                    : '执行中'
                            }
                          >
                            <div className="hg-op-indeterminate-bar" />
                          </div>
                        )}
                        <span className="mcb-card-sub">
                          {prog.phase === 'scanning'
                            ? isRecorder
                              ? '正在扫描云端录音…'
                              : isDrive
                                ? '正在扫描云盘目录树…'
                                : isNote
                                  ? '正在扫描云笔记与待办…'
                                  : isContact
                                    ? '正在拉取云端通讯录…'
                                    : isSms
                                      ? '正在扫描云端短信…'
                                      : isCalllog
                                        ? '正在拉取云端通话记录…'
                                        : '正在扫描云端相册…'
                            : prog.phase === 'verifying'
                              ? `正在校验：${prog.currentFile || '扫描中…'}`
                              : prog.phase === 'repairing'
                                ? `正在补拉：${prog.currentFile || '准备中…'}`
                                : `正在处理：${prog.currentFile || '准备中…'}`}
                          {typeof prog.totalItems === 'number' && prog.totalItems > 0
                            ? `（${prog.processed ?? prog.downloaded + prog.skipped + prog.failed}/${prog.totalItems}）`
                            : ''}
                          {prog.phase === 'verifying'
                            ? ''
                            : ` · 新增 ${prog.downloaded} / 跳过 ${prog.skipped} / 失败 ${prog.failed}`}
                          {prog.bytes > 0 ? ` · 已传输 ${formatBytes(prog.bytes)}` : ''}
                        </span>
                      </div>
                    ) : task.lastRunMessage ? (
                      <span className="mcb-card-sub">{task.lastRunMessage}</span>
                    ) : null}

                    {cardOverlaps.length > 0 ? (
                      <span className="mcb-card-sub" data-testid={`mcb-task-overlap-${task.id}`}>
                        {sameOverlaps.length > 0
                          ? `与 ${sameOverlaps.map((o) => `「${o.task.name}」（${formatOverlapLabelPreview(o.sameDestLabels, 3, overlapUnit)}）`).join('、')} 路径重叠：自动 SHA-1 去重，建议合并或停用旧任务`
                          : ''}
                        {sameOverlaps.length > 0 && diffOverlaps.length > 0 ? '；' : ''}
                        {diffOverlaps.length > 0
                          ? `与 ${diffOverlaps.map((o) => `「${o.task.name}」（${formatOverlapLabelPreview(o.diffDestLabels, 3, overlapUnit)}）`).join('、')} 存在不同目录副本`
                          : ''}
                      </span>
                    ) : null}
                  </article>
                );
              })}
            </div>
          )}
        </section>
      ) : null}

      {!loading && tab === 'accounts' ? (
        <section className="mcb-section" data-testid="mcb-accounts-section">
          {accounts.length === 0 ? (
            <div className="mcb-card mcb-empty">
              <h3>尚未连接小米账号</h3>
              <p>点击右上角「添加小米账号」，支持多账号同时常驻并独立管理全部 7 类云端数据备份与端到端加密密钥。</p>
            </div>
          ) : (
            <div className="mcb-grid">
              {accounts.map((acct) => {
                const used = acct.quotaUsedBytes ?? 0;
                const total = acct.quotaTotalBytes ?? 0;
                const pct = total > 0 ? Math.min(100, (used / total) * 100) : 0;
                const needUnlock = acct.e2eeStatus === 'open' && !acct.e2eeUnlocked;
                const rtMeta = realtimeStatusMeta(acct.realtimeStatus);
                return (
                  <article key={acct.accountId} className="mcb-card" data-testid={`mcb-account-card-${acct.accountId}`}>
                    <div className="mcb-card-header">
                      <div className="mcb-card-title-wrap">
                        <div className="mcb-card-title-row">
                          <h3 className="mcb-card-title">{acct.nickname}</h3>
                          <div className="mcb-badges">
                            <span
                              className={`mcb-badge ${
                                acct.status === 'ok'
                                  ? 'mcb-badge-success'
                                  : acct.status === 'auth_expired'
                                    ? 'mcb-badge-danger'
                                    : 'mcb-badge-warning'
                              }`}
                            >
                              {acct.status === 'ok' ? '已连接' : acct.status === 'auth_expired' ? '需重新登录' : '状态异常'}
                            </span>
                            <span
                              className={`mcb-badge ${
                                acct.e2eeStatus !== 'open'
                                  ? 'mcb-badge-neutral'
                                  : acct.e2eeUnlocked
                                    ? 'mcb-badge-success'
                                    : 'mcb-badge-warning'
                              }`}
                            >
                              {acct.e2eeStatus !== 'open'
                                ? '未开启 E2EE'
                                : acct.e2eeUnlocked
                                  ? 'E2EE 已解锁'
                                  : '需 6 位验证码解锁'}
                            </span>
                            {rtMeta ? <span className={`mcb-badge mcb-badge-${rtMeta.tone}`}>{rtMeta.label}</span> : null}
                          </div>
                        </div>
                        <span className="mcb-card-sub">ID：{acct.maskedUserId}</span>
                      </div>
                      <div className="mcb-card-actions">
                        {needUnlock ? (
                          <button
                            type="button"
                            className="hg-btn hg-btn-sm hg-btn-primary"
                            onClick={() => setE2eeAccount(acct)}
                            data-testid={`mcb-unlock-e2ee-${acct.accountId}`}
                          >
                            解锁 E2EE
                          </button>
                        ) : null}
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          onClick={() => void handleRefreshAccount(acct)}
                        >
                          刷新状态
                        </button>
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          onClick={() => {
                            setReloginAccount(acct);
                            setLoginModalOpen(true);
                          }}
                        >
                          重新登录
                        </button>
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          onClick={() => {
                            setModalError('');
                            setConfirmDeleteAccount(acct);
                          }}
                        >
                          移除账号
                        </button>
                      </div>
                    </div>

                    <div className="mcb-account-body">
                      {total > 0 ? (
                        <ProgressBar
                          ariaLabel={`${acct.nickname} 云空间配额`}
                          spec={{ kind: 'capacity', percent: pct, resourceKind: 'storage' }}
                        />
                      ) : null}
                      <div className="mcb-card-footer-meta">
                        {total > 0 ? (
                          <span className="mcb-card-sub hg-tabular-nums">
                            云空间：{formatBytes(used)} / {formatBytes(total)}
                            {acct.quotaLevel ? ` · ${acct.quotaLevel}` : ''}
                          </span>
                        ) : null}
                        <span className="mcb-card-sub hg-tabular-nums">最近检查：{formatTimestamp(acct.lastCheckAt)}</span>
                        {acct.realtimeLastEventAt ? (
                          <span className="mcb-card-sub hg-tabular-nums">
                            最近推送：{formatTimestamp(acct.realtimeLastEventAt)}
                          </span>
                        ) : null}
                      </div>
                      {acct.lastError ? <p className="mcb-field-error">{acct.lastError}</p> : null}
                    </div>
                  </article>
                );
              })}
            </div>
          )}
        </section>
      ) : null}

      {!loading && tab === 'runs' ? (
        <section className="mcb-card mcb-section" data-testid="mcb-runs-section">
          {recentRuns.length === 0 ? (
            <div className="mcb-empty">
              <h3>暂无运行记录</h3>
              <p>执行过备份任务后，这里会展示每次增量同步的结果、耗时和传输字节数。</p>
            </div>
          ) : (
            <div className="mcb-table-wrap">
              <table className="mcb-table">
                <thead>
                  <tr>
                    <th>状态</th>
                    <th>任务</th>
                    <th>触发</th>
                    <th>开始时间</th>
                    <th>新增 / 跳过 / 失败</th>
                    <th>流量</th>
                    <th>说明</th>
                  </tr>
                </thead>
                <tbody>
                  {recentRuns.map((run) => {
                    const meta = runStatusMeta(run.status);
                    return (
                      <tr key={run.runId}>
                        <td>
                          <span className={`mcb-badge mcb-badge-${meta.tone}`}>{meta.label}</span>
                        </td>
                        <td>{run.taskName}</td>
                        <td>{triggerLabel(run.triggerType)}</td>
                        <td>{formatTimestamp(run.startedAt)}</td>
                        <td>
                          {run.downloadedCount} / {run.skippedCount} / {run.failedCount}
                        </td>
                        <td>{formatBytes(run.bytesTransferred)}</td>
                        <td>{run.message}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </section>
      ) : null}

      <AccountLoginModal
        isOpen={loginModalOpen}
        reloginAccount={reloginAccount}
        onClose={() => setLoginModalOpen(false)}
        onSuccess={(acct) => {
          setLoginModalOpen(false);
          toast(`账号「${acct.nickname}」已连接`);
          void refreshState(true);
        }}
      />

      <E2eeUnlockModal
        account={e2eeAccount}
        onClose={() => setE2eeAccount(null)}
        onUnlocked={(acct) => {
          setE2eeAccount(null);
          toast(`账号「${acct.nickname}」的端到端加密密钥已解锁`);
          void refreshState(true);
        }}
      />

      <TaskModal
        isOpen={taskModalOpen}
        editingTask={editingTask}
        accounts={accounts}
        defaultDataRoot={state?.defaultDataRoot || '/nas/pool0/u10001/data'}
        existingTasks={tasks}
        onSwitchToEditTask={(existing) => {
          setEditingTask(existing);
          toast(`已切换为编辑「${existing.name}」，直接调整备份范围并保存即可保留已有同步记录`);
        }}
        onClose={() => setTaskModalOpen(false)}
        onSaved={(cursorReset) => {
          setTaskModalOpen(false);
          toast(cursorReset ? '备份任务已保存，已重置扫描游标或同步状态以匹配新配置' : '备份任务已保存');
          void refreshState(true);
        }}
      />

      <VerifyModal
        task={verifyTask}
        latestVerifyRunMarker={verifyTask ? computeLatestVerifyRunMarker(recentRuns, verifyTask.id) : ''}
        onClose={() => setVerifyTaskId(null)}
        onActionSubmitted={(msg) => {
          toast(msg);
          void refreshState(true);
        }}
      />

      <HyperGlassModal
        isOpen={Boolean(failedTask)}
        modalId="mcb-failed-modal"
        title={`失败文件列表：${failedTask?.name || ''}`}
        onClose={() => {
          setModalError('');
          setFailedTask(null);
        }}
        footer={
          <div className="mcb-field-row">
            <button
              type="button"
              className="hg-btn"
              disabled={modalBusy}
              onClick={async () => {
                if (!failedTask || modalBusy) return;
                setModalBusy(true);
                setModalError('');
                try {
                  await mcbPost('tasks/clear-failed', { taskId: failedTask.id });
                  setFailedTask(null);
                  setModalError('');
                  toast('已清空失败项列表');
                  void refreshState(true);
                } catch (e) {
                  setModalError(e instanceof Error ? e.message : '清空失败列表失败');
                } finally {
                  setModalBusy(false);
                }
              }}
            >
              清空列表
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              disabled={modalBusy}
              onClick={async () => {
                if (!failedTask || modalBusy) return;
                setModalBusy(true);
                setModalError('');
                try {
                  await mcbPost('tasks/retry-failed', { taskId: failedTask.id });
                  setFailedTask(null);
                  setModalError('');
                  toast('已将失败文件加入重试队列');
                  void refreshState(true);
                } catch (e) {
                  setModalError(e instanceof Error ? e.message : '重试失败项失败');
                } finally {
                  setModalBusy(false);
                }
              }}
              data-testid="mcb-retry-failed-btn"
            >
              重试全部失败项
            </button>
          </div>
        }
      >
        {modalError ? <p role="alert" className="hg-modal-danger-box">{modalError}</p> : null}
        {failedLoading ? (
          <p>正在加载失败文件…</p>
        ) : failedItems.length === 0 ? (
          <p className="mcb-field-hint">当前没有失败文件。</p>
        ) : (
          <div className="mcb-failed-list">
            {failedItems.map((item) => (
              <div key={item.itemId} className="mcb-failed-row">
                <strong>{item.fileName}</strong>
                <span>错误：{item.errorCode} · {item.errorMessage}</span>
                <span className="mcb-card-sub">已重试 {item.attempts} 次 · 更新于 {formatTimestamp(item.updatedAt)}</span>
              </div>
            ))}
          </div>
        )}
      </HyperGlassModal>

      <HyperGlassModal
        isOpen={Boolean(confirmDeleteAccount)}
        modalId="mcb-delete-account-modal"
        title={`移除账号：${confirmDeleteAccount?.nickname || ''}`}
        onClose={() => {
          setModalError('');
          setConfirmDeleteAccount(null);
        }}
        footer={
          <div className="mcb-field-row">
            <button
              type="button"
              className="hg-btn"
              disabled={modalBusy}
              onClick={() => {
                setModalError('');
                setConfirmDeleteAccount(null);
              }}
            >
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              disabled={modalBusy}
              onClick={async () => {
                if (!confirmDeleteAccount || modalBusy) return;
                setModalBusy(true);
                setModalError('');
                try {
                  await mcbPost('accounts/delete', {
                    accountId: confirmDeleteAccount.accountId,
                    deleteTasks: true,
                  });
                  setConfirmDeleteAccount(null);
                  setModalError('');
                  toast('已移除账号及其凭据（NAS 已备份文件保持不变）');
                  void refreshState(true);
                } catch (e) {
                  setModalError(e instanceof Error ? e.message : '移除账号失败');
                } finally {
                  setModalBusy(false);
                }
              }}
            >
              确认移除
            </button>
          </div>
        }
      >
        {modalError ? <p role="alert" className="hg-modal-danger-box">{modalError}</p> : null}
        <p className="hg-modal-warn-box">
          移除后将清理该账号在 NAS 上保存的登录凭据、端到端加密密钥与关联备份任务。<strong>不会</strong>删除 NAS 存储池中已备份的本地文件。
        </p>
      </HyperGlassModal>

      <HyperGlassModal
        isOpen={Boolean(confirmDeleteTask)}
        modalId="mcb-delete-task-modal"
        title={`删除任务：${confirmDeleteTask?.name || ''}`}
        onClose={() => {
          setModalError('');
          setConfirmDeleteTask(null);
        }}
        footer={
          <div className="mcb-field-row">
            <button
              type="button"
              className="hg-btn"
              disabled={modalBusy}
              onClick={() => {
                setModalError('');
                setConfirmDeleteTask(null);
              }}
            >
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              disabled={modalBusy}
              onClick={async () => {
                if (!confirmDeleteTask || modalBusy) return;
                setModalBusy(true);
                setModalError('');
                try {
                  await mcbPost('tasks/delete', { taskId: confirmDeleteTask.id });
                  setConfirmDeleteTask(null);
                  setModalError('');
                  toast('已删除备份任务（NAS 已备份文件保持不变）');
                  void refreshState(true);
                } catch (e) {
                  setModalError(e instanceof Error ? e.message : '删除任务失败');
                } finally {
                  setModalBusy(false);
                }
              }}
            >
              确认删除
            </button>
          </div>
        }
      >
        {modalError ? <p role="alert" className="hg-modal-danger-box">{modalError}</p> : null}
        <p className="hg-modal-info-box">
          删除任务仅移除任务配置与同步账本记录，<strong>不会</strong>删除 NAS 中已备份的本地文件。
        </p>
      </HyperGlassModal>
    </div>
  );
}
