import { AdaptivePicker } from '../components/AdaptivePicker';
import { ConfirmActionModal, useConfirmAction } from '../components/ConfirmActionModal';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import {
  WorkbenchErrorState,
  resolveWorkbenchViewState,
  type WorkbenchLoadStatus,
} from '../components/WorkbenchErrorState';
import {
  SegmentedControl,
  SegmentedTabPanel,
  segmentedPanelId,
  segmentedTabId,
} from '../components/SegmentedControl';
import './micloudbackup/micloudbackup.css';
import { AccountLoginModal, E2eeUnlockModal } from './micloudbackup/AccountModals';
import { AccountsTabPanel } from './micloudbackup/AccountsTabPanel';
import { BatchManageTasksModal } from './micloudbackup/BatchManageTasksModal';
import { mcbPost } from './micloudbackup/client';
import { FailedItemsModal, restoreFailedModalFallbackFocus } from './micloudbackup/FailedItemsModal';
import {
  resolveVerifyModalTriggerElementId,
  shouldMarkVerifySessionSubmitted,
} from './micloudbackup/runRecovery';
import { RunsTabPanel } from './micloudbackup/RunsTabPanel';
import { TaskModal } from './micloudbackup/TaskModal';
import { TasksTabPanel } from './micloudbackup/TasksTabPanel';
import { computeLatestVerifyRunMarker, VerifyModal } from './micloudbackup/VerifyModal';
import {
  type MiCloudAccountSummary,
  type MiCloudTaskSummary,
} from './micloudbackup/types';
import { useMiCloudBackupWorkbench, type MainTab } from './micloudbackup/useMiCloudBackupWorkbench';

function AccountUserIcon() {
  return (
    <svg
      className="mcb-account-picker-icon"
      viewBox="0 0 24 24"
      width="16"
      height="16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.9"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <circle cx="12" cy="8.5" r="3.75" fill="currentColor" fillOpacity="var(--svg-duotone-opacity, 0.16)" />
      <circle cx="12" cy="8.5" r="3.75" />
      <path d="M5 19.5c.8-3.4 3.6-5.25 7-5.25s6.2 1.85 7 5.25" />
    </svg>
  );
}

function BatchManageIcon() {
  return (
    <svg
      className="mcb-toolbar-btn-icon"
      viewBox="0 0 24 24"
      width="16"
      height="16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.9"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <rect x="4" y="5" width="6.5" height="6.5" rx="1.6" fill="currentColor" fillOpacity="var(--svg-duotone-opacity, 0.16)" />
      <rect x="4" y="5" width="6.5" height="6.5" rx="1.6" />
      <path d="m5.8 8.3 1.2 1.2 2-2.2" />
      <line x1="13.5" y1="8.25" x2="20" y2="8.25" />
      <rect x="4" y="13.5" width="6.5" height="6.5" rx="1.6" />
      <line x1="13.5" y1="16.75" x2="20" y2="16.75" />
    </svg>
  );
}

function LoadErrorAlertIcon() {
  return (
    <svg
      viewBox="0 0 24 24"
      width="24"
      height="24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <circle cx="12" cy="12" r="10" />
      <line x1="12" y1="8" x2="12" y2="12" />
      <line x1="12" y1="16" x2="12.01" y2="16" />
    </svg>
  );
}

export function MiCloudBackupWorkbench() {
  const ctrl = useMiCloudBackupWorkbench();
  const confirmAction = useConfirmAction();
  const {
    workbenchRef,
    tab, setTab,
    state,
    loadStatus,
    activeReadError,
    error,
    toast,
    isRefreshing,
    setAccountFilter,
    loginModalOpen, setLoginModalOpen,
    reloginAccount, setReloginAccount,
    e2eeAccount, setE2eeAccount,
    taskModalOpen, setTaskModalOpen,
    editingTask, setEditingTask,
    setFailedTaskId,
    failedModalSource, setFailedModalSource,
    failedModalTriggerId,
    failedModalRunId, setFailedModalRunId,
    batchModalOpen, setBatchModalOpen,
    verifyTaskId, setVerifyTaskId,
    verifySourceRunId, setVerifySourceRunId,
    verifySessionId, setVerifySessionId,
    verifyActionSubmitted, setVerifyActionSubmitted,
    verifySessionRef,
    verifyActionSubmittedRef,
    beginRefresh,
    finishRefresh,
    refreshState,
    refreshTasksOnly,
    handleRefreshCurrentTab,
    handleRetryReadError,
    accounts,
    tasks,
    recentRuns,
    failedTask,
    verifyTask,
    accountFilterState,
    openFailedModal,
    locateTask,
    toolbarState,
  } = ctrl;

  const handleDeleteTask = (task: MiCloudTaskSummary) => {
    confirmAction.requestConfirm({
      modalId: 'mcb-delete-task-modal',
      title: `删除任务：${task.name}`,
      info: (
        <>
          删除任务仅移除任务配置与同步账本记录，<strong>不会</strong>删除 NAS 中已备份的本地文件。
        </>
      ),
      confirmLabel: '确认删除',
      busyLabel: '正在删除…',
      triggerElementId: `mcb-delete-task-${task.id}`,
      confirmTestId: 'mcb-confirm-delete-task-btn',
      errorTestId: 'mcb-delete-task-error',
      onConfirm: async () => {
        try {
          await mcbPost('tasks/delete', { taskId: task.id });
          toast('已删除备份任务（NAS 已备份文件保持不变）');
          void refreshState(true);
        } catch (e) {
          return { ok: false, error: e instanceof Error ? e.message : '删除任务失败' };
        }
      },
    });
  };

  const handleDeleteAccount = (acct: MiCloudAccountSummary) => {
    confirmAction.requestConfirm({
      modalId: 'mcb-delete-account-modal',
      title: `移除账号：${acct.nickname}`,
      warning: (
        <>
          移除后将清理该账号在 NAS 上保存的登录凭据、端到端加密密钥与关联备份任务。<strong>不会</strong>删除 NAS 存储池中已备份的本地文件。
        </>
      ),
      confirmLabel: '确认移除',
      busyLabel: '正在移除…',
      triggerElementId: `mcb-delete-account-${acct.accountId}`,
      confirmTestId: 'mcb-confirm-delete-account-btn',
      errorTestId: 'mcb-delete-account-error',
      onConfirm: async () => {
        try {
          await mcbPost('accounts/delete', {
            accountId: acct.accountId,
            deleteTasks: true,
          });
          toast('已移除账号及其凭据（NAS 已备份文件保持不变）');
          void refreshState(true);
        } catch (e) {
          return { ok: false, error: e instanceof Error ? e.message : '移除账号失败' };
        }
      },
    });
  };

  const renderAccountPicker = (scope: 'tasks' | 'runs') =>
    accountFilterState.showPicker ? (
      <AdaptivePicker
        sheetTitle="按账号筛选"
        variant="dual-line"
        className={`mcb-filter-picker mcb-account-picker${accountFilterState.isFilteredToSingleOfMany ? ' is-filtered' : ''}`}
        testId={scope === 'tasks' ? 'mcb-account-filter' : 'mcb-runs-account-filter'}
        ariaLabel={`按账号筛选：${accountFilterState.triggerText}`}
        options={accountFilterState.options}
        value={accountFilterState.effectiveAccountId}
        onChange={(next) => setAccountFilter(accounts.length <= 1 ? 'all' : next)}
        triggerLabel={
          <span className="mcb-account-picker-trigger-content">
            <AccountUserIcon />
            <span className="mcb-account-picker-trigger-name">{accountFilterState.triggerText}</span>
          </span>
        }
      />
    ) : null;


  return (
    <div ref={workbenchRef} className="mcb-workbench" data-testid="mcb-workbench">
      <div className="mcb-toolbar">
        <SegmentedControl
          role="tablist"
          idPrefix="mcb-main"
          options={[
            { id: 'tasks', label: '备份任务', ...(toolbarState.showTabCounts ? { count: tasks.length } : {}) },
            { id: 'accounts', label: '小米账号', ...(toolbarState.showTabCounts ? { count: accounts.length } : {}) },
            { id: 'runs', label: '运行记录', ...(toolbarState.showTabCounts ? { count: recentRuns.length } : {}) },
          ]}
          value={tab}
          onChange={(next) => setTab(next as MainTab)}
          ariaLabel="小米云备份视图"
        />
        <div className="mcb-toolbar-actions">
          <button
            type="button"
            className="hg-btn mcb-toolbar-btn"
            disabled={isRefreshing}
            aria-label={
              tab === 'tasks'
                ? '刷新备份任务'
                : tab === 'accounts'
                  ? '刷新小米账号'
                  : '刷新运行记录'
            }
            title={
              tab === 'tasks'
                ? '刷新备份任务'
                : tab === 'accounts'
                  ? '刷新小米账号'
                  : '刷新运行记录'
            }
            onClick={() => void handleRefreshCurrentTab()}
            data-testid="mcb-refresh-btn"
          >
            <HyperGlassIcon
              name="refresh"
              size={16}
              className={`mcb-toolbar-btn-icon${isRefreshing ? ' is-spinning' : ''}`}
            />
            <span className="mcb-toolbar-btn-label">刷新</span>
          </button>
          {tab === 'tasks' ? (
            <>
              <button
                type="button"
                className="hg-btn mcb-toolbar-btn"
                disabled={!toolbarState.canManageTasks}
                aria-label="批量管理"
                title={
                  !state
                    ? '状态未加载，暂不可管理'
                    : tasks.length === 0
                      ? '暂无备份任务可管理'
                      : '批量管理'
                }
                onClick={() => {
                  if (toolbarState.canManageTasks) setBatchModalOpen(true);
                }}
                data-testid="mcb-batch-manage-btn"
              >
                <BatchManageIcon />
                <span className="mcb-toolbar-btn-label">批量管理</span>
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-primary mcb-toolbar-btn"
                disabled={!toolbarState.canCreateTask}
                aria-label={toolbarState.taskPrimaryCtaLabel}
                title={
                  toolbarState.canCreateTask
                    ? toolbarState.taskPrimaryCtaLabel
                    : '状态未加载，暂不可新建任务'
                }
                onClick={() => {
                  if (!toolbarState.canCreateTask) return;
                  if (toolbarState.taskPrimaryCtaMode === 'add_account_first') {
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
                <HyperGlassIcon name="plus" size={16} className="mcb-toolbar-btn-icon" />
                <span className="mcb-toolbar-btn-label">
                  {toolbarState.taskPrimaryCtaLabel}
                </span>
              </button>
            </>
          ) : tab === 'accounts' ? (
            <button
              type="button"
              className="hg-btn hg-btn-primary mcb-toolbar-btn"
              disabled={!toolbarState.canAddAccount}
              aria-label="添加小米账号"
              title={toolbarState.canAddAccount ? '添加小米账号' : '状态未加载，暂不可添加账号'}
              onClick={() => {
                if (!toolbarState.canAddAccount) return;
                setReloginAccount(null);
                setLoginModalOpen(true);
              }}
              data-testid="mcb-add-account-btn"
            >
              <HyperGlassIcon name="plus" size={16} className="mcb-toolbar-btn-icon" />
              <span className="mcb-toolbar-btn-label">添加小米账号</span>
            </button>
          ) : null}
        </div>
      </div>

      {(() => {
        const effectiveLoadStatus: WorkbenchLoadStatus = state
          ? activeReadError
            ? 'error'
            : 'ready'
          : loadStatus;
        const viewState = resolveWorkbenchViewState(
          effectiveLoadStatus,
          Boolean(state),
          error,
          '后端接口暂时不可用，请稍后重试。',
        );
        if (viewState.kind === 'loading') {
          return (
            <>
              <section
                className="mcb-card mcb-empty"
                aria-busy="true"
                role="tabpanel"
                id={segmentedPanelId('mcb-main', tab)}
                aria-labelledby={segmentedTabId('mcb-main', tab)}
              >
                <p>正在读取小米云备份状态…</p>
              </section>
              {(['tasks', 'accounts', 'runs'] as const)
                .filter((id) => id !== tab)
                .map((id) => (
                  <SegmentedTabPanel key={id} idPrefix="mcb-main" optionId={id} hidden />
                ))}
            </>
          );
        }
        if (viewState.kind === 'error-panel') {
          return (
            <>
              <div
                role="tabpanel"
                id={segmentedPanelId('mcb-main', tab)}
                aria-labelledby={segmentedTabId('mcb-main', tab)}
              >
                <WorkbenchErrorState
                  variant="panel"
                  className="mcb-card mcb-empty mcb-load-error"
                  icon={<LoadErrorAlertIcon />}
                  title="无法读取小米云备份状态"
                  description="未能连接到备份服务，现有账号与任务配置未受影响。请检查服务状态后重试。"
                  message={viewState.message}
                  onRetry={() => void handleRetryReadError()}
                  retrying={isRefreshing}
                  retryLabel="重新读取"
                  retryingLabel="正在读取…"
                  retryClassName="mcb-load-error-retry"
                  retryIcon={
                    <HyperGlassIcon
                      name="refresh"
                      size={16}
                      className={`mcb-toolbar-btn-icon${isRefreshing ? ' is-spinning' : ''}`}
                    />
                  }
                  testId="mcb-error-state"
                  messageTestId="mcb-load-error-message"
                  retryTestId="mcb-error-retry-btn"
                />
              </div>
              {(['tasks', 'accounts', 'runs'] as const)
                .filter((id) => id !== tab)
                .map((id) => (
                  <SegmentedTabPanel key={id} idPrefix="mcb-main" optionId={id} hidden />
                ))}
            </>
          );
        }
        return (
          <>
            {viewState.inlineError ? (
              <WorkbenchErrorState
                variant="inline"
                message={viewState.inlineError}
                onRetry={() => void handleRetryReadError()}
                retrying={isRefreshing}
                testId="mcb-error-banner"
                retryTestId="mcb-error-retry-btn"
              />
            ) : null}
        <section
          className="mcb-section"
          role="tabpanel"
          id={segmentedPanelId('mcb-main', 'tasks')}
          aria-labelledby={segmentedTabId('mcb-main', 'tasks')}
          hidden={tab !== 'tasks'}
          data-testid={tab === 'tasks' ? 'mcb-tasks-section' : undefined}
        >
          {tab === 'tasks' ? (
            <TasksTabPanel
              ctrl={ctrl}
              renderAccountPicker={renderAccountPicker}
              onDeleteTask={handleDeleteTask}
            />
          ) : null}
        </section>

        <section
          className="mcb-section"
          role="tabpanel"
          id={segmentedPanelId('mcb-main', 'accounts')}
          aria-labelledby={segmentedTabId('mcb-main', 'accounts')}
          hidden={tab !== 'accounts'}
          data-testid={tab === 'accounts' ? 'mcb-accounts-section' : undefined}
        >
          {tab === 'accounts' ? (
            <AccountsTabPanel ctrl={ctrl} onDeleteAccount={handleDeleteAccount} />
          ) : null}
        </section>

        <section
          className="mcb-section"
          role="tabpanel"
          id={segmentedPanelId('mcb-main', 'runs')}
          aria-labelledby={segmentedTabId('mcb-main', 'runs')}
          hidden={tab !== 'runs'}
          data-testid={tab === 'runs' ? 'mcb-runs-section' : undefined}
        >
          {tab === 'runs' ? (
            <RunsTabPanel ctrl={ctrl} renderAccountPicker={renderAccountPicker} />
          ) : null}
        </section>
        </>
        );
      })()}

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
        inPlaceRebuildAvailable={state?.inPlaceRebuildAvailable === true}
        onRebuildSubmitted={(created) => {
          setTaskModalOpen(false);
          toast(created ? '任务已创建并排队，将在后台重建并同步' : '未确认任务创建结果，请在任务列表核对后再重试');
          void refreshState(true);
        }}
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
        triggerElementId={resolveVerifyModalTriggerElementId(verifySourceRunId, verifyActionSubmitted)}
        onLocateTask={verifyTask && verifySourceRunId ? () => {
          const targetId = verifyTask.id;
          const nextSessionId = verifySessionRef.current.sessionId + 1;
          verifySessionRef.current = { sessionId: nextSessionId, sourceRunId: null };
          setVerifySessionId(nextSessionId);
          setVerifyTaskId(null);
          setVerifySourceRunId(null);
          verifyActionSubmittedRef.current = false;
          setVerifyActionSubmitted(false);
          locateTask(targetId);
        } : undefined}
        onClose={() => {
          const closedTaskId = verifyTask?.id ?? verifyTaskId ?? '';
          const closedRunId = verifySourceRunId;
          const closedTriggerId = resolveVerifyModalTriggerElementId(
            closedRunId,
            verifyActionSubmittedRef.current,
          );
          const nextSessionId = verifySessionRef.current.sessionId + 1;
          verifySessionRef.current = { sessionId: nextSessionId, sourceRunId: null };
          setVerifySessionId(nextSessionId);
          setVerifyTaskId(null);
          setVerifySourceRunId(null);
          verifyActionSubmittedRef.current = false;
          setVerifyActionSubmitted(false);
          if (closedRunId && typeof window !== 'undefined' && typeof document !== 'undefined') {
            window.requestAnimationFrame(() => {
              restoreFailedModalFallbackFocus(workbenchRef.current, closedTaskId, {
                runId: closedRunId,
                triggerElementId: closedTriggerId,
              });
            });
          }
        }}
        onOpenFailedItems={(targetTask) => {
          const sourceRunId = tab === 'runs' ? verifySourceRunId : null;
          const handoffTriggerId = resolveVerifyModalTriggerElementId(
            sourceRunId,
            verifyActionSubmittedRef.current,
          );
          const nextSessionId = verifySessionRef.current.sessionId + 1;
          verifySessionRef.current = { sessionId: nextSessionId, sourceRunId: null };
          setVerifySessionId(nextSessionId);
          setVerifyTaskId(null);
          setVerifySourceRunId(null);
          verifyActionSubmittedRef.current = false;
          setVerifyActionSubmitted(false);
          openFailedModal(
            targetTask.id,
            tab === 'runs' ? 'runs' : 'tasks',
            handoffTriggerId
              ?? (tab === 'runs'
                ? undefined
                : `mcb-failed-btn-${targetTask.id}`),
            sourceRunId,
          );
        }}
        onActionSubmitted={(msg) => {
          if (
            shouldMarkVerifySessionSubmitted(verifySessionRef.current, {
              sessionId: verifySessionId,
              sourceRunId: verifySourceRunId,
            })
          ) {
            verifyActionSubmittedRef.current = true;
            setVerifyActionSubmitted(true);
          }
          toast(msg);
          void refreshState(true);
        }}
      />

      {failedTask && <FailedItemsModal key={failedTask.id} task={failedTask}
        triggerElementId={failedModalTriggerId}
        onLocateTask={failedModalSource === 'runs' ? () => {
          const targetId = failedTask.id;
          setFailedTaskId(null);
          setFailedModalSource('tasks');
          setFailedModalRunId(null);
          locateTask(targetId);
        } : undefined}
        onClose={() => {
          const closedTaskId = failedTask.id;
          const closedRunId = failedModalSource === 'runs' ? failedModalRunId : null;
          const closedTriggerId = failedModalTriggerId;
          setFailedTaskId(null);
          setFailedModalSource('tasks');
          setFailedModalRunId(null);
          if (closedRunId && typeof window !== 'undefined' && typeof document !== 'undefined') {
            window.requestAnimationFrame(() => {
              restoreFailedModalFallbackFocus(workbenchRef.current, closedTaskId, {
                runId: closedRunId,
                triggerElementId: closedTriggerId,
              });
            });
          }
        }}
        onSubmitted={(message) => {
          const submittedTaskId = failedTask.id;
          const submittedRunId = failedModalSource === 'runs' ? failedModalRunId : null;
          const submittedTriggerId = failedModalTriggerId;
          setFailedTaskId(null);
          setFailedModalSource('tasks');
          setFailedModalRunId(null);
          toast(message);
          void refreshState(true).finally(() => {
            if (typeof window === 'undefined' || typeof document === 'undefined') return;
            window.requestAnimationFrame(() => {
              restoreFailedModalFallbackFocus(workbenchRef.current, submittedTaskId, {
                runId: submittedRunId,
                triggerElementId: submittedTriggerId,
              });
            });
          });
        }} />}

      <ConfirmActionModal {...confirmAction.modalProps} />

      <BatchManageTasksModal
        isOpen={batchModalOpen}
        tasks={tasks}
        accounts={accounts}
        onClose={() => setBatchModalOpen(false)}
        onTasksChanged={async () => {
          const ctrl = beginRefresh();
          try {
            return await refreshTasksOnly(ctrl.signal);
          } catch {
            if (ctrl.signal.aborted) return null;
            return (await refreshState(true))?.tasks ?? null;
          } finally {
            finishRefresh(ctrl);
          }
        }}
        onNotify={(msg) => toast(msg)}
      />
    </div>
  );
}
