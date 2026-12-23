import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AdaptivePicker } from '../components/AdaptivePicker';
import { HyperGlassModal } from '../components/HyperGlassModal';
import { ProgressBar } from '../components/ProgressBar';
import { SegmentedControl } from '../components/SegmentedControl';
import { AccountLoginModal, E2eeUnlockModal } from './micloudbackup/AccountModals';
import { mcbGet, mcbPost } from './micloudbackup/client';
import { TaskModal } from './micloudbackup/TaskModal';
import {
  formatBytes,
  formatTimestamp,
  runStatusMeta,
  scheduleLabel,
  type MiCloudAccountSummary,
  type MiCloudFailedItem,
  type MiCloudStateResponse,
  type MiCloudTaskSummary,
} from './micloudbackup/types';
import './micloudbackup/micloudbackup.css';

type MainTab = 'tasks' | 'accounts' | 'runs';

export function MiCloudBackupWorkbench() {
  const [tab, setTab] = useState<MainTab>('tasks');
  const [state, setState] = useState<MiCloudStateResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [accountFilter, setAccountFilter] = useState('all');

  // Modals
  const [loginModalOpen, setLoginModalOpen] = useState(false);
  const [reloginAccount, setReloginAccount] = useState<MiCloudAccountSummary | null>(null);
  const [e2eeAccount, setE2eeAccount] = useState<MiCloudAccountSummary | null>(null);
  const [taskModalOpen, setTaskModalOpen] = useState(false);
  const [editingTask, setEditingTask] = useState<MiCloudTaskSummary | null>(null);
  const [confirmDeleteAccount, setConfirmDeleteAccount] = useState<MiCloudAccountSummary | null>(null);
  const [confirmDeleteTask, setConfirmDeleteTask] = useState<MiCloudTaskSummary | null>(null);

  // Failed items modal
  const [failedTask, setFailedTask] = useState<MiCloudTaskSummary | null>(null);
  const [failedItems, setFailedItems] = useState<MiCloudFailedItem[]>([]);
  const [failedLoading, setFailedLoading] = useState(false);
  const [modalBusy, setModalBusy] = useState(false);
  const [modalError, setModalError] = useState('');

  const abortRef = useRef<AbortController | null>(null);
  const noticeTimerRef = useRef<number | null>(null);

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
      if (noticeTimerRef.current !== null) {
        window.clearTimeout(noticeTimerRef.current);
        noticeTimerRef.current = null;
      }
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

  const showNotice = (msg: string) => {
    setNotice(msg);
    if (noticeTimerRef.current !== null) {
      window.clearTimeout(noticeTimerRef.current);
    }
    noticeTimerRef.current = window.setTimeout(() => {
      noticeTimerRef.current = null;
      setNotice((prev) => (prev === msg ? '' : prev));
    }, 5000);
  };

  const accounts = state?.accounts ?? [];
  const tasks = state?.tasks ?? [];
  const recentRuns = state?.recentRuns ?? [];

  const filteredTasks = useMemo(() => {
    if (accountFilter === 'all') return tasks;
    return tasks.filter((t) => t.accountId === accountFilter);
  }, [tasks, accountFilter]);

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
      showNotice(`已刷新账号「${acct.nickname}」状态`);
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
      showNotice(successMsg);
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
      {notice ? <p role="status" className="hg-modal-info-box">{notice}</p> : null}

      {loading && !state ? (
        <section className="mcb-card mcb-empty" aria-busy="true">
          <p>正在读取小米云备份状态…</p>
        </section>
      ) : null}

      {!loading && tab === 'tasks' ? (
        <section className="mcb-section" data-testid="mcb-tasks-section">
          {accounts.length > 1 ? (
            <div className="mcb-filter-bar">
              <AdaptivePicker
                sheetTitle="按账号筛选任务"
                variant="wheel"
                options={filterOptions}
                value={accountFilter}
                onChange={setAccountFilter}
              />
            </div>
          ) : null}

          {filteredTasks.length === 0 ? (
            <div className="mcb-card mcb-empty">
              <h3>暂无云相册备份任务</h3>
              <p>
                {accounts.length === 0
                  ? '请先添加一个小米账号（支持扫码、密码及导入 cURL），随后即可创建云相册自动备份任务。'
                  : '点击右上角「新建备份任务」，选择需要同步的云相册和 NAS 目标目录即可开始。'}
              </p>
            </div>
          ) : (
            <div className="mcb-grid">
              {filteredTasks.map((task) => {
                const stMeta = runStatusMeta(
                  task.runtimeState !== 'idle' ? task.runtimeState : task.lastRunStatus,
                );
                const prog = task.progress;
                return (
                  <article key={task.id} className="mcb-card" data-testid={`mcb-task-card-${task.id}`}>
                    <div className="mcb-card-header">
                      <div className="mcb-card-title-wrap">
                        <h3 className="mcb-card-title">{task.name}</h3>
                        <span className="mcb-card-sub">{task.accountLabel}</span>
                      </div>
                      <div className="mcb-badges">
                        <span className="mcb-badge mcb-badge-primary">云相册</span>
                        {task.includePrivateAlbum ? <span className="mcb-badge mcb-badge-warning">含私密相册</span> : null}
                        <span className={`mcb-badge mcb-badge-${stMeta.tone}`}>{stMeta.label}</span>
                      </div>
                    </div>

                    <dl className="mcb-meta-list">
                      <dt>目标目录</dt>
                      <dd>{task.targetDir}</dd>
                      {task.includePrivateAlbum && task.privateEffectivePath ? (
                        <>
                          <dt>私密目录</dt>
                          <dd>{task.privateEffectivePath}</dd>
                        </>
                      ) : null}
                      <dt>相册范围</dt>
                      <dd>
                        普通 {task.selectedAlbumIds.length} · 共享 {task.selectedSharedAlbumIds.length}
                        {task.includePrivateAlbum ? ' · 私密相册' : ''}
                      </dd>
                      <dt>同步计划</dt>
                      <dd>
                        {task.enabled ? scheduleLabel(task.schedule, task.dailyTime) : '已停用定时'}
                      </dd>
                      <dt>已同步/失败</dt>
                      <dd>
                        {task.syncedCount} / {task.failedCount}
                      </dd>
                      <dt>上次运行</dt>
                      <dd>{formatTimestamp(task.lastRunAt)}</dd>
                    </dl>

                    {task.runtimeState === 'running' && prog ? (
                      <div className="mcb-form-stack">
                        <ProgressBar
                          ariaLabel={`${task.name} 备份进度`}
                          spec={{ kind: 'task', percent: 50, phase: 'running' }}
                        />
                        <span className="mcb-card-sub">
                          正在处理：{prog.currentFile || '准备中…'}（新增 {prog.downloaded} / 跳过 {prog.skipped} / 失败 {prog.failed}）
                        </span>
                      </div>
                    ) : task.lastRunMessage ? (
                      <span className="mcb-card-sub">{task.lastRunMessage}</span>
                    ) : null}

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
              <p>点击右上角「添加小米账号」，支持多账号同时常驻并独立管理云相册备份与端到端加密密钥。</p>
            </div>
          ) : (
            <div className="mcb-grid">
              {accounts.map((acct) => {
                const used = acct.quotaUsedBytes ?? 0;
                const total = acct.quotaTotalBytes ?? 0;
                const pct = total > 0 ? Math.min(100, Math.round((used / total) * 100)) : 0;
                const needUnlock = acct.e2eeStatus === 'open' && !acct.e2eeUnlocked;
                return (
                  <article key={acct.accountId} className="mcb-card" data-testid={`mcb-account-card-${acct.accountId}`}>
                    <div className="mcb-card-header">
                      <div className="mcb-card-title-wrap">
                        <h3 className="mcb-card-title">{acct.nickname}</h3>
                        <span className="mcb-card-sub">ID：{acct.maskedUserId}</span>
                      </div>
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
                      </div>
                    </div>

                    {total > 0 ? (
                      <div className="mcb-form-stack">
                        <ProgressBar
                          ariaLabel={`${acct.nickname} 云空间配额`}
                          spec={{ kind: 'capacity', percent: pct }}
                        />
                        <span className="mcb-card-sub">
                          云空间：{formatBytes(used)} / {formatBytes(total)}
                          {acct.quotaLevel ? ` · ${acct.quotaLevel}` : ''}
                        </span>
                      </div>
                    ) : null}

                    {acct.lastError ? <p className="mcb-field-error">{acct.lastError}</p> : null}

                    <span className="mcb-card-sub">最近检查：{formatTimestamp(acct.lastCheckAt)}</span>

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
                        <td>{run.triggerType === 'schedule' ? '定时' : run.triggerType === 'retry' ? '重试' : '手动'}</td>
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
          showNotice(`账号「${acct.nickname}」已连接`);
          void refreshState(true);
        }}
      />

      <E2eeUnlockModal
        account={e2eeAccount}
        onClose={() => setE2eeAccount(null)}
        onUnlocked={(acct) => {
          setE2eeAccount(null);
          showNotice(`账号「${acct.nickname}」的端到端加密密钥已解锁`);
          void refreshState(true);
        }}
      />

      <TaskModal
        isOpen={taskModalOpen}
        editingTask={editingTask}
        accounts={accounts}
        defaultDataRoot={state?.defaultDataRoot || '/nas/pool0/u10001/data'}
        onClose={() => setTaskModalOpen(false)}
        onSaved={() => {
          setTaskModalOpen(false);
          showNotice('备份任务已保存');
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
                  showNotice('已清空失败项列表');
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
                  showNotice('已将失败文件加入重试队列');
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
                  showNotice('已移除账号及其凭据（NAS 已备份文件保持不变）');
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
          移除后将清理该账号在 NAS 上保存的登录凭据、端到端加密密钥与关联备份任务。<strong>不会</strong>删除 NAS 存储池中已备份的相册文件。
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
                  showNotice('已删除备份任务（NAS 已备份文件保持不变）');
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
          删除任务仅移除任务配置与同步账本记录，<strong>不会</strong>删除 NAS 中已备份的照片与视频。
        </p>
      </HyperGlassModal>
    </div>
  );
}
